"""Tests for Hero #2: Damaged/Expired Batch Returns & Credit Note Follow-up."""
import uuid
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from backend.database import GoodsReceivedNote, PurchaseOrder, POItem, Supplier
from backend.main import SessionLocal, app
from backend.voice_parser import extract_return_claim_metadata


def test_expired_and_damaged_return_voice_parsing_and_deterministic_math():
    meta_exp = extract_return_claim_metadata("5 box expired, batch B-204 exp 2026-11")
    assert meta_exp["claim_type"] == "EXPIRED_RETURN"
    assert meta_exp["batch_code"] == "B-204"
    assert meta_exp["expiry_date"] == "2026-11"

    meta_dmg = extract_return_claim_metadata("Damaged batch return log pannu")
    assert meta_dmg["claim_type"] == "DAMAGED_RETURN"

    sup_name = f"Kumar Return {uuid.uuid4().hex[:5]}"
    with SessionLocal() as db:
        sup = Supplier(id=str(uuid.uuid4()), name=sup_name)
        db.add(sup)
        db.flush()
        po = PurchaseOrder(
            id=str(uuid.uuid4()),
            po_number=f"PO-H2-{uuid.uuid4().hex[:5]}",
            supplier_id=sup.id,
            total_expected_amount=1200.0,
            status="PENDING",
        )
        po.items = [
            POItem(
                id=str(uuid.uuid4()),
                po_id=po.id,
                item_name="LED Bulb 9W",
                expected_qty=10.0,
                unit="piece",
                unit_price=120.0,
                total_price=1200.0,
            )
        ]
        db.add(po)
        db.commit()

    client = TestClient(app)
    sid = f"h2-{uuid.uuid4().hex[:6]}"
    r1 = client.post(
        "/api/copilot/turn",
        json={
            "session_id": sid,
            "transcript": f"{sup_name} 5 piece expired return batch B-204 exp 2026-11",
        },
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["action"] == "COMPOUND_RECEIVE"
    c1 = b1["card_data"]
    assert c1["claim_type"] == "EXPIRED_RETURN"
    assert c1["batch_code"] == "B-204"
    assert c1["expiry_date"] == "2026-11"
    assert c1["received_qty"] == 5.0
    assert c1["discrepancy_cost"] == 600.0  # 5 * 120 deterministic


def test_expired_return_persistence_and_verify_html_rendering():
    sup_name = f"Expiry Sup {uuid.uuid4().hex[:5]}"
    client = TestClient(app)
    sid = f"h2-v-{uuid.uuid4().hex[:6]}"

    r1 = client.post(
        "/api/copilot/turn",
        json={
            "session_id": sid,
            "transcript": f"{sup_name} 4 piece expired return batch B-909",
        },
    )
    assert r1.status_code == 200

    r2 = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "confirm"})
    assert r2.status_code == 200
    saved = r2.json()["card_data"]
    assert saved["saved"] is True
    assert saved["claim_type"] == "EXPIRED_RETURN"
    assert saved["batch_code"] == "B-909"

    grn_id = saved["grn_id"]
    page = client.get(f"/verify/{grn_id}")
    assert page.status_code == 200
    assert "Damaged / Expired Batch Return Claim" in page.text
    assert "GST Credit Note" in page.text
    assert "B-909" in page.text
    assert "EXPIRED_RETURN" in page.text


def test_credit_notes_summary_totals_aging_and_supplier_filter():
    uid = uuid.uuid4().hex[:5]
    sup_a_name = f"AlphaCN-{uid}"
    sup_b_name = f"BetaCN-{uid}"

    with SessionLocal() as db:
        sup_a = Supplier(id=str(uuid.uuid4()), name=sup_a_name)
        sup_b = Supplier(id=str(uuid.uuid4()), name=sup_b_name)
        db.add_all([sup_a, sup_b])
        db.flush()

        g1 = GoodsReceivedNote(
            id=str(uuid.uuid4()),
            grn_number=f"GRN-CN1-{uid}",
            supplier_id=sup_a.id,
            received_date=datetime.utcnow() - timedelta(days=5),
            dispute_status="OPEN",
            supplier_ack_status="PENDING",
            claim_type="EXPIRED_RETURN",
            batch_code="B-101",
            total_accepted_value=0.0,
            total_discrepancy_value=750.0,
        )
        g2 = GoodsReceivedNote(
            id=str(uuid.uuid4()),
            grn_number=f"GRN-CN2-{uid}",
            supplier_id=sup_b.id,
            received_date=datetime.utcnow() - timedelta(days=2),
            dispute_status="OPEN",
            supplier_ack_status="PENDING",
            claim_type="DAMAGED_RETURN",
            total_accepted_value=0.0,
            total_discrepancy_value=250.0,
        )
        db.add_all([g1, g2])
        db.commit()

    client = TestClient(app)
    res_all = client.get("/api/credit-notes/summary")
    assert res_all.status_code == 200
    all_data = res_all.json()
    assert all_data["pending_count"] >= 2
    assert all_data["total_pending_inr"] >= 1000.0

    res_a = client.get(f"/api/credit-notes/summary?supplier={sup_a_name}")
    assert res_a.status_code == 200
    a_data = res_a.json()
    assert a_data["pending_count"] == 1
    assert a_data["total_pending_inr"] == 750.0
    assert a_data["items"][0]["days_pending"] >= 5
    assert a_data["items"][0]["claim_type"] == "EXPIRED_RETURN"


def test_remind_endpoint_increments_count_and_generates_whatsapp():
    uid = uuid.uuid4().hex[:5]
    with SessionLocal() as db:
        sup = Supplier(id=str(uuid.uuid4()), name=f"RemindSup-{uid}")
        db.add(sup)
        db.flush()
        grn = GoodsReceivedNote(
            id=str(uuid.uuid4()),
            grn_number=f"GRN-REM-{uid}",
            supplier_id=sup.id,
            received_date=datetime.utcnow() - timedelta(days=3),
            dispute_status="OPEN",
            supplier_ack_status="PENDING",
            claim_type="DAMAGED_RETURN",
            batch_code="B-303",
            total_accepted_value=0.0,
            total_discrepancy_value=480.0,
        )
        db.add(grn)
        db.commit()
        grn_id = grn.id

    client = TestClient(app)
    r1 = client.post(f"/api/grns/{grn_id}/remind")
    assert r1.status_code == 200
    j1 = r1.json()
    assert j1["reminder_count"] == 1
    assert j1["disputed_amount"] == 480.0
    assert j1["days_pending"] >= 3
    assert f"/verify/{grn_id}" in j1["whatsapp_message"]
    assert "480.00" in j1["whatsapp_message"]
    assert j1["wa_url"].startswith("https://wa.me/?text=")

    r2 = client.post(f"/api/grns/{grn_id}/remind")
    assert r2.status_code == 200
    assert r2.json()["reminder_count"] == 2


def test_scan_return_label_ocr_and_graceful_fallback(monkeypatch):
    from unittest.mock import patch
    from backend.voice_orchestrator import COPILOT_SESSIONS

    client = TestClient(app)
    sid = f"h2-lbl-{uuid.uuid4().hex[:6]}"
    COPILOT_SESSIONS[sid] = {"pending_draft": {}, "reconciled_preview": {}}

    async def fake_label_ocr(image_bytes, mime_type="image/jpeg"):
        return {"batch_code": "B-777", "expiry_date": "2026-12", "mrp": 150.0}

    with patch("backend.main.extract_batch_label_from_image", side_effect=fake_label_ocr):
        res = client.post(
            "/api/returns/scan-label",
            files={"file": ("label.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg")},
            data={"session_id": sid},
        )
    assert res.status_code == 200
    body = res.json()
    assert body["batch_code"] == "B-777"
    assert body["expiry_date"] == "2026-12"
    assert body["mrp"] == 150.0
    assert COPILOT_SESSIONS[sid]["pending_draft"]["batch_code"] == "B-777"

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    res_fb = client.post(
        "/api/returns/scan-label",
        files={"file": ("label.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg")},
    )
    assert res_fb.status_code == 200
    assert res_fb.json() == {"batch_code": None, "expiry_date": None, "mrp": None}


def test_deterministic_net_payable_voice_query():
    import random, string
    uid = "".join(random.choices(string.ascii_lowercase, k=6))
    sup_name = f"PayGuardSup-{uid}"
    with SessionLocal() as db:
        sup = Supplier(id=str(uuid.uuid4()), name=sup_name)
        db.add(sup)
        db.flush()
        grn = GoodsReceivedNote(
            id=str(uuid.uuid4()),
            grn_number=f"GRN-PAY-{uid}",
            supplier_id=sup.id,
            dispute_status="OPEN",
            supplier_ack_status="PENDING",
            claim_type="EXPIRED_RETURN",
            total_accepted_value=0.0,
            total_discrepancy_value=3200.0,
        )
        db.add(grn)
        db.commit()

    client = TestClient(app)
    res = client.post(
        "/api/copilot/turn",
        json={
            "session_id": f"pay-{uid}",
            "transcript": f"{sup_name}-ku 50000 pay pannanum",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["action"] == "QUERY_NET_PAYABLE"
    card = data["card_data"]
    assert card["gross_amount"] == 50000.0
    assert card["total_disputed_value"] == 3200.0
    assert card["net_payable"] == 46800.0
    assert "46,800" in data["reply_text"]

    # Bare "pannanum" without payment context must NOT trigger QUERY_NET_PAYABLE
    from backend.voice_parser import extract_payment_check_query
    assert extract_payment_check_query("8 petti receive pannanum") is None
    assert extract_payment_check_query("bill scan pannanum") is None


def test_settle_credit_note_zeroes_pending_summary():
    import random, string
    uid = "".join(random.choices(string.ascii_lowercase, k=6))
    sup_name = f"SettleSup-{uid}"
    with SessionLocal() as db:
        sup = Supplier(id=str(uuid.uuid4()), name=sup_name)
        db.add(sup)
        db.flush()
        grn = GoodsReceivedNote(
            id=str(uuid.uuid4()),
            grn_number=f"GRN-SET-{uid}",
            supplier_id=sup.id,
            dispute_status="OPEN",
            supplier_ack_status="PENDING",
            claim_type="DAMAGED_RETURN",
            total_accepted_value=0.0,
            total_discrepancy_value=950.0,
        )
        db.add(grn)
        db.commit()
        grn_id = grn.id

    client = TestClient(app)
    before = client.get(f"/api/credit-notes/summary?supplier={sup_name}").json()
    assert before["pending_count"] == 1
    assert before["total_pending_inr"] == 950.0

    settle_res = client.post(
        f"/api/grns/{grn_id}/settle",
        json={"credit_note_ref": "CN-2026-88"},
    )
    assert settle_res.status_code == 200
    sj = settle_res.json()
    assert sj["dispute_status"] == "SETTLED"
    assert sj["supplier_ack_status"] == "PENDING"
    assert sj["credit_note_ref"] == "CN-2026-88"

    after = client.get(f"/api/credit-notes/summary?supplier={sup_name}").json()
    assert after["pending_count"] == 0
    assert after["total_pending_inr"] == 0.0

    # Reopening via PATCH .../dispute-status must clear settled_at and restore pending summary
    reopen = client.patch(f"/api/grns/{grn_id}/dispute-status", json={"dispute_status": "OPEN"})
    assert reopen.status_code == 200
    with SessionLocal() as db:
        refreshed = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_id).first()
        assert refreshed.settled_at is None
        assert refreshed.supplier_ack_status == "PENDING"
    restored = client.get(f"/api/credit-notes/summary?supplier={sup_name}").json()
    assert restored["pending_count"] == 1
    assert restored["total_pending_inr"] == 950.0

    # Settling a CONTESTED claim must be rejected with 409
    with SessionLocal() as db:
        row = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_id).first()
        row.supplier_ack_status = "CONTESTED"
        db.commit()
    contested_res = client.post(f"/api/grns/{grn_id}/settle", json={})
    assert contested_res.status_code == 409


def test_tally_xml_emits_debit_note_for_expired_and_damaged_returns():
    uid = uuid.uuid4().hex[:5]
    with SessionLocal() as db:
        sup = Supplier(id=str(uuid.uuid4()), name=f"TallySup-{uid}")
        db.add(sup)
        db.flush()
        grn_exp = GoodsReceivedNote(
            id=str(uuid.uuid4()),
            grn_number=f"GRN-TEXP-{uid}",
            supplier_id=sup.id,
            claim_type="EXPIRED_RETURN",
            dispute_status="OPEN",
            total_accepted_value=0.0,
            total_discrepancy_value=500.0,
        )
        grn_clean = GoodsReceivedNote(
            id=str(uuid.uuid4()),
            grn_number=f"GRN-TCLN-{uid}",
            supplier_id=sup.id,
            claim_type="SHORTAGE",
            dispute_status="NONE",
            total_accepted_value=1000.0,
            total_discrepancy_value=0.0,
        )
        db.add_all([grn_exp, grn_clean])
        db.commit()
        exp_id = grn_exp.id
        cln_id = grn_clean.id

    client = TestClient(app)
    xml_exp = client.get(f"/api/grns/{exp_id}/export?format=tally_xml")
    assert xml_exp.status_code == 200
    assert 'VCHTYPE="Debit Note"' in xml_exp.text

    xml_cln = client.get(f"/api/grns/{cln_id}/export?format=tally_xml")
    assert xml_cln.status_code == 200
    assert 'VCHTYPE="Receipt Note"' in xml_cln.text
