"""Tests for Wispr Flow Voice Interface API provider, fallback, and safety."""
import base64
import io
import wave
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from backend.asr_service import ASRResult, transcribe_audio_with_provider
from backend.main import app
from backend.receiving_state_machine import ReceivingSession, SessionState
from backend.wispr_asr_service import WISPR_REST_URL, transcribe_audio_wispr


def _make_wav_bytes(duration_ms: int = 300, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    n_frames = int(sample_rate * (duration_ms / 1000.0))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * n_frames)
    return buf.getvalue()


def test_asr_status_no_keys_starts_cleanly_and_never_leaks_secrets(monkeypatch):
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    monkeypatch.delenv("WISPR_API_KEY", raising=False)
    monkeypatch.setenv("ASR_PROVIDER", "wispr")

    client = TestClient(app)
    res = client.get("/api/asr/status")
    assert res.status_code == 200
    body = res.json()
    assert body["primary_engine"] == "web_speech"
    assert body["wispr_configured"] is False
    assert body["sarvam_configured"] is False
    assert body["fallback_engine"] == "web_speech"


def test_wispr_status_never_leaks_api_key(monkeypatch):
    secret = "wispr_super_secret_token_98765"
    monkeypatch.setenv("WISPR_API_KEY", secret)
    monkeypatch.setenv("ASR_PROVIDER", "wispr")

    client = TestClient(app)
    res = client.get("/api/asr/status")
    assert res.status_code == 200
    assert secret not in res.text
    assert res.json()["primary_engine"] == "wispr"
    assert res.json()["wispr_configured"] is True


def test_wispr_rest_request_format_and_success(monkeypatch):
    monkeypatch.setenv("WISPR_API_KEY", "test_wispr_key")
    wav_bytes = _make_wav_bytes()

    captured = {}
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "text": "45 bag vanthuchu, 5 damage",
        "detected_language": "ta",
        "request_id": "req_w1",
    }

    mock_client = MagicMock()
    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return mock_resp

    mock_client.post.side_effect = fake_post
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False

    with patch("backend.wispr_asr_service.httpx.Client", return_value=mock_client):
        res = transcribe_audio_wispr(
            audio_bytes=wav_bytes,
            keyterms="Sri Murugan Traders, PO-DEMO-1",
            language_code="unknown",
        )

    assert res.error is None
    assert res.engine == "wispr"
    assert res.transcript == "45 bag vanthuchu, 5 damage"
    assert res.detected_language == "ta"
    assert captured["url"] == WISPR_REST_URL
    assert captured["url"] == "https://platform-api.wisprflow.ai/api/v1/dash/api"
    assert captured["headers"] == {
        "Authorization": "Bearer test_wispr_key",
        "Content-Type": "application/json",
    }
    assert set(captured["json"].keys()) == {"audio", "language", "context"}
    assert "properties" not in captured["json"]
    assert captured["json"]["audio"] == base64.b64encode(wav_bytes).decode("ascii")
    assert captured["json"]["language"] == ["ta", "en"]
    assert captured["json"]["context"] == {
        "app": {
            "name": "Supplier Delivery Truth Checker",
            "type": "other",
        },
        "dictionary_context": ["Sri Murugan Traders", "PO-DEMO-1"],
    }


def test_wispr_invalid_key_and_timeout_handling(monkeypatch):
    secret = "invalid_wispr_secret_123"
    monkeypatch.setenv("WISPR_API_KEY", secret)
    wav_bytes = _make_wav_bytes()

    # 1. Invalid key (HTTP 401): fails immediately without leaking key
    mock_401 = MagicMock()
    mock_401.status_code = 401
    mock_client_401 = MagicMock()
    mock_client_401.post.return_value = mock_401
    mock_client_401.__enter__.return_value = mock_client_401
    mock_client_401.__exit__.return_value = False

    with patch("backend.wispr_asr_service.httpx.Client", return_value=mock_client_401):
        res_401 = transcribe_audio_wispr(wav_bytes, max_retries=2)
    assert res_401.error is not None
    assert "401" in res_401.error
    assert secret not in res_401.error
    assert mock_client_401.post.call_count == 1  # Never retries auth failure

    # 2. Timeout: retries and returns clean error
    mock_client_to = MagicMock()
    mock_client_to.post.side_effect = httpx.TimeoutException("timed out")
    mock_client_to.__enter__.return_value = mock_client_to
    mock_client_to.__exit__.return_value = False

    with patch("backend.wispr_asr_service.httpx.Client", return_value=mock_client_to), \
         patch("backend.wispr_asr_service.time.sleep"):
        res_to = transcribe_audio_wispr(wav_bytes, timeout_seconds=1.0, max_retries=1)
    assert res_to.error is not None
    assert "timed out" in res_to.error
    assert mock_client_to.post.call_count == 2


def test_wispr_falls_back_to_sarvam_and_web_speech(monkeypatch):
    monkeypatch.setenv("ASR_PROVIDER", "wispr")
    monkeypatch.setenv("WISPR_API_KEY", "w_key")
    monkeypatch.setenv("SARVAM_API_KEY", "s_key")
    wav_bytes = _make_wav_bytes()

    # 1. Wispr fails -> automatically falls back to Sarvam
    with patch("backend.wispr_asr_service.transcribe_audio_wispr") as mock_w, \
         patch("backend.asr_service.transcribe_audio_sarvam") as mock_s:
        mock_w.return_value = ASRResult(transcript="", engine="wispr", model="flow-v1", mode="codemix", error="Wispr API HTTP 503")
        mock_s.return_value = ASRResult(transcript="50 bag vanthuchu", engine="sarvam", model="saaras:v4", mode="codemix")

        res = transcribe_audio_with_provider(wav_bytes)
        assert res.engine == "sarvam"
        assert res.transcript == "50 bag vanthuchu"

    # 2. Both unavailable -> /api/voice/command-audio returns 503 web_speech fallback
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    client = TestClient(app)
    with patch("backend.wispr_asr_service.transcribe_audio_wispr") as mock_w:
        mock_w.return_value = ASRResult(transcript="", engine="wispr", model="flow-v1", mode="codemix", error="Wispr API HTTP 429")
        r = client.post(
            "/api/voice/command-audio",
            data={"current_page": "home", "language": "unknown"},
            files={"audio": ("utterance.wav", wav_bytes, "audio/wav")},
        )
    assert r.status_code == 503
    assert r.json()["detail"]["fallback"] == "web_speech"


def test_wispr_transcript_requires_clarification_and_human_confirmation():
    # Uncertain transcript from any ASR never auto-completes or approves a GRN
    session = ReceivingSession(session_id="wispr_safety", language="en-IN")
    session.start_receiving()
    session.selected_po_id = "po_1"
    session.selected_po_number = "PO-101"
    session.selected_supplier_id = "sup_1"
    session.selected_supplier_name = "Sri Murugan Traders"
    session.order_items = [{"item_name": "Ponni Rice", "expected_qty": 50.0, "unit": "bag", "unit_price": 2000.0}]
    session.invoice_items = [{"item_name": "Ponni Rice", "invoiced_qty": 50.0, "unit": "bag", "unit_price": 2000.0}]
    session.state = SessionState.RECEIVING_ITEM

    out = session.process_utterance("konjam bags vanthuchu maybe damaged", [], [])
    assert out["state"] == SessionState.RECEIVING_ITEM.value
    assert out["action"] == "LISTEN"
    assert out.get("needs_clarification") is True
    assert out["action"] != "COMPLETED"
