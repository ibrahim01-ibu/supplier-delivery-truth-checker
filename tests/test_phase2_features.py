"""Tests for Phase 2: PO-optional invoices, unit conversion, evidence SHA-256, dispute ledger & seeder."""
import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from backend.database import init_db, seed_demo_data_if_empty
from backend.main import app
from backend.reconciliation import compute_received_quantity, reconcile_line_item


def test_compound_unit_conversion_and_reconciliation():
    conv = compute_received_quantity(container_count=8, units_per_container=12, loose_units=2)
    assert conv["received_qty"] == 98.0
    assert conv["formula"] == "8 × 12 + 2 = 98"

    conv_no_loose = compute_received_quantity(container_count=8, units_per_container=12, loose_units=0)
    assert conv_no_loose["received_qty"] == 96.0
    assert conv_no_loose["formula"] == "8 × 12 = 96"

    res = reconcile_line_item(
        item_name="Modular Switch",
        unit="piece",
        po_qty=0.0,
        invoiced_qty=100.0,
        received_qty=conv["received_qty"],
        damaged_qty=2.0,
        po_unit_price=100.0,
        invoiced_unit_price=100.0,
    )
    assert res.accepted_qty == 96.0
    assert res.missing_qty == 2.0
    assert res.damaged_qty == 2.0
    assert res.total_discrepancy_cost == 400.0


def test_po_optional_invoice_receiving_evidence_and_supplier_summary(tmp_path, monkeypatch):
    monkeypatch.setenv("EVIDENCE_DIR", str(tmp_path / "evidence"))
    client = TestClient(app)

    # 1. Create standalone PO-optional invoice (auto-creates supplier)
    inv_resp = client.post("/api/invoices", json={
        "invoice_number": "INV-NO-PO-1",
        "supplier_name": "Kovai Hardware",
        "items": [{"item_name": "PVC Pipe", "invoiced_qty": 20.0, "unit": "piece", "unit_price": 150.0}],
    })
    assert inv_resp.status_code == 200
    inv_id = inv_resp.json()["id"]

    # 2. Start receiving directly from the standalone invoice
    start_resp = client.post("/api/receiving/start", json={"invoice_id": inv_id})
    assert start_resp.status_code == 200
    sess_id = start_resp.json()["session_id"]
    assert start_resp.json()["state"] == "RECEIVING_ITEM"

    # 3. Speak received + damaged quantities, confirm item, confirm GRN
    r1 = client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "18 received, 2 damaged", "asr_engine": "manual"})
    assert r1.status_code == 200
    assert r1.json()["state"] == "CONFIRM_ITEM"

    r2 = client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "yes correct", "asr_engine": "manual"})
    assert r2.status_code == 200
    assert r2.json()["state"] == "REVIEW_SUMMARY"

    r3 = client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "yes confirm", "asr_engine": "manual"})
    assert r3.status_code == 200
    assert r3.json()["state"] == "COMPLETED"
    grn_id = r3.json()["grn_id"]
    assert r3.json()["dispute_status"] == "OPEN"

    # 4. Upload evidence photo and verify SHA-256 & serving endpoint
    img_bytes = b"\xff\xd8\xff\xe0TEST_EVIDENCE_IMAGE"
    expected_sha = hashlib.sha256(img_bytes).hexdigest()
    ev_resp = client.post(
        f"/api/grns/{grn_id}/evidence",
        data={"recorded_by": "Ibrahim", "captured_at": "2026-12-06T07:30:00Z"},
        files={"file": ("damage.jpg", img_bytes, "image/jpeg")},
    )
    assert ev_resp.status_code == 200
    assert ev_resp.json()["sha256_hash"] == expected_sha
    photo_url = ev_resp.json()["url"]
    assert client.get(photo_url).status_code == 200

    # 5. Supplier summary SQL aggregation & OPEN -> RESOLVED toggle
    sups = client.get("/api/suppliers").json()
    kovai = next(s for s in sups if s["name"] == "Kovai Hardware")
    sum1 = client.get(f"/api/suppliers/{kovai['id']}/summary").json()
    assert sum1["total_deliveries"] >= 1
    assert sum1["open_claims_count"] == 1
    assert sum1["resolved_claims_count"] == 0
    assert sum1["total_disputed_value"] == 600.0  # (2 missing + 2 damaged) * 150

    tog = client.patch(f"/api/grns/{grn_id}/dispute-status", json={"dispute_status": "RESOLVED"})
    assert tog.status_code == 200
    assert tog.json()["dispute_status"] == "RESOLVED"

    sum2 = client.get(f"/api/suppliers/{kovai['id']}/summary").json()
    assert sum2["open_claims_count"] == 0
    assert sum2["resolved_claims_count"] == 1


def test_demo_seeder_populates_empty_db(tmp_path):
    db_file = tmp_path / "seed_check.db"
    _, LocalSess = init_db(f"sqlite:///{db_file.as_posix()}")
    seeded = seed_demo_data_if_empty(LocalSess)
    assert seeded is True
    # Idempotent on second call
    assert seed_demo_data_if_empty(LocalSess) is False

    from backend.database import GoodsReceivedNote, Supplier
    db = LocalSess()
    try:
        names = {s.name for s in db.query(Supplier).all()}
        assert "Sri Murugan Traders" in names
        assert "Kumar Electricals" in names
        grns = db.query(GoodsReceivedNote).all()
        assert len(grns) == 6
        open_val = sum(g.total_discrepancy_value for g in grns if g.dispute_status == "OPEN")
        assert open_val == 18400.0
    finally:
        db.close()


def test_reset_demo_endpoint_restores_clean_demo_data():
    client = TestClient(app)
    r_forbidden = client.post("/api/admin/reset-demo")
    assert r_forbidden.status_code == 403

    res = client.post("/api/admin/reset-demo", headers={"X-Demo-Reset": "confirm"})
    assert res.status_code == 200
    body = res.json()
    assert body["seeded"] is True
    assert body["suppliers"] >= 2
    assert body["grns"] >= 6

    grns = client.get("/api/grns").json()
    assert len(grns) >= 6
    open_val = sum(g["total_discrepancy_value"] for g in grns if g["dispute_status"] == "OPEN")
    assert open_val == 18400.0

    sups = client.get("/api/suppliers").json()
    sup_by_name = {s["name"]: s["id"] for s in sups}
    assert "Kumar Electricals" in sup_by_name
    assert "Sri Murugan Traders" in sup_by_name

    kumar_sum = client.get(f"/api/suppliers/{sup_by_name['Kumar Electricals']}/summary").json()
    assert kumar_sum["total_disputed_value"] > 0
    assert kumar_sum["open_claims_count"] >= 1
    murugan_sum = client.get(f"/api/suppliers/{sup_by_name['Sri Murugan Traders']}/summary").json()
    assert (kumar_sum["open_claims_count"] + murugan_sum["open_claims_count"]) >= 2


def test_legacy_not_null_po_id_migration_allows_demo_reset(tmp_path):
    import sqlite3
    db_file = tmp_path / "legacy_not_null.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE suppliers (id VARCHAR(36) PRIMARY KEY, name VARCHAR(200) NOT NULL UNIQUE, contact_phone VARCHAR(50), gstin VARCHAR(50), created_at DATETIME)")
    conn.execute("CREATE TABLE purchase_orders (id VARCHAR(36) PRIMARY KEY, po_number VARCHAR(100) NOT NULL UNIQUE, supplier_id VARCHAR(36) NOT NULL, order_date DATETIME, total_expected_amount FLOAT NOT NULL, status VARCHAR(50), created_at DATETIME)")
    conn.execute("CREATE TABLE po_items (id VARCHAR(36) PRIMARY KEY, po_id VARCHAR(36) NOT NULL, item_name VARCHAR(200) NOT NULL, expected_qty FLOAT NOT NULL, unit VARCHAR(50) NOT NULL, unit_price FLOAT NOT NULL, total_price FLOAT NOT NULL)")
    conn.execute("CREATE TABLE supplier_invoices (id VARCHAR(36) PRIMARY KEY, invoice_number VARCHAR(100) NOT NULL UNIQUE, po_id VARCHAR(36), supplier_id VARCHAR(36) NOT NULL, invoice_date DATETIME, billed_amount FLOAT NOT NULL, created_at DATETIME)")
    conn.execute("CREATE TABLE invoice_items (id VARCHAR(36) PRIMARY KEY, invoice_id VARCHAR(36) NOT NULL, item_name VARCHAR(200) NOT NULL, invoiced_qty FLOAT NOT NULL, unit VARCHAR(50) NOT NULL, unit_price FLOAT NOT NULL, total_price FLOAT NOT NULL)")
    conn.execute("CREATE TABLE goods_received_notes (id VARCHAR(36) PRIMARY KEY, grn_number VARCHAR(100) NOT NULL UNIQUE, po_id VARCHAR(36) NOT NULL, invoice_id VARCHAR(36), supplier_id VARCHAR(36) NOT NULL, received_date DATETIME, receiver_name VARCHAR(100), status VARCHAR(50), total_accepted_value FLOAT NOT NULL, total_discrepancy_value FLOAT NOT NULL, notes TEXT)")
    conn.execute("CREATE TABLE grn_items (id VARCHAR(36) PRIMARY KEY, grn_id VARCHAR(36) NOT NULL, item_name VARCHAR(200) NOT NULL, po_qty FLOAT NOT NULL, invoiced_qty FLOAT NOT NULL, received_qty FLOAT NOT NULL, damaged_qty FLOAT NOT NULL, missing_qty FLOAT NOT NULL, accepted_qty FLOAT NOT NULL, unit VARCHAR(50) NOT NULL, unit_price FLOAT NOT NULL, discrepancy_type VARCHAR(50), discrepancy_cost FLOAT NOT NULL, remarks TEXT)")
    conn.execute("CREATE TABLE voice_audit_logs (id VARCHAR(36) PRIMARY KEY, session_id VARCHAR(100) NOT NULL, speaker VARCHAR(20) NOT NULL, transcript TEXT NOT NULL, language VARCHAR(30), intent VARCHAR(100), raw_entities TEXT, created_at DATETIME)")
    conn.commit()
    conn.close()

    from backend.database import init_db, seed_demo_data_if_empty, GoodsReceivedNote
    _, LocalSess = init_db(f"sqlite:///{db_file}")
    assert seed_demo_data_if_empty(LocalSess) is True
    db = LocalSess()
    try:
        assert db.query(GoodsReceivedNote).count() == 6
    finally:
        db.close()
