"""Integration tests for Sarvam Saaras v4 ASR service, audio upload pipeline,
request deduplication/retries, contextual corrections, and VoiceAuditLog persistence.
All external Sarvam HTTP calls are mocked cleanly in tests (zero API keys required).
"""
import asyncio
import json
from pathlib import Path
from unittest.mock import patch
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.main import app, engine, SessionLocal, PROCESSED_SEQUENCES, ACTIVE_SESSIONS, COMPLETED_SESSION_RESPONSES, _read_audio_with_limit
from backend.database import Base, VoiceAuditLog
from backend.asr_service import ASRResult, MAX_AUDIO_BYTES
from backend.voice_parser import extract_spoken_quantities


@pytest.fixture(autouse=True)
def clean_state():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    PROCESSED_SEQUENCES.clear()
    ACTIVE_SESSIONS.clear()
    COMPLETED_SESSION_RESPONSES.clear()
    yield
    Base.metadata.drop_all(bind=engine)
    PROCESSED_SEQUENCES.clear()
    ACTIVE_SESSIONS.clear()
    COMPLETED_SESSION_RESPONSES.clear()


def test_asr_status_without_api_key(monkeypatch):
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    monkeypatch.delenv("WISPR_API_KEY", raising=False)
    client = TestClient(app)
    res = client.get("/api/asr/status")
    assert res.status_code == 200
    body = res.json()
    assert body["sarvam_configured"] is False
    assert body["primary_engine"] == "web_speech"
    assert body["fallback_engine"] == "web_speech"


def test_asr_status_with_api_key_never_leaks_secret(monkeypatch):
    monkeypatch.delenv("WISPR_API_KEY", raising=False)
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


def test_sarvam_uses_unknown_while_webspeech_retains_language():
    app_js = Path(__file__).resolve().parents[1] / "frontend" / "app.js"
    js_text = app_js.read_text(encoding="utf-8")
    assert 'formData.append("language", "unknown");' in js_text
    assert "speechRecognition.lang = currentLanguage;" in js_text

    client = TestClient(app)
    sess_id = client.post("/api/receiving/start", json={"language": "ta-IN"}).json()["session_id"]

    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        mock_asr.return_value = ASRResult(
            transcript="PO-101",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            detected_language="ta-IN",
            latency_ms=80.0,
        )
        res = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_lang", "language": "unknown"},
            files={"audio": ("u.webm", b"abc", "audio/webm")},
        )
        assert res.status_code == 200
        # language="unknown" maps to language_code=None so asr_service uses SARVAM_LANGUAGE_CODE ("unknown")
        assert mock_asr.call_args.kwargs["language_code"] is None

    # Web Speech fallback utterance retains user-selected language
    r_ws = client.post("/api/receiving/utterance", json={
        "session_id": sess_id,
        "transcript": "சரி",
        "language": "ta-IN",
        "asr_engine": "web_speech",
    })
    assert r_ws.status_code == 200
    assert r_ws.json()["detected_language"] == "ta-IN"


def test_audio_upload_size_boundaries():
    client = TestClient(app)
    sess_id = client.post("/api/receiving/start", json={"language": "en-IN"}).json()["session_id"]

    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        mock_asr.return_value = ASRResult(
            transcript="ok",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            latency_ms=50.0,
        )

        # 1. Below limit
        r_ok = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_small", "language": "unknown"},
            files={"audio": ("small.webm", b"x" * 1024, "audio/webm")},
        )
        assert r_ok.status_code == 200

        # 2. Exactly at 15 MB limit
        r_exact = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_exact", "language": "unknown"},
            files={"audio": ("exact.webm", b"x" * MAX_AUDIO_BYTES, "audio/webm")},
        )
        assert r_exact.status_code == 200

        # 3. Above 15 MB limit (15 MB + 1 byte)
        r_over = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_over", "language": "unknown"},
            files={"audio": ("over.webm", b"x" * (MAX_AUDIO_BYTES + 1), "audio/webm")},
        )
        assert r_over.status_code == 413
        assert "15 MB" in r_over.json()["detail"]


def test_oversized_upload_rejected_without_loading_all_chunks():
    class FakeRequest:
        def __init__(self, headers):
            self.headers = headers

    class CountingUploadFile:
        def __init__(self, total_chunks, chunk_size):
            self.total_chunks = total_chunks
            self.chunk_size = chunk_size
            self.reads = 0

        async def read(self, size=-1):
            if self.reads >= self.total_chunks:
                return b""
            self.reads += 1
            return b"a" * self.chunk_size

    # Case A: Oversized Content-Length header -> 0 reads
    f_header = CountingUploadFile(total_chunks=100, chunk_size=256 * 1024)
    with pytest.raises(HTTPException) as exc_a:
        asyncio.run(_read_audio_with_limit(
            FakeRequest({"content-length": str(MAX_AUDIO_BYTES + 100000)}),
            f_header,
            MAX_AUDIO_BYTES,
        ))
    assert exc_a.value.status_code == 413
    assert f_header.reads == 0

    # Case B: Missing Content-Length, streaming 256 KB chunks -> stops immediately at chunk 61 (> 15 MB)
    f_stream = CountingUploadFile(total_chunks=100, chunk_size=256 * 1024)
    with pytest.raises(HTTPException) as exc_b:
        asyncio.run(_read_audio_with_limit(FakeRequest({}), f_stream, MAX_AUDIO_BYTES))
    assert exc_b.value.status_code == 413
    assert f_stream.reads == 61  # Stopped at 61 * 256KB instead of reading all 100 chunks


def test_asgi_middleware_rejects_chunked_oversized_request_before_multipart_parsing():
    """Proves RequestBodyLimitMiddleware rejects requests without Content-Length (or misleading
    Content-Length) at the ASGI receive layer before Starlette's MultiPartParser spools them.
    """
    from backend.main import MAX_REQUEST_BODY_BYTES

    chunk_size = 512 * 1024  # 512 KB chunks
    total_chunks = 40  # 20 MB total (> 15 MB + 64 KB limit)
    chunks_sent = 0
    responses = []

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/receiving/audio",
        "raw_path": b"/api/receiving/audio",
        "query_string": b"",
        # Omit Content-Length (simulating Transfer-Encoding: chunked)
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"multipart/form-data; boundary=----testboundary"),
        ],
    }

    multipart_prefix = (
        b"------testboundary\r\n"
        b'Content-Disposition: form-data; name="audio"; filename="u.webm"\r\n'
        b"Content-Type: audio/webm\r\n\r\n"
    )

    async def receive():
        nonlocal chunks_sent
        if chunks_sent < total_chunks:
            chunks_sent += 1
            body_chunk = (multipart_prefix + b"x" * chunk_size) if chunks_sent == 1 else (b"x" * chunk_size)
            return {
                "type": "http.request",
                "body": body_chunk,
                "more_body": chunks_sent < total_chunks,
            }
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        responses.append(message)

    asyncio.run(app(scope, receive, send))

    start_msg = next(m for m in responses if m["type"] == "http.response.start")
    assert start_msg["status"] == 413
    # Stopped as soon as chunks_sent * 512KB exceeded MAX_REQUEST_BODY_BYTES (~31 chunks), not all 40
    assert chunks_sent * chunk_size <= MAX_REQUEST_BODY_BYTES + chunk_size
    assert chunks_sent < total_chunks


def test_multipart_rejects_excess_files():
    client = TestClient(app)
    sess_id = client.post("/api/receiving/start", json={"language": "en-IN"}).json()["session_id"]
    res = client.post(
        "/api/receiving/audio",
        data={"session_id": sess_id, "sequence_id": "seq_multi", "language": "unknown"},
        files=[
            ("audio", ("a1.webm", b"abc", "audio/webm")),
            ("extra", ("a2.webm", b"def", "audio/webm")),
        ],
    )
    assert res.status_code == 400


def test_wav_conversion_and_fallback_visibility_in_frontend():
    app_js = (Path(__file__).resolve().parents[1] / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "function _encodeMonoWav16k(" in app_js
    assert "function _convertBlobToWav16k(" in app_js
    assert 'type: "audio/wav"' in app_js
    assert 'formData.append("audio", blob, "utterance.wav");' in app_js
    assert "Audio conversion failed. Please speak again or use text fallback." in app_js
    # Never silently switch to English-only Web Speech: must show language + visible fallback notice
    assert "Fallback: Web Speech (${fallbackLang})" in app_js
    assert "Switched visibly to Web Speech (${fallbackLang})" in app_js


def test_sarvam_http_400_logged_safely_and_returns_503(monkeypatch):
    monkeypatch.setenv("SARVAM_API_KEY", "sk_secret_do_not_log_999")
    client = TestClient(app)
    sess_id = client.post("/api/receiving/start", json={"language": "ta-IN"}).json()["session_id"]

    class FakeResp:
        status_code = 400
        text = '{"error":{"message":"Invalid file type"}}'

    with patch("backend.asr_service.httpx.Client") as mock_client:
        mock_client.return_value.__enter__.return_value.post.return_value = FakeResp()
        res = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_400", "language": "unknown"},
            files={"audio": ("utterance.wav", b"RIFFfakewavdata", "audio/wav")},
        )

    assert res.status_code == 503
    assert res.json()["detail"]["fallback"] == "web_speech"
    assert "sk_secret_do_not_log_999" not in res.text

    db = SessionLocal()
    try:
        err_row = db.query(VoiceAuditLog).filter(
            VoiceAuditLog.session_id == sess_id,
            VoiceAuditLog.error_message.isnot(None),
        ).first()
        assert err_row is not None
        assert "Sarvam API HTTP 400" in err_row.error_message
        assert "sk_secret_do_not_log_999" not in err_row.error_message
    finally:
        db.close()


def test_confirmation_phrases_tamil_tanglish_english():
    for phrase in ["Confirm", "Confirm பண்றேன்", "சரி", "ஆமாம்", "உறுதி செய்கிறேன்", "ஆம், confirm"]:
        parsed = extract_spoken_quantities(phrase)
        assert parsed["intent"] == "CONFIRM"
        assert parsed["is_affirmative"] is True
        assert parsed["is_negative"] is False


def test_post_completed_empty_and_trailing_audio_preserves_grn_and_state():
    client = TestClient(app)
    client.post("/api/purchase-orders", json={
        "po_number": "PO-DONE-1",
        "supplier_name": "Sri Murugan Traders",
        "items": [{"item_name": "Ponni Rice 25kg", "expected_qty": 50, "unit": "bag", "unit_price": 2000.0}],
    })
    sess_id = client.post("/api/receiving/start", json={"language": "en-IN"}).json()["session_id"]

    client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "PO-DONE-1", "language": "en-IN"})
    client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "Yes", "language": "en-IN"})
    client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "50", "language": "en-IN"})
    client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "Yes", "language": "en-IN"})

    # Final confirmation via Sarvam audio: "Confirm பண்றேன்."
    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        mock_asr.return_value = ASRResult(
            transcript="Confirm பண்றேன்.",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            detected_language="ta-IN",
            latency_ms=300.0,
        )
        r_done = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_confirm", "language": "unknown"},
            files={"audio": ("utterance.wav", b"RIFFwav", "audio/wav")},
        )
        assert r_done.status_code == 200
        assert r_done.json()["state"] == "COMPLETED"
        grn_id = r_done.json()["grn_id"]

        # Trailing empty/ambient audio after COMPLETED must NOT return "No speech detected" or call Sarvam
        r_trail = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_trail_1", "language": "unknown"},
            files={"audio": ("utterance.wav", b"RIFFempty", "audio/wav")},
        )
        assert r_trail.status_code == 200
        assert r_trail.json()["state"] == "COMPLETED"
        assert "No speech detected" not in r_trail.json()["prompt"]
        assert r_trail.json()["grn_id"] == grn_id
        assert mock_asr.call_count == 1  # Not called again after COMPLETED

    # Trailing text utterance also preserves COMPLETED and does not create a second GRN
    r_ut_trail = client.post("/api/receiving/utterance", json={
        "session_id": sess_id,
        "transcript": "Yes",
        "language": "en-IN",
    })
    assert r_ut_trail.status_code == 200
    assert r_ut_trail.json()["state"] == "COMPLETED"
    assert len(client.get("/api/grns").json()) == 1


def test_frontend_stops_capture_and_ignores_late_responses_after_completed():
    app_js = (Path(__file__).resolve().parents[1] / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "function stopAllVoiceCaptureOnComplete()" in app_js
    assert "isSessionCompleted = true;" in app_js
    assert "audioUploadQueue.length = 0;" in app_js
    assert "activeUploadController.abort()" in app_js
    assert 'if (data.state === "COMPLETED") {\n    stopAllVoiceCaptureOnComplete();' in app_js
    assert "if (isSessionCompleted) return;" in app_js
    assert "if (isSystemSpeaking || isSessionCompleted) return;" in app_js


def test_vad_parameters_and_quiet_empty_asr_handling():
    app_js = (Path(__file__).resolve().parents[1] / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "const VAD_SPEECH_THRESHOLD = 0.018;" in app_js
    assert "const VAD_SILENCE_THRESHOLD = 0.012;" in app_js
    assert "const VAD_ONSET_FRAMES = 2;" in app_js
    assert "const VAD_SILENCE_MS = 2000;" in app_js
    assert "const MIN_ACTIVE_SPEECH_MS = 350;" in app_js
    assert "const MAX_UTTERANCE_MS = 25000;" in app_js
    assert "if (!mediaStream || isSessionCompleted || isRecordingUtterance) return;" in app_js
    assert "if (rawBlob.size < 1500 || segmentSpeechMs < MIN_ACTIVE_SPEECH_MS || isSessionCompleted)" in app_js
    assert 'if ((data.empty_asr || data.transcript === "") && data.state !== "COMPLETED")' in app_js


def test_vad_pause_duration_and_noise_simulation():
    """Simulates the exact 80ms-tick VAD rules from frontend/app.js across pauses,
    short Tamil/English commands, mic bumps, and 25s max duration.
    """
    VAD_SPEECH = 0.018
    VAD_SILENCE = 0.012
    ONSET_FRAMES = 2
    SILENCE_MS = 2000
    MIN_SPEECH_MS = 350
    MAX_MS = 25000

    def simulate_rms_stream(rms_frames):
        consecutive = 0
        recording = False
        started_at = 0
        last_speech = 0
        active_ms = 0
        emitted_segments = []

        for idx, rms in enumerate(rms_frames):
            now = idx * 80
            if not recording:
                if rms >= VAD_SPEECH:
                    consecutive += 1
                    if consecutive >= ONSET_FRAMES:
                        consecutive = 0
                        recording = True
                        started_at = now
                        last_speech = now
                        active_ms = ONSET_FRAMES * 80
                else:
                    consecutive = 0
            else:
                if rms >= VAD_SILENCE:
                    last_speech = now
                    active_ms += 80
                if (now - last_speech) >= SILENCE_MS or (now - started_at) >= MAX_MS:
                    recording = False
                    if active_ms >= MIN_SPEECH_MS:
                        emitted_segments.append((started_at, now, active_ms))
        return emitted_segments

    # 1. Natural pauses of 0.5s (6 frames), 1.0s (12 frames), 1.5s (18 frames) stay 1 segment
    for pause_frames in (6, 12, 18):
        stream = [0.03] * 8 + [0.004] * pause_frames + [0.03] * 8 + [0.004] * 30
        segs = simulate_rms_stream(stream)
        assert len(segs) == 1, f"Pause of {pause_frames * 80}ms split utterance unexpectedly: {segs}"

    # 2. Pause of 2.0s (25 frames) cleanly segments 2 utterances
    stream_2s = [0.03] * 8 + [0.004] * 26 + [0.03] * 8 + [0.004] * 26
    assert len(simulate_rms_stream(stream_2s)) == 2

    # 3. Single 80ms mic bump -> 0 segments emitted
    bump_stream = [0.002] * 5 + [0.09] * 1 + [0.002] * 30
    assert len(simulate_rms_stream(bump_stream)) == 0

    # 4. Short 400ms command ("Yes", "No", "சரி", "ஆமாம்") -> 5 frames (400ms) -> 1 segment emitted
    short_cmd = [0.022] * 5 + [0.003] * 26
    assert len(simulate_rms_stream(short_cmd)) == 1

    # 5. Continuous 25s+ speech -> capped at MAX_MS within one 80ms VAD tick (<= 25080ms, well below 30s REST limit)
    long_stream = [0.03] * 400  # 32s
    segs_long = simulate_rms_stream(long_stream)
    assert len(segs_long) >= 1
    assert (segs_long[0][1] - segs_long[0][0]) <= MAX_MS + 80


def test_empty_sarvam_transcript_returns_empty_asr_flag_and_preserves_state():
    client = TestClient(app)
    client.post("/api/purchase-orders", json={
        "po_number": "PO-VAD-1",
        "supplier_name": "Sri Murugan Traders",
        "items": [{"item_name": "Palm Oil", "expected_qty": 100, "unit": "packet", "unit_price": 120.0}],
    })
    sess_id = client.post("/api/receiving/start", json={"language": "ta-IN"}).json()["session_id"]
    client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "PO-VAD-1", "language": "ta-IN"})
    client.post("/api/receiving/utterance", json={"session_id": sess_id, "transcript": "சரி", "language": "ta-IN"})

    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        # Empty transcript -> empty_asr=True, preserves RECEIVING_ITEM
        mock_asr.return_value = ASRResult(
            transcript="",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            latency_ms=120.0,
        )
        r_empty = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_empty", "language": "unknown"},
            files={"audio": ("utterance.wav", b"RIFFempty", "audio/wav")},
        )
        assert r_empty.status_code == 200
        assert r_empty.json()["empty_asr"] is True
        assert r_empty.json()["transcript"] == ""
        assert r_empty.json()["state"] == "RECEIVING_ITEM"

        # Non-empty ambiguous transcript ("5 damaged") -> NOT empty_asr, triggers clarification
        mock_asr.return_value = ASRResult(
            transcript="5 damaged",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            latency_ms=140.0,
        )
        r_clarify = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_clarify", "language": "unknown"},
            files={"audio": ("utterance.wav", b"RIFFclarify", "audio/wav")},
        )
        assert r_clarify.status_code == 200
        assert r_clarify.json().get("empty_asr") is not True
        assert r_clarify.json()["needs_clarification"] is True
        assert r_clarify.json()["state"] == "RECEIVING_ITEM"


def test_voice_diag_telemetry_preserves_pipeline():
    """Read-only __voiceDiag logging must expose bounded exportable telemetry without altering VAD constants."""
    app_js = (
        Path(__file__).resolve().parent.parent / "frontend" / "app.js"
    ).read_text(encoding="utf-8")

    # Existing VAD thresholds/timers must remain unchanged
    assert "const VAD_SPEECH_THRESHOLD = 0.018;" in app_js
    assert "const VAD_SILENCE_THRESHOLD = 0.012;" in app_js
    assert "const VAD_ONSET_FRAMES = 2;" in app_js
    assert "const VAD_SILENCE_MS = 2000;" in app_js
    assert "const MIN_ACTIVE_SPEECH_MS = 350;" in app_js
    assert "const MAX_UTTERANCE_MS = 25000;" in app_js

    # Bounded diagnostic buffer & export/clear API on window.__voiceDiag
    assert "const VOICE_DIAG_MAX_ENTRIES = 400;" in app_js
    assert "window.__voiceDiag = {" in app_js
    assert "clear()" in app_js
    assert "exportJSON()" in app_js
    assert "exportText()" in app_js
    assert 'download(format = "json")' in app_js

    # Required diagnostic events
    for event_name in [
        "mic_permission_granted",
        "mic_permission_error",
        "vad_rms",
        "vad_paused_tick",
        "tts_start",
        "tts_end",
        "mic_resume",
        "mic_resume_blocked_completed",
        "recorder_start",
        "recorder_stop",
        "segment_discarded",
        "wav_converted",
        "wav_conversion_failed",
        "upload_start",
        "upload_complete",
        "upload_http_error",
        "session_completed",
    ]:
        assert f'_diagLog("{event_name}"' in app_js, f"Missing _diagLog event: {event_name}"


def test_backend_timing_instrumentation_metadata():
    """POST /api/receiving/audio returns monotonic backend stage timings without leaking secrets."""
    import struct
    sr = 16000
    pcm = b"\x00\x00" * 1600
    wav_header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16, 1, 1, sr, sr * 2, 2, 16, b"data", len(pcm),
    )
    wav_bytes = wav_header + pcm

    client = TestClient(app)
    start = client.post("/api/receiving/start", json={"language": "ta-IN"})
    assert start.status_code == 200
    sess_id = start.json()["session_id"]

    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        mock_asr.return_value = ASRResult(
            transcript="Yes",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            detected_language="en-IN",
            latency_ms=12.5,
        )
        r = client.post(
            "/api/receiving/audio",
            data={"session_id": sess_id, "sequence_id": "seq_timing_1", "language": "unknown"},
            files={"audio": ("utterance.wav", wav_bytes, "audio/wav")},
        )
        assert r.status_code == 200
        timings = r.json().get("timings")
        assert isinstance(timings, dict)
        for key in [
            "audio_received_ms",
            "wav_validation_ms",
            "sarvam_api_ms",
            "sarvam_start_offset_ms",
            "sarvam_end_offset_ms",
            "transcript_parsing_ms",
            "supplier_po_matching_ms",
            "reconciliation_ms",
            "response_generation_ms",
            "tts_generation_ms",
            "total_backend_ms",
        ]:
            assert key in timings, f"Missing timing key: {key}"
            assert isinstance(timings[key], (int, float))
            assert timings[key] >= 0.0
        assert timings["tts_mode"] == "client_web_speech"
        assert timings["wav_meta"]["valid_wav"] is True
        assert timings["wav_meta"]["sample_rate"] == 16000
        assert "SARVAM_API_KEY" not in str(timings)
