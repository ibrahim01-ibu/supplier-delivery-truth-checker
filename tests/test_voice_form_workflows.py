"""Tests for Voice-Controlled Supplier, Purchase Order, and Supplier Invoice Workflows."""
from pathlib import Path
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient

from backend.main import app, engine
from backend.database import Base
from backend.asr_service import ASRResult


@pytest.fixture(autouse=True)
def setup_clean_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield


def _start_wf(client: TestClient, wf_type: str, language: str = "en-IN") -> str:
    r = client.post("/api/voice/workflow/start", json={"workflow_type": wf_type, "language": language})
    assert r.status_code == 200
    return r.json()["workflow_session_id"]


def _say(client: TestClient, wf_id: str, transcript: str, seq: str = None) -> dict:
    payload = {"workflow_session_id": wf_id, "transcript": transcript, "language": "en-IN"}
    if seq:
        payload["sequence_id"] = seq
    r = client.post("/api/voice/workflow/utterance", json=payload)
    assert r.status_code == 200
    return r.json()


def test_voice_created_supplier_and_cancellation():
    client = TestClient(app)

    # Cancel flow saves nothing
    wf_cancel = _start_wf(client, "supplier")
    _say(client, wf_cancel, "Temp Supplier")
    res_c = _say(client, wf_cancel, "Cancel")
    assert res_c["state"] == "CANCELLED"
    assert len(client.get("/api/suppliers").json()) == 0

    # Full supplier creation flow with explicit confirmation
    wf_id = _start_wf(client, "supplier")
    r1 = _say(client, wf_id, "Sri Murugan Traders")
    assert r1["state"] == "AWAITING_PHONE"
    r2 = _say(client, wf_id, "9876543210")
    assert r2["state"] == "AWAITING_GSTIN"
    r3 = _say(client, wf_id, "skip")
    assert r3["state"] == "AWAITING_CONFIRMATION"
    assert "Sri Murugan Traders" in r3["prompt"]
    # Not saved before confirmation
    assert len(client.get("/api/suppliers").json()) == 0

    r4 = _say(client, wf_id, "Confirm")
    assert r4["state"] == "COMPLETED"
    suppliers = client.get("/api/suppliers").json()
    assert len(suppliers) == 1
    assert suppliers[0]["name"] == "Sri Murugan Traders"
    assert suppliers[0]["contact_phone"] == "9876543210"


def test_voice_created_po_multiple_items_and_corrections():
    client = TestClient(app)
    wf_id = _start_wf(client, "po")

    assert _say(client, wf_id, "PO 105")["state"] == "AWAITING_SUPPLIER"
    assert _say(client, wf_id, "Sri Murugan Traders")["state"] == "AWAITING_ITEM"
    assert _say(client, wf_id, "50 bags of Ponni rice at 2000 rupees per bag")["state"] == "AWAITING_MORE_ITEMS"
    assert _say(client, wf_id, "Add 20 boxes of cooking oil at 1500 rupees per box")["state"] == "AWAITING_MORE_ITEMS"

    # Ambiguous correction when 2 items exist without naming item
    r_ambig = _say(client, wf_id, "Change the quantity to 60")
    assert "Which item" in r_ambig["prompt"]

    # Specific item correction in Tanglish
    r_corr = _say(client, wf_id, "Change Ponni Rice quantity to 60")
    assert "60" in r_corr["prompt"]

    # Done -> readback with total (60*2000 + 20*1500 = 150000)
    r_rev = _say(client, wf_id, "Done")
    assert r_rev["state"] == "AWAITING_CONFIRMATION"
    assert "150,000.00" in r_rev["prompt"]
    assert len(client.get("/api/purchase-orders").json()) == 0

    # Explicit confirmation saves
    r_done = _say(client, wf_id, "Confirm பண்றேன்")
    assert r_done["state"] == "COMPLETED"
    pos = client.get("/api/purchase-orders").json()
    assert len(pos) == 1
    assert pos[0]["po_number"] == "PO-105"
    assert len(pos[0]["items"]) == 2
    assert pos[0]["total_expected_amount"] == 150000.0


def test_duplicate_po_number_rejected():
    client = TestClient(app)
    client.post(
        "/api/purchase-orders",
        json={
            "po_number": "PO-105",
            "supplier_name": "Sri Murugan Traders",
            "items": [{"item_name": "Rice", "expected_qty": 10, "unit": "bag", "unit_price": 1000}],
        },
    )
    wf_id = _start_wf(client, "po")
    r_dup = _say(client, wf_id, "PO 105")
    assert r_dup["state"] == "AWAITING_PO_NUMBER"
    assert "already exists" in r_dup["prompt"]


def test_voice_created_invoice_validations_and_save():
    client = TestClient(app)
    client.post(
        "/api/purchase-orders",
        json={
            "po_number": "PO-105",
            "supplier_name": "Sri Murugan Traders",
            "items": [{"item_name": "Ponni Rice", "expected_qty": 50, "unit": "bag", "unit_price": 2000}],
        },
    )

    wf_id = _start_wf(client, "invoice")
    assert _say(client, wf_id, "INV 205")["state"] == "AWAITING_PO_NUMBER"

    # Invalid PO reference
    r_bad_po = _say(client, wf_id, "PO 999")
    assert r_bad_po["state"] == "AWAITING_PO_NUMBER"
    assert "not found" in r_bad_po["prompt"]

    # Valid PO reference
    assert _say(client, wf_id, "PO 105")["state"] == "AWAITING_SUPPLIER"

    # Supplier mismatch
    r_mismatch = _say(client, wf_id, "Other Traders")
    assert r_mismatch["state"] == "AWAITING_SUPPLIER"
    assert "mismatch" in r_mismatch["prompt"].lower()

    # Matching supplier + item + price correction + confirm
    assert _say(client, wf_id, "Sri Murugan Traders")["state"] == "AWAITING_ITEM"
    assert _say(client, wf_id, "50 bags of Ponni rice at 2050 rupees per bag")["state"] == "AWAITING_MORE_ITEMS"
    _say(client, wf_id, "Change price to 2100")
    r_rev = _say(client, wf_id, "Done")
    assert r_rev["state"] == "AWAITING_CONFIRMATION"
    assert "105,000.00" in r_rev["prompt"]
    assert len(client.get("/api/invoices").json()) == 0

    r_save = _say(client, wf_id, "Yes, save it")
    assert r_save["state"] == "COMPLETED"
    invs = client.get("/api/invoices").json()
    assert len(invs) == 1
    assert invs[0]["invoice_number"] == "INV-205"
    assert invs[0]["billed_amount"] == 105000.0

    # Duplicate invoice rejected
    wf_dup = _start_wf(client, "invoice")
    r_dup = _say(client, wf_dup, "INV 205")
    assert r_dup["state"] == "AWAITING_INVOICE_NUMBER"
    assert "already exists" in r_dup["prompt"]


def test_global_command_routing_for_tamil_tanglish_and_audio_endpoint():
    client = TestClient(app)

    for phrase, expected_intent in [
        ("Create a purchase order", "open_create_po"),
        ("PO create பண்ணு", "open_create_po"),
        ("Add supplier invoice", "open_create_invoice"),
        ("Invoice save பண்ணு", "open_create_invoice"),
        ("Add a new supplier", "open_create_supplier"),
        ("சப்ளையர் சேர்", "open_create_supplier"),
    ]:
        r = client.post("/api/voice/command", json={"transcript": phrase, "current_page": "home"})
        assert r.status_code == 200
        assert r.json()["command"]["intent"] == expected_intent

    # Audio endpoint for PO workflow with Tanglish utterance
    wf_id = _start_wf(client, "po")
    _say(client, wf_id, "PO 201")
    _say(client, wf_id, "Kaveri Farms")
    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        mock_asr.return_value = ASRResult(
            transcript="50 bags rice at 1200 rupees add பண்ணு",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            detected_language="ta-IN",
            latency_ms=42.0,
        )
        r_aud = client.post(
            "/api/voice/workflow/audio",
            data={"workflow_session_id": wf_id, "sequence_id": "wf_aud_1", "language": "unknown"},
            files={"audio": ("utterance.wav", b"RIFFmockwav", "audio/wav")},
        )
        assert r_aud.status_code == 200
        body = r_aud.json()
        assert body["state"] == "AWAITING_MORE_ITEMS"
        assert len(body["form_data"]["items"]) == 1
        assert body["form_data"]["items"][0]["expected_qty"] == 50.0
        assert body["form_data"]["items"][0]["unit_price"] == 1200.0


def test_frontend_contains_modal_voice_controls():
    index_html = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
    app_js = (Path(__file__).resolve().parent.parent / "frontend" / "app.js").read_text(encoding="utf-8")
    for el_id in ("btn-po-voice", "btn-inv-voice", "btn-supp-voice", "modal-supplier", "btn-dash-add-supplier"):
        assert el_id in index_html
    assert "startFormVoiceWorkflow" in app_js
    assert "/api/voice/workflow/audio" in app_js


def test_case_insensitive_supplier_lookup_and_reuse():
    client = TestClient(app)
    client.post("/api/suppliers", json={"name": "Sri Murugan Traders"})

    # Duplicate supplier check across casing variants
    for variant in ("Sri Murugan Traders", "sri murugan traders", "SRI MURUGAN TRADERS"):
        wf_s = _start_wf(client, "supplier")
        r = _say(client, wf_s, variant)
        assert r["state"] == "AWAITING_SUPPLIER_NAME"
        assert "already exists" in r["prompt"]

    # PO workflow reuses canonical existing supplier without duplicating
    wf_po = _start_wf(client, "po")
    assert _say(client, wf_po, "PO 305")["state"] == "AWAITING_SUPPLIER"
    r_supp = _say(client, wf_po, "sri murugan traders")
    assert r_supp["state"] == "AWAITING_ITEM"
    assert r_supp["form_data"]["supplier_name"] == "Sri Murugan Traders"
    assert _say(client, wf_po, "10 bags rice at 1000 rupees")["state"] == "AWAITING_MORE_ITEMS"
    assert _say(client, wf_po, "Done")["state"] == "AWAITING_CONFIRMATION"
    assert _say(client, wf_po, "Confirm")["state"] == "COMPLETED"
    assert len(client.get("/api/suppliers").json()) == 1


def test_post_completion_audio_queue_tts_resume_and_manual_submit_cleanup():
    app_js = (Path(__file__).resolve().parent.parent / "frontend" / "app.js").read_text(encoding="utf-8")

    # Bug 1: Mode-aware audio queue guard
    assert "function canUploadVoiceAudio()" in app_js
    assert "return !isSessionCompleted || Boolean(globalCommandModeActive) || Boolean(activeFormWorkflowId);" in app_js
    assert "if (!canUploadVoiceAudio()) return;" in app_js
    assert "while (audioUploadQueue.length > 0 && canUploadVoiceAudio())" in app_js

    # Bug 2: Mode-aware TTS resume & cancelled form cleanup
    assert "const hasSecondaryVoiceMode = Boolean(globalCommandModeActive || activeFormWorkflowId);" in app_js
    assert "if (receivingCompleted && !hasSecondaryVoiceMode)" in app_js
    assert "stopSarvamAudioPipeline(\"ready\", \"Paused\");" in app_js

    # Bug 3: Manual PO and Invoice submission clears matching workflow only after res.ok
    assert 'if (activeFormWorkflowType === "po") {\n      clearActiveFormWorkflow();\n    }' in app_js
    assert 'if (activeFormWorkflowType === "invoice") {\n          clearActiveFormWorkflow();\n        }' in app_js

