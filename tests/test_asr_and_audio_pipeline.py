"""Integration tests for Sarvam Saaras v4 ASR service, audio upload pipeline,
request deduplication/retries, contextual corrections, and VoiceAuditLog persistence.
All external Sarvam HTTP calls are mocked cleanly in tests (zero API keys required).
"""
import json
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient

from backend.main import app, engine, SessionLocal, PROCESSED_SEQUENCES, ACTIVE_SESSIONS
from backend.database import Base, VoiceAuditLog
from backend.asr_service import ASRResult
from backend.voice_parser import extract_spoken_quantities


@pytest.fixture(autouse=True)
def clean_state():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    PROCESSED_SEQUENCES.clear()
    ACTIVE_SESSIONS.clear()
    yield
    Base.metadata.drop_all(bind=engine)
    PROCESSED_SEQUENCES.clear()
    ACTIVE_SESSIONS.clear()


def test_asr_status_without_api_key(monkeypatch):
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    client = TestClient(app)
    res = client.get("/api/asr/status")
    assert res.status_code == 200
    body = res.json()
    assert body["sarvam_configured"] is False
    assert body["primary_engine"] == "web_speech"
    assert body["fallback_engine"] == "web_speech"


def test_asr_status_with_api_key_never_leaks_secret(monkeypatch):
    monkeypatch.setenv("SARVAM_API_KEY", "sk_test_secret_12345")
    client = TestClient(app)
    res = client.get("/api/asr/status")
    assert res.status_code == 200
    body = res.json()
    assert body["sarvam_configured"] is True
    assert body["primary_engine"] == "sarvam"
    assert body["model"] == "saaras:v4"
    assert body["mode"] == "codemix"
    assert "sk_test_secret_12345" not in res.text


def test_contextual_correction_parser_cases():
    # "45 illa, 48" -> replace 45 with 48
    c1 = extract_spoken_quantities("45 illa, 48")
    assert c1["received_qty"] == 48.0
    assert c1["rejected_qty"] == 45.0
    assert c1["is_correction"] is True
    assert c1["intent"] == "CORRECTION"

    # "5 damage illa, 3 damage" -> replace damage 5 with 3
    c2 = extract_spoken_quantities("5 damage illa, 3 damage")
    assert c2["damaged_qty"] == 3.0
    assert c2["rejected_qty"] == 5.0
    assert c2["is_correction"] is True

    # "Invoice la 60, PO la 50" -> invoice overbilling = 10
    c3 = extract_spoken_quantities("Invoice la 60, PO la 50")
    assert c3["invoiced_qty"] == 60.0
    assert c3["po_qty"] == 50.0
    assert c3["invoice_overbilled_qty"] == 10.0

    # "Sari illa" -> never affirmative
    c4 = extract_spoken_quantities("Sari illa")
    assert c4["is_affirmative"] is False
    assert c4["is_negative"] is True


def test_audio_upload_sarvam_mock_dedup_and_audit_log():
    client = TestClient(app)

    # Create PO
    client.post("/api/purchase-orders", json={
        "po_number": "PO-701",
        "supplier_name": "Sri Murugan Traders",
        "items": [{"item_name": "Ponni Rice 25kg", "expected_qty": 50, "unit": "bag", "unit_price": 2000.0}],
    })

    sess_id = client.post("/api/receiving/start", json={"language": "en-IN"}).json()["session_id"]

    # Turn 1 via mocked Sarvam audio: "PO-701"
    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        mock_asr.return_value = ASRResult(
            transcript="PO-701",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            detected_language="en-IN",
            confidence=None,
            latency_ms=142.5,
        )
        r1 = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_1", "language": "unknown"},
            files={"audio": ("u1.webm", b"fake-audio-bytes-1234", "audio/webm")},
        )
        assert r1.status_code == 200
        assert r1.json()["state"] == "CONFIRM_ORDER"
        assert r1.json()["asr_engine"] == "sarvam"
        assert r1.json()["asr_model"] == "saaras:v4"

        # Duplicate retry with same sequence_id must return cached response without calling ASR again
        r1_dup = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_1", "language": "unknown"},
            files={"audio": ("u1.webm", b"fake-audio-bytes-1234", "audio/webm")},
        )
        assert r1_dup.status_code == 200
        assert mock_asr.call_count == 1

    # Confirm order, report 45 bag with 5 damage, then contextually correct "5 damage illa, 3 damage"
    client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "Yes", "language": "en-IN"})
    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        mock_asr.return_value = ASRResult(
            transcript="45 bag வந்திருக்கு, 5 damage",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            detected_language="ta-IN",
            confidence=0.91,
            latency_ms=188.0,
        )
        r_item = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_2", "language": "unknown"},
            files={"audio": ("u2.webm", b"fake-audio-bytes-5678", "audio/webm")},
        )
        assert r_item.status_code == 200
        assert r_item.json()["state"] == "CONFIRM_ITEM"
        assert r_item.json()["pending_item"]["received_qty"] == 45.0
        assert r_item.json()["pending_item"]["damaged_qty"] == 5.0

    # Contextual damage-only correction: "5 damage illa, 3 damage"
    r_corr = client.post("/api/receiving/utterance", json={
        "session_id": sess_id,
        "transcript": "5 damage illa, 3 damage",
        "language": "en-IN",
    })
    assert r_corr.status_code == 200
    assert r_corr.json()["state"] == "CONFIRM_ITEM"
    assert r_corr.json()["pending_item"]["received_qty"] == 45.0
    assert r_corr.json()["pending_item"]["damaged_qty"] == 3.0

    # Verify VoiceAuditLog contains raw transcript, normalized transcript, engine, model, confidence, and entities
    db = SessionLocal()
    try:
        logs = db.query(VoiceAuditLog).filter(
            VoiceAuditLog.session_id == sess_id,
            VoiceAuditLog.speaker == "USER",
        ).all()
        sarvam_logs = [l for l in logs if l.asr_engine == "sarvam"]
        assert len(sarvam_logs) == 2
        item_log = sarvam_logs[1]
        assert item_log.transcript == "45 bag வந்திருக்கு, 5 damage"
        assert item_log.normalized_transcript is not None
        assert item_log.asr_model == "saaras:v4"
        assert item_log.asr_confidence == 0.91
        assert item_log.latency_ms == 188.0
        entities = json.loads(item_log.raw_entities)
        assert entities["received_qty"] == 45.0
        assert entities["damaged_qty"] == 5.0
    finally:
        db.close()


def test_audio_upload_graceful_503_on_sarvam_error():
    client = TestClient(app)
    sess_id = client.post("/api/receiving/start", json={"language": "en-IN"}).json()["session_id"]

    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        mock_asr.return_value = ASRResult(
            transcript="",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            latency_ms=15000.0,
            error="Sarvam API request timed out after 15.0s",
        )
        res = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_err", "language": "unknown"},
            files={"audio": ("err.webm", b"fake-audio-bytes", "audio/webm")},
        )
        assert res.status_code == 503
        assert res.json()["detail"]["fallback"] == "web_speech"
