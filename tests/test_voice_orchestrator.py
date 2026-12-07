"""Tests for the Stateful Voice Orchestrator (Copilot) and strict AI-vs-Math boundary."""
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from backend.main import app
from backend.voice_orchestrator import COPILOT_SESSIONS


def test_single_shot_compound_tanglish_delivery(monkeypatch):
    COPILOT_SESSIONS.clear()
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    client = TestClient(app)
    client.post("/api/admin/reset-demo", headers={"X-Demo-Reset": "confirm"})

    mock_plan = {
        "action": "COMPOUND_RECEIVE",
        "user_language": "ta_en",
        "supplier_name": "Kumar Electricals",
        "supplier_phone": None,
        "supplier_city": None,
        "invoice_number": None,
        "item": {
            "name": "Copper Wire",
            "billed_qty": 100,
            "unit_price": 120,
            "container_count": 8,
            "units_per_container": 12,
            "loose_units": 0,
            "direct_received_qty": None,
            "damaged_units": 2,
            "unit_label": "piece",
        },
        "missing_fields": [],
        "reply_text": "Checking delivery.",
    }
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"choices": [{"message": {"content": json.dumps(mock_plan)}}]}

    with patch("backend.voice_orchestrator._post_groq_chat", new=AsyncMock(return_value=mock_resp)):
        r = client.post(
            "/api/copilot/turn",
            json={
                "session_id": "test-compound-1",
                "transcript": "Kumar Electricals 100 copper wire bill, 8 petti 12 piece each, 2 damaged",
            },
        )
    assert r.status_code == 200
    data = r.json()
    assert data["action"] == "COMPOUND_RECEIVE"
    assert data["ui_command"] == "show_reconciliation_card"
    assert data["card_data"]["received_qty"] == 96.0
    assert data["card_data"]["missing_qty"] == 4.0
    assert data["card_data"]["damaged_qty"] == 2.0
    assert data["card_data"]["discrepancy_cost"] == 720.0
    assert "96" in data["reply_text"]
    assert "720" in data["reply_text"]


def test_multi_turn_clarification_merges_draft_and_reconciles(monkeypatch):
    COPILOT_SESSIONS.clear()
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    client = TestClient(app)
    client.post("/api/admin/reset-demo", headers={"X-Demo-Reset": "confirm"})

    turn1_plan = {
        "action": "COMPOUND_RECEIVE",
        "user_language": "ta_en",
        "supplier_name": "Kumar Electricals",
        "item": {
            "name": "Copper Wire",
            "billed_qty": 100,
            "unit_price": 120,
            "container_count": 8,
            "units_per_container": None,
            "loose_units": 0,
            "direct_received_qty": None,
            "damaged_units": 0,
            "unit_label": "piece",
        },
        "missing_fields": ["units_per_container"],
        "reply_text": "Oru petti-la ethana piece?",
    }
    turn2_plan = {
        "action": "COMPOUND_RECEIVE",
        "user_language": "ta_en",
        "supplier_name": None,
        "item": {
            "name": None,
            "billed_qty": None,
            "unit_price": None,
            "container_count": None,
            "units_per_container": 12,
            "loose_units": 0,
            "direct_received_qty": None,
            "damaged_units": 2,
            "unit_label": "piece",
        },
        "missing_fields": [],
        "reply_text": "Got it.",
    }

    r1_mock = MagicMock(status_code=200)
    r1_mock.json.return_value = {"choices": [{"message": {"content": json.dumps(turn1_plan)}}]}
    r2_mock = MagicMock(status_code=200)
    r2_mock.json.return_value = {"choices": [{"message": {"content": json.dumps(turn2_plan)}}]}

    with patch("backend.voice_orchestrator._post_groq_chat", new=AsyncMock(side_effect=[r1_mock, r2_mock])):
        res1 = client.post("/api/copilot/turn", json={"session_id": "test-multi-1", "transcript": "8 petti vandhirukku"})
        assert res1.status_code == 200
        d1 = res1.json()
        assert d1["action"] == "ASK_CLARIFICATION"
        assert "petti" in d1["reply_text"].lower()

        res2 = client.post("/api/copilot/turn", json={"session_id": "test-multi-1", "transcript": "12 piece, 2 damaged"})
        assert res2.status_code == 200
        d2 = res2.json()
        assert d2["action"] == "COMPOUND_RECEIVE"
        assert d2["card_data"]["received_qty"] == 96.0
        assert d2["card_data"]["damaged_qty"] == 2.0
        assert d2["card_data"]["missing_qty"] == 4.0


def test_live_db_risk_query_returns_real_sqlite_numbers(monkeypatch):
    COPILOT_SESSIONS.clear()
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    client = TestClient(app)
    client.post("/api/admin/reset-demo", headers={"X-Demo-Reset": "confirm"})

    risk_plan = {
        "action": "QUERY_SUPPLIER_RISK",
        "user_language": "ta_en",
        "supplier_name": "Kumar Electricals",
        "item": {},
        "missing_fields": [],
        "reply_text": "",
    }
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"choices": [{"message": {"content": json.dumps(risk_plan)}}]}

    with patch("backend.voice_orchestrator._post_groq_chat", new=AsyncMock(return_value=mock_resp)):
        r = client.post(
            "/api/copilot/turn",
            json={"session_id": "test-risk-1", "transcript": "Kumar Electricals evlo pending loss?"},
        )
    assert r.status_code == 200
    data = r.json()
    assert data["action"] == "QUERY_SUPPLIER_RISK"
    assert data["ui_command"] == "show_supplier_card"
    assert data["card_data"]["supplier_name"] == "Kumar Electricals"
    assert data["card_data"]["total_disputed_value"] > 0
    assert data["card_data"]["open_claims_count"] >= 1


def test_fast_path_confirmation_persists_grn_under_5ms_without_llm(monkeypatch):
    COPILOT_SESSIONS.clear()
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    client = TestClient(app)
    client.post("/api/admin/reset-demo", headers={"X-Demo-Reset": "confirm"})

    mock_plan = {
        "action": "COMPOUND_RECEIVE",
        "user_language": "ta_en",
        "supplier_name": "Kumar Electricals",
        "item": {
            "name": "Copper Wire",
            "billed_qty": 100,
            "unit_price": 120,
            "container_count": 8,
            "units_per_container": 12,
            "loose_units": 0,
            "direct_received_qty": None,
            "damaged_units": 2,
            "unit_label": "piece",
        },
        "missing_fields": [],
        "reply_text": "",
    }
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"choices": [{"message": {"content": json.dumps(mock_plan)}}]}
    with patch("backend.voice_orchestrator._post_groq_chat", new=AsyncMock(return_value=mock_resp)):
        client.post("/api/copilot/turn", json={"session_id": "test-fp-1", "transcript": "Kumar 8 petti 12 piece 2 damaged"})

    with patch("backend.voice_orchestrator._post_groq_chat", side_effect=AssertionError("LLM must not run on fast-path confirm")):
        t0 = time.perf_counter()
        res = client.post("/api/copilot/turn", json={"session_id": "test-fp-1", "transcript": "Sari confirm"})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res.status_code == 200
    body = res.json()
    assert body["action"] == "CONFIRM_ACTIVE"
    assert body["ui_command"] == "show_evidence_share_card"
    assert body["timing_ms"]["path"] == "fast_deterministic"
    assert body["timing_ms"]["nlu_ms"] < 5.0
    assert body["card_data"]["saved"] is True
    assert body["card_data"]["dispute_status"] == "OPEN"
    assert elapsed_ms < 500.0


def test_dry_run_calibration_returns_deterministic_math_with_zero_db_writes(monkeypatch):
    COPILOT_SESSIONS.clear()
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    client = TestClient(app)
    client.post("/api/admin/reset-demo", headers={"X-Demo-Reset": "confirm"})
    grns_before = len(client.get("/api/grns").json())
    sups_before = len(client.get("/api/suppliers").json())

    mock_plan = {
        "action": "COMPOUND_RECEIVE",
        "user_language": "ta_en",
        "supplier_name": "Should Not Be Created",
        "item": {
            "name": "Copper Wire",
            "billed_qty": 100,
            "unit_price": 120,
            "container_count": 8,
            "units_per_container": 12,
            "loose_units": 0,
            "direct_received_qty": None,
            "damaged_units": 2,
            "unit_label": "piece",
        },
        "missing_fields": [],
        "reply_text": "",
    }
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"choices": [{"message": {"content": json.dumps(mock_plan)}}]}

    with patch("backend.voice_orchestrator._post_groq_chat", new=AsyncMock(return_value=mock_resp)):
        res = client.post(
            "/api/copilot/turn",
            json={
                "session_id": "onb-dry-run-test",
                "transcript": "8 petti vandhirukku, 12 piece each, 2 damaged",
                "dry_run": True,
            },
        )
    assert res.status_code == 200
    body = res.json()
    assert body["dry_run"] is True
    assert body["action"] == "DRY_RUN_CALIBRATION"
    assert body["card_data"]["received_qty"] == 96.0
    assert body["card_data"]["missing_qty"] == 4.0
    assert body["card_data"]["damaged_qty"] == 2.0
    assert body["card_data"]["disputed_value"] == 720.0
    # Zero DB pollution and zero COPILOT_SESSIONS pollution
    assert "onb-dry-run-test" not in COPILOT_SESSIONS
    assert len(client.get("/api/grns").json()) == grns_before
    assert len(client.get("/api/suppliers").json()) == sups_before


def test_dry_run_deterministic_fast_path_bypasses_groq(monkeypatch):
    COPILOT_SESSIONS.clear()
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    client = TestClient(app)

    with patch("backend.voice_orchestrator._post_groq_chat", side_effect=AssertionError("Groq must be bypassed on deterministic dry_run")):
        res = client.post(
            "/api/copilot/turn",
            json={
                "session_id": "onb-fast-dry-run",
                "transcript": "8 petti vandhirukku, 12 piece each, 2 damaged",
                "dry_run": True,
            },
        )
    assert res.status_code == 200
    body = res.json()
    assert body["dry_run"] is True
    assert body["timing_ms"]["path"] == "fast_deterministic"
    assert body["card_data"]["received_qty"] == 96.0
    assert body["card_data"]["missing_qty"] == 4.0
    assert body["card_data"]["damaged_qty"] == 2.0
    assert body["card_data"]["disputed_value"] == 720.0


def test_neural_tts_endpoint_mocked_and_cached():
    from backend.tts_service import _TTS_CACHE
    _TTS_CACHE.clear()
    client = TestClient(app)

    class _MockCommunicate:
        calls = 0

        def __init__(self, text, voice, rate="+6%"):
            _MockCommunicate.calls += 1
            self.text = text
            self.voice = voice

        async def stream(self):
            yield {"type": "audio", "data": b"ID3MOCKMP3DATA"}

    with patch("backend.tts_service.edge_tts.Communicate", _MockCommunicate):
        r1 = client.post("/api/tts", json={"text": "8 × 12 = 96 received, ₹720 loss.", "lang": "ta_en"})
        assert r1.status_code == 200
        assert r1.headers["content-type"].startswith("audio/mpeg")
        assert r1.content == b"ID3MOCKMP3DATA"
        assert _MockCommunicate.calls == 1

        # Second identical call must hit LRU cache without calling edge_tts.Communicate
        r2 = client.post("/api/tts", json={"text": "8 × 12 = 96 received, ₹720 loss.", "lang": "ta_en"})
        assert r2.status_code == 200
        assert r2.content == b"ID3MOCKMP3DATA"
        assert _MockCommunicate.calls == 1


def test_dry_run_all_tanglish_tamil_script_and_audio_multipart(monkeypatch):
    import io, struct, wave
    from backend.asr_service import ASRResult

    COPILOT_SESSIONS.clear()
    client = TestClient(app)

    variants = [
        "8 petti vandhirukku, 12 piece each, 2 damaged",
        "8 பெட்டி வந்திருக்கு, 12 பீஸ், 2 டேமேஜ்",
        "8 petty vanthirukku oru petty 12 pieces 2 damage",
    ]
    for phrase in variants:
        r = client.post(
            "/api/copilot/turn",
            json={"session_id": "dry-var", "transcript": phrase, "dry_run": True},
        )
        assert r.status_code == 200
        d = r.json()["card_data"]
        assert d["received_qty"] == 96.0, f"Failed for {phrase}: {d}"
        assert d["missing_qty"] == 4.0
        assert d["damaged_qty"] == 2.0

    # Multipart /api/copilot/audio with dry_run="true"
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<" + "h" * 1600, *([100] * 1600)))
    buf.seek(0)

    mock_asr = ASRResult(
        transcript="8 பெட்டி வந்திருக்கு, 12 பீஸ், 2 டேமேஜ்",
        detected_language="ta-IN",
        engine="sarvam",
        model="saaras:v4",
        mode="codemix",
        latency_ms=120.0,
    )
    with patch("backend.main._transcribe_audio", return_value=mock_asr):
        ra = client.post(
            "/api/copilot/audio",
            files={"audio": ("soundcheck.wav", buf.read(), "audio/wav")},
            data={"session_id": "onb-audio-dry", "dry_run": "true"},
        )
    assert ra.status_code == 200
    ba = ra.json()
    assert ba["dry_run"] is True
    assert ba["card_data"]["received_qty"] == 96.0
    assert ba["card_data"]["missing_qty"] == 4.0
    assert ba["card_data"]["damaged_qty"] == 2.0
