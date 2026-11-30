"""End-to-End API and Voice Interaction Workflow Test.
Tests the entire lifecycle:
1. Empty database verification.
2. Creating a Purchase Order.
3. Voice-controlled conversational receiving (Tamil & English utterances).
4. Deterministic reconciliation and shortage/damage calculation.
5. Confirmation and Goods Received Note (GRN) generation.
6. Verification of generated GRN report.
"""
import pytest
from fastapi.testclient import TestClient
from backend.main import app, engine
from backend.database import Base

@pytest.fixture(autouse=True)
def setup_clean_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)

def test_full_conversational_receiving_flow():
    client = TestClient(app)

    # 1. Health check & empty database check
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["database_empty_by_default"] is True

    suppliers_resp = client.get("/api/suppliers")
    assert len(suppliers_resp.json()) == 0

    # 2. Add real business Purchase Order (PO-501)
    # 50 bags Ponni Rice @ ₹2,000 = ₹100,000
    # 20 bags Toor Dal @ ₹1,500 = ₹30,000
    po_payload = {
        "po_number": "PO-501",
        "supplier_name": "Sri Murugan Traders",
        "items": [
            {"item_name": "Ponni Rice 25kg", "expected_qty": 50, "unit": "bag", "unit_price": 2000.0},
            {"item_name": "Toor Dal 25kg", "expected_qty": 20, "unit": "bag", "unit_price": 1500.0}
        ]
    }
    po_resp = client.post("/api/purchase-orders", json=po_payload)
    assert po_resp.status_code == 200
    assert po_resp.json()["total_expected_amount"] == 130000.0

    # 3. Start Voice Receiving Session in Tamil
    start_resp = client.post("/api/receiving/start", json={"language": "ta-IN"})
    assert start_resp.status_code == 200
    session_id = start_resp.json()["session_id"]
    assert start_resp.json()["state"] == "SELECT_SUPPLIER"

    # Turn 1: Employee speaks supplier name / PO
    # Spoken: "Sri Murugan Traders வந்திருக்காங்க"
    turn1 = client.post("/api/receiving/utterance", json={
        "session_id": session_id,
        "transcript": "Sri Murugan Traders வந்திருக்காங்க",
        "language": "ta-IN"
    })
    assert turn1.status_code == 200
    assert turn1.json()["state"] == "CONFIRM_ORDER"

    # Turn 2: Employee confirms to start inspecting items
    # Spoken: "சரி தொடங்கலாம்"
    turn2 = client.post("/api/receiving/utterance", json={
        "session_id": session_id,
        "transcript": "சரி தொடங்கலாம்",
        "language": "ta-IN"
    })
    assert turn2.status_code == 200
    assert turn2.json()["state"] == "RECEIVING_ITEM"
    assert "Ponni Rice" in turn2.json()["prompt"]

    # Turn 3: Item 1 inspection - 45 received, 5 damaged
    # Spoken: "நாப்பத்தி அஞ்சு மூட்டை வந்தது ஐந்து சேதம்"
    turn3 = client.post("/api/receiving/utterance", json={
        "session_id": session_id,
        "transcript": "நாப்பத்தி அஞ்சு மூட்டை வந்தது ஐந்து சேதம்",
        "language": "ta-IN"
    })
    assert turn3.status_code == 200
    assert turn3.json()["state"] == "CONFIRM_ITEM"
    pending = turn3.json()["pending_item"]
    assert pending["received_qty"] == 45.0
    assert pending["damaged_qty"] == 5.0
    assert pending["missing_qty"] == 5.0  # 50 expected - 45 received

    # Turn 4: Employee confirms Item 1 count
    # Spoken: "ஆம், கரெக்ட்"
    turn4 = client.post("/api/receiving/utterance", json={
        "session_id": session_id,
        "transcript": "ஆம், கரெக்ட்",
        "language": "ta-IN"
    })
    assert turn4.status_code == 200
    assert turn4.json()["state"] == "RECEIVING_ITEM"
    assert "Toor Dal" in turn4.json()["prompt"]

    # Turn 5: Item 2 inspection - 20 bags all clean
    # Spoken: "இருபது மூட்டை முழுசா வந்தது"
    turn5 = client.post("/api/receiving/utterance", json={
        "session_id": session_id,
        "transcript": "இருபது மூட்டை முழுசா வந்தது",
        "language": "ta-IN"
    })
    assert turn5.status_code == 200
    assert turn5.json()["state"] == "CONFIRM_ITEM"
    assert turn5.json()["pending_item"]["received_qty"] == 20.0
    assert turn5.json()["pending_item"]["damaged_qty"] == 0.0

    # Turn 6: Confirm Item 2
    # Spoken: "சரி"
    turn6 = client.post("/api/receiving/utterance", json={
        "session_id": session_id,
        "transcript": "சரி",
        "language": "ta-IN"
    })
    assert turn6.status_code == 200
    assert turn6.json()["state"] == "REVIEW_SUMMARY"
    # Total discrepancy should be:
    # 5 missing Ponni Rice @ 2000 = 10,000
    # 5 damaged Ponni Rice @ 2000 = 10,000
    # Total discrepancy = 20,000
    assert turn6.json()["summary"]["total_discrepancy_value"] == 20000.0
    assert turn6.json()["summary"]["suggested_debit_note_amount"] == 20000.0

    # Turn 7: Employee confirms and commits GRN creation
    # Spoken: "உறுதி செய்கிறேன்"
    turn7 = client.post("/api/receiving/utterance", json={
        "session_id": session_id,
        "transcript": "உறுதி செய்கிறேன்",
        "language": "ta-IN"
    })
    assert turn7.status_code == 200
    assert turn7.json()["state"] == "COMPLETED"
    assert "grn_id" in turn7.json()
    assert "grn_number" in turn7.json()

    grn_id = turn7.json()["grn_id"]

    # 4. Verify GRN List & Printable Document
    grns_resp = client.get("/api/grns")
    assert len(grns_resp.json()) == 1
    assert grns_resp.json()[0]["total_discrepancy_value"] == 20000.0

    html_resp = client.get(f"/api/grns/{grn_id}/html")
    assert html_resp.status_code == 200
    assert "Goods Received Note" in html_resp.text
    assert "Debit Note: ₹20,000.00" in html_resp.text or "Proposed Supplier Debit Note: ₹20,000.00" in html_resp.text
    assert "Sri Murugan Traders" in html_resp.text
