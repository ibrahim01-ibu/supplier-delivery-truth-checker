"""Adversarial QA tests for forensic SHA-256 evidence, /verify/{grn_id}, ERP export, and /health."""
import csv
import io
import re
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from backend.database import Base, GoodsReceivedNote
from backend.main import SessionLocal, app, engine

SAMPLE_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
def setup_clean_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


def _create_discrepancy_grn(
    client: TestClient,
    invoice_number: str = "INV-FORENSIC-1",
    supplier_name: str = "Madurai Agro Traders",
) -> str:
    """Create a standalone invoice and complete a receiving session with shortage & damage."""
    inv_resp = client.post(
        "/api/invoices",
        json={
            "invoice_number": invoice_number,
            "supplier_name": supplier_name,
            "items": [
                {
                    "item_name": "Ponni Rice 25kg",
                    "invoiced_qty": 20.0,
                    "unit": "bag",
                    "unit_price": 1500.0,
                }
            ],
        },
    )
    assert inv_resp.status_code == 200, inv_resp.text
    inv_id = inv_resp.json()["id"]

    start_resp = client.post("/api/receiving/start", json={"invoice_id": inv_id})
    assert start_resp.status_code == 200, start_resp.text
    sess_id = start_resp.json()["session_id"]

    r1 = client.post(
        "/api/receiving/utterance",
        json={"session_id": sess_id, "transcript": "18 received, 2 damaged", "asr_engine": "manual"},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["state"] == "CONFIRM_ITEM"

    r2 = client.post(
        "/api/receiving/utterance",
        json={"session_id": sess_id, "transcript": "yes correct", "asr_engine": "manual"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["state"] == "REVIEW_SUMMARY"

    r3 = client.post(
        "/api/receiving/utterance",
        json={"session_id": sess_id, "transcript": "yes confirm", "asr_engine": "manual"},
    )
    assert r3.status_code == 200, r3.text
    assert r3.json()["state"] == "COMPLETED"
    return r3.json()["grn_id"]


def _upload_evidence(client: TestClient, grn_id: str) -> dict:
    resp = client.post(
        f"/api/grns/{grn_id}/evidence",
        data={"recorded_by": "Receiving Officer", "captured_at": "2026-12-09T14:30:00+05:30"},
        files={"file": ("damage.png", SAMPLE_PNG_BYTES, "image/png")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_forensic_sha256_and_evidence_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv("EVIDENCE_DIR", str(tmp_path / "evidence"))
    client = TestClient(app)

    grn_id = _create_discrepancy_grn(client, invoice_number="INV-SHA-001")
    ev = _upload_evidence(client, grn_id)

    sha = ev.get("evidence_sha256")
    assert isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha), f"Invalid SHA-256: {sha!r}"
    assert f"/verify/{grn_id}" in ev.get("verify_url", "")

    with SessionLocal() as db:
        grn = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_id).first()
        assert grn is not None
        assert grn.evidence_sha256 == sha
        assert grn.evidence_data_url is not None and grn.evidence_data_url.startswith("data:image/")
        assert grn.supplier_ack_status == "PENDING"


def test_verify_grn_html_rendering(tmp_path, monkeypatch):
    monkeypatch.setenv("EVIDENCE_DIR", str(tmp_path / "evidence"))
    client = TestClient(app)

    grn_id = _create_discrepancy_grn(
        client, invoice_number="INV-VERIFY-002", supplier_name="Kovai Grain Mills"
    )
    ev = _upload_evidence(client, grn_id)
    sha = ev["evidence_sha256"]

    resp = client.get(f"/verify/{grn_id}")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    html = resp.text
    assert "Kovai Grain Mills" in html
    assert "INV-VERIFY-002" in html
    assert "MSMED" in html
    assert "2(b)" in html
    assert sha in html

    missing = client.get("/verify/nonexistent-grn-id")
    assert missing.status_code == 404


def test_verify_respond_state_transitions(tmp_path, monkeypatch):
    monkeypatch.setenv("EVIDENCE_DIR", str(tmp_path / "evidence"))
    client = TestClient(app)

    grn_ack = _create_discrepancy_grn(client, invoice_number="INV-ACK-003")
    _upload_evidence(client, grn_ack)

    ack_resp = client.post(f"/api/verify/{grn_ack}/respond", json={"status": "ACKNOWLEDGED"})
    assert ack_resp.status_code == 200, ack_resp.text
    assert ack_resp.json().get("supplier_ack_status") == "ACKNOWLEDGED"

    with SessionLocal() as db:
        row = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_ack).first()
        assert row.supplier_ack_status == "ACKNOWLEDGED"
        assert row.supplier_ack_at is not None

    grn_con = _create_discrepancy_grn(client, invoice_number="INV-CON-004")
    _upload_evidence(client, grn_con)

    con_resp = client.post(f"/api/verify/{grn_con}/respond", json={"status": "CONTESTED"})
    assert con_resp.status_code == 200, con_resp.text
    assert con_resp.json().get("supplier_ack_status") == "CONTESTED"

    with SessionLocal() as db:
        row2 = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_con).first()
        assert row2.supplier_ack_status == "CONTESTED"
        assert row2.supplier_ack_at is not None

    bad_resp = client.post(f"/api/verify/{grn_con}/respond", json={"status": "INVALID_STATE"})
    assert bad_resp.status_code in (400, 422)


def test_grn_export_formats(tmp_path, monkeypatch):
    monkeypatch.setenv("EVIDENCE_DIR", str(tmp_path / "evidence"))
    client = TestClient(app)

    grn_id = _create_discrepancy_grn(
        client, invoice_number="INV-EXP-005", supplier_name="Thanjavur Pulses"
    )
    ev = _upload_evidence(client, grn_id)

    # 1. TallyPrime XML
    xml_resp = client.get(f"/api/grns/{grn_id}/export?format=tally_xml")
    assert xml_resp.status_code == 200, xml_resp.text
    assert "xml" in xml_resp.headers.get("content-type", "").lower()
    root = ET.fromstring(xml_resp.text)
    assert root.tag is not None
    assert "Thanjavur Pulses" in xml_resp.text

    # 2. Zoho / RazorpayX JSON
    json_resp = client.get(f"/api/grns/{grn_id}/export?format=zoho_json")
    assert json_resp.status_code == 200, json_resp.text
    payload = json_resp.json()
    for key in (
        "grn_id",
        "invoice_number",
        "line_items",
        "disputed_value",
        "evidence_sha256",
        "verify_url",
        "sec_2b_objection_logged_at",
    ):
        assert key in payload, f"Missing key {key} in zoho_json export"
    assert payload["grn_id"] == grn_id
    assert payload["invoice_number"] == "INV-EXP-005"
    assert payload["evidence_sha256"] == ev["evidence_sha256"]
    assert isinstance(payload["line_items"], list) and len(payload["line_items"]) == 1
    assert payload["disputed_value"] == 6000.0  # (2 missing + 2 damaged) * 1500

    # 3. CSV
    csv_resp = client.get(f"/api/grns/{grn_id}/export?format=csv")
    assert csv_resp.status_code == 200, csv_resp.text
    assert "text/csv" in csv_resp.headers.get("content-type", "").lower()
    rows = list(csv.reader(io.StringIO(csv_resp.text)))
    assert len(rows) >= 2

    # 4. Invalid format & missing GRN
    assert client.get(f"/api/grns/{grn_id}/export?format=unknown").status_code in (400, 422)
    assert client.get("/api/grns/nonexistent-grn-id/export?format=zoho_json").status_code == 404


def test_health_endpoint():
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "status" in data
    assert "db" in data
    assert "sarvam_configured" in data
