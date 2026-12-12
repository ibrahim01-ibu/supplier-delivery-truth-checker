"""Tests for strict language lock, phonetic supplier matching, mid-turn corrections, anomaly guard, and Tier 2 NLU."""
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.database import Supplier
from backend.main import SessionLocal, app
from backend.tts_service import _resolve_voice
from backend.voice_orchestrator import _match_supplier_from_transcript
from backend.voice_parser import detect_turn_language


def test_strict_language_lock_inheritance_and_tts_voice():
    assert detect_turn_language("8 boxes arrived, 12 each, 2 damaged", "tanglish") == "en"
    assert detect_turn_language("8 petti vandhirukku", "en") == "tanglish"
    assert detect_turn_language("8", "en") == "en"
    assert detect_turn_language("8", "tanglish") == "tanglish"
    assert detect_turn_language("Speak in English", "tanglish") == "en"
    assert _resolve_voice("en")[1] == "en-IN-NeerjaNeural"
    assert _resolve_voice("tanglish")[1] == "ta-IN-PallaviNeural"
    assert _resolve_voice("ta")[1] == "ta-IN-PallaviNeural"

    client = TestClient(app)
    sid = f"lang-{uuid.uuid4().hex[:6]}"

    # English utterance -> English reply & lang_mode="en"
    r_en = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "8 boxes arrived"})
    assert r_en.status_code == 200
    j_en = r_en.json()
    assert j_en["lang_mode"] == "en"
    assert "How many pieces per box?" in j_en["reply_text"]

    # Numeric follow-up inherits "en"
    r_num = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "12"})
    assert r_num.status_code == 200
    j_num = r_num.json()
    assert j_num["lang_mode"] == "en"
    assert "vandhirukku" not in j_num["reply_text"]
    assert "received" in j_num["reply_text"].lower()

    # Tanglish utterance -> switches to "tanglish", then "Speak in English" switches back
    r_ta = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "8 petti vandhirukku, 12 piece each"})
    assert r_ta.status_code == 200
    assert r_ta.json()["lang_mode"] == "tanglish"

    r_sw = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "Speak in English"})
    assert r_sw.status_code == 200
    assert r_sw.json()["lang_mode"] == "en"
    assert "Switched to English" in r_sw.json()["reply_text"]


def test_phonetic_supplier_resolution():
    known = [
        {"id": "s1", "name": "Sri Murugan Traders"},
        {"id": "s2", "name": "Kumar Electricals"},
    ]
    m1, amb1 = _match_supplier_from_transcript("Got 5 boxes from Sree Murukan", known)
    assert amb1 == []
    assert m1 is not None and m1["name"] == "Sri Murugan Traders"

    m2, amb2 = _match_supplier_from_transcript("Kumaar Electricals 8 boxes", known)
    assert amb2 == []
    assert m2 is not None and m2["name"] == "Kumar Electricals"


def test_compound_multislot_and_mid_turn_correction():
    sup_name = f"Kumar Elec {uuid.uuid4().hex[:5]}"
    with SessionLocal() as db:
        db.add(Supplier(id=str(uuid.uuid4()), name=sup_name))
        db.commit()

    client = TestClient(app)
    sid = f"corr-{uuid.uuid4().hex[:6]}"
    r1 = client.post(
        "/api/copilot/turn",
        json={"session_id": sid, "transcript": f"Got 8 boxes from {sup_name}, 12 pieces each, 2 are broken"},
    )
    assert r1.status_code == 200
    c1 = r1.json()["card_data"]
    assert c1["supplier_name"] == sup_name
    assert c1["received_qty"] == 96.0
    assert c1["damaged_qty"] == 2.0

    # Mid-turn correction updates ONLY damaged count without wiping supplier/received_qty
    r2 = client.post(
        "/api/copilot/turn",
        json={"session_id": sid, "transcript": "wait no, make that 3 damaged"},
    )
    assert r2.status_code == 200
    c2 = r2.json()["card_data"]
    assert c2["supplier_name"] == sup_name
    assert c2["received_qty"] == 96.0
    assert c2["damaged_qty"] == 3.0


def test_deterministic_anomaly_guard_blocks_invalid_damaged_count():
    client = TestClient(app)
    sid = f"anom-{uuid.uuid4().hex[:6]}"
    # Force deterministic fallback path so test is hermetic against live GROQ_API_KEY
    with patch("backend.voice_orchestrator._call_groq_orchestrator", return_value=None):
        r1 = client.post(
            "/api/copilot/turn",
            json={"session_id": sid, "transcript": "5 boxes arrived, 2 each, 12 damaged"},
        )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["action"] == "ASK_CLARIFICATION"
    assert b1["card_data"]["anomaly"] == "damaged_exceeds_received"
    assert "higher than received" in b1["reply_text"]

    # Confirming must NOT save when no valid preview exists
    r2 = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "confirm"})
    assert r2.status_code == 200
    assert r2.json()["action"] == "ASK_CLARIFICATION"


def test_tier2_llm_fallback_and_graceful_out_of_scope_recovery(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    client = TestClient(app)
    sid = f"t2-{uuid.uuid4().hex[:6]}"

    async def fake_fast_llm(transcript, context=None, timeout_seconds=1.5):
        if "weather" in transcript.lower():
            return {"intent": "OUT_OF_SCOPE", "needs_clarification": True}
        return {
            "intent": "COMPOUND_RECEIVE",
            "supplier_name": "Walk-in Vendor",
            "received_qty": 24.0,
            "damaged_qty": 1.0,
            "return_qty": None,
            "claim_type": "SHORTAGE",
            "batch_code": None,
            "gross_amount": None,
            "is_correction": False,
            "needs_clarification": False,
        }

    with patch("backend.voice_orchestrator._call_groq_orchestrator", return_value=None), \
         patch("backend.voice_orchestrator.extract_voice_intent_with_llm", side_effect=fake_fast_llm):
        r_ok = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "Just dropped off some stock from Walk-in Vendor"})
        assert r_ok.status_code == 200
        assert r_ok.json()["card_data"]["received_qty"] == 24.0
        assert r_ok.json()["card_data"]["damaged_qty"] == 1.0

        r_oos = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "What is the weather today?"})
        assert r_oos.status_code == 200
        assert r_oos.json()["action"] == "ASK_CLARIFICATION"
        assert "delivery" in r_oos.json()["reply_text"].lower()

    # Timeout / None return recovers gracefully without crashing
    async def fake_timeout(*args, **kwargs):
        return None

    with patch("backend.voice_orchestrator._call_groq_orchestrator", return_value=None), \
         patch("backend.voice_orchestrator.extract_voice_intent_with_llm", side_effect=fake_timeout):
        r_to = client.post("/api/copilot/turn", json={"session_id": f"{sid}-to", "transcript": "hello there"})
        assert r_to.status_code == 200
        assert r_to.json()["action"] == "ASK_CLARIFICATION"


def test_out_of_scope_preserves_active_pending_draft_without_re_rendering_math():
    sup_name = f"Kumar Weather {uuid.uuid4().hex[:5]}"
    with SessionLocal() as db:
        db.add(Supplier(id=str(uuid.uuid4()), name=sup_name))
        db.commit()

    client = TestClient(app)
    sid = f"oos-{uuid.uuid4().hex[:6]}"

    with patch("backend.voice_orchestrator._call_groq_orchestrator", return_value=None), \
         patch("backend.voice_orchestrator.extract_voice_intent_with_llm", return_value={"intent": "OUT_OF_SCOPE", "needs_clarification": True}):
        # Turn 1: create active pending_draft
        r1 = client.post(
            "/api/copilot/turn",
            json={"session_id": sid, "transcript": f"Got 8 boxes from {sup_name}, 12 pieces each, 2 are broken"},
        )
        assert r1.status_code == 200
        assert r1.json()["card_data"]["received_qty"] == 96.0

        # Turn 2: unrelated out-of-scope chatter must NOT repeat box math or wipe draft
        r2 = client.post(
            "/api/copilot/turn",
            json={"session_id": sid, "transcript": "What's the weather in Bangalore?"},
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["lang_mode"] == "en"
        assert b2["action"] == "ASK_CLARIFICATION"
        assert b2["ui_command"] == "none"
        assert "delivery checks and credit notes" in b2["reply_text"]
        assert "96" not in b2["reply_text"]
        assert "photo" not in b2["reply_text"].lower()

        # Turn 3: draft is still intact so mid-turn correction succeeds cleanly
        r3 = client.post(
            "/api/copilot/turn",
            json={"session_id": sid, "transcript": "wait no, make that 3 damaged"},
        )
        assert r3.status_code == 200
        c3 = r3.json()["card_data"]
        assert c3["supplier_name"] == sup_name
        assert c3["received_qty"] == 96.0
        assert c3["damaged_qty"] == 3.0


def test_price_edit_incomplete_draft_guard_and_invoice_clears_preview():
    from backend.voice_orchestrator import COPILOT_SESSIONS, inject_scanned_invoice_into_copilot

    sup_name = f"PriceEditSup {uuid.uuid4().hex[:5]}"
    with SessionLocal() as db:
        db.add(Supplier(id=str(uuid.uuid4()), name=sup_name))
        db.commit()

    client = TestClient(app)
    sid = f"cr3-{uuid.uuid4().hex[:6]}"

    with patch("backend.voice_orchestrator._call_groq_orchestrator", return_value=None):
        # 1. Incomplete draft (no reconciled_preview yet): "8 boxes arrived"
        r_inc = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "8 boxes arrived"})
        assert r_inc.status_code == 200
        assert COPILOT_SESSIONS[sid]["reconciled_preview"] is None

        # Out-of-scope or bare confirm on incomplete draft must NOT offer 'confirm'
        with patch("backend.voice_orchestrator.extract_voice_intent_with_llm", return_value={"intent": "OUT_OF_SCOPE", "needs_clarification": True}):
            r_oos = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "Tell me a joke"})
            assert r_oos.status_code == 200
            assert "'confirm'" not in r_oos.json()["reply_text"]
            assert "received quantity" in r_oos.json()["reply_text"].lower()

        r_bare_conf = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "confirm"})
        assert r_bare_conf.status_code == 200
        assert r_bare_conf.json()["action"] == "ASK_CLARIFICATION"

        # 2. Complete draft -> then price-only edit updates draft instead of out-of-scope
        r_full = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": f"{sup_name} 10 pieces each, 2 damaged"})
        assert r_full.status_code == 200
        assert COPILOT_SESSIONS[sid]["reconciled_preview"] is not None

        r_price = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "price 150"})
        assert r_price.status_code == 200
        assert r_price.json()["action"] == "COMPOUND_RECEIVE"
        assert r_price.json()["card_data"]["unit_price"] == 150.0
        assert r_price.json()["card_data"]["discrepancy_cost"] == 300.0

        # 3. Injecting a newly scanned invoice clears stale reconciled_preview and bumps draft_generation
        gen_before = COPILOT_SESSIONS[sid].get("draft_generation", 0)
        with SessionLocal() as db:
            inject_scanned_invoice_into_copilot(
                sid,
                db,
                {
                    "supplier_name": sup_name,
                    "invoice_number": "INV-NEW-99",
                    "items": [{"name": "New Bulb", "billed_qty": 20, "unit": "piece", "unit_price": 100}],
                },
            )
        assert COPILOT_SESSIONS[sid]["reconciled_preview"] is None
        assert COPILOT_SESSIONS[sid]["draft_generation"] == gen_before + 1
