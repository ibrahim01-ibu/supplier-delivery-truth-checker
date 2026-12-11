"""Focused tests for Tier 6 Sprint 1 hardening guarantees."""
import io
import uuid
import wave
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.asr_service import ASRResult, build_dynamic_keyterms, get_asr_provider, transcribe_audio_with_provider
from backend import database as db_mod
from backend.database import GoodsReceivedNote, LearnedIntentExample, Supplier
from backend.main import _IDEMPOTENCY_CACHE, SessionLocal, app
from backend.semantic_intent_engine import SemanticIntentClassifier


def _make_wav_bytes(duration_ms: int = 250, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    n_frames = int(sample_rate * (duration_ms / 1000.0))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * n_frames)
    return buf.getvalue()


def test_wispr_primary_default_and_sarvam_override_and_health(monkeypatch):
    monkeypatch.delenv("ASR_PROVIDER", raising=False)
    monkeypatch.setenv("WISPR_API_KEY", "wispr-test-key")
    monkeypatch.setenv("SARVAM_API_KEY", "sarvam-test-key")

    assert get_asr_provider() == "wispr"

    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200
    h_json = health.json()
    assert h_json["primary_asr"] == "wispr"
    assert h_json["wispr_configured"] is True
    assert h_json["sarvam_configured"] is True

    status_res = client.get("/api/asr/status")
    assert status_res.status_code == 200
    s_json = status_res.json()
    assert s_json["primary_asr"] == "wispr"
    assert s_json["primary_engine"] == "wispr"

    monkeypatch.setenv("ASR_PROVIDER", "sarvam")
    assert get_asr_provider() == "sarvam"
    assert client.get("/health").json()["primary_asr"] == "sarvam"


def test_dynamic_keyterms_and_wispr_fallback_metadata(monkeypatch):
    terms = build_dynamic_keyterms([{"name": "Kumar Electricals"}], [{"items": [{"item_name": "LED Bulb 9W"}]}])
    for required in ("petti", "damaged", "confirm", "Kumar Electricals", "LED Bulb 9W"):
        assert required in terms

    monkeypatch.delenv("ASR_PROVIDER", raising=False)
    monkeypatch.setenv("WISPR_API_KEY", "wispr-test-key")
    monkeypatch.setenv("SARVAM_API_KEY", "sarvam-test-key")

    wispr_err = ASRResult(transcript="", engine="wispr", model="wispr-flow", mode="rest", error="timeout")
    sarvam_ok = ASRResult(transcript="8 petti", engine="sarvam", model="saaras:v3", mode="codemix", latency_ms=110.0)

    with patch("backend.wispr_asr_service.transcribe_audio_wispr", return_value=wispr_err), \
         patch("backend.asr_service.transcribe_audio_sarvam", return_value=sarvam_ok):
        res = transcribe_audio_with_provider(
            audio_bytes=_make_wav_bytes(),
            filename="test.wav",
            content_type="audio/wav",
            keyterms=terms,
        )
    assert res.transcript == "8 petti"
    assert res.engine == "sarvam"
    assert res.asr_provider_used == "fallback_sarvam"


def test_evidence_photo_db_roundtrip_without_disk_file(tmp_path, monkeypatch):
    monkeypatch.setenv("EVIDENCE_DIR", str(tmp_path / "ephemeral_ev"))

    with SessionLocal() as db:
        sup = Supplier(id=str(uuid.uuid4()), name=f"Test Sup {uuid.uuid4().hex[:6]}")
        db.add(sup)
        db.flush()
        grn = GoodsReceivedNote(
            id=str(uuid.uuid4()),
            grn_number=f"GRN-T6-{uuid.uuid4().hex[:6]}",
            supplier_id=sup.id,
            total_accepted_value=1000.0,
            total_discrepancy_value=200.0,
        )
        db.add(grn)
        db.commit()
        grn_id = grn.id

    client = TestClient(app)
    img_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    up = client.post(
        f"/api/grns/{grn_id}/evidence",
        files={"file": ("proof.jpg", img_bytes, "image/jpeg")},
        data={"recorded_by": "Tester"},
    )
    assert up.status_code == 200
    photo_url = up.json()["url"]

    # Wipe ephemeral disk directory completely; GET must still serve from DB
    for p in (tmp_path / "ephemeral_ev").glob("*"):
        p.unlink()

    fetched = client.get(photo_url)
    assert fetched.status_code == 200
    assert fetched.content == img_bytes
    assert fetched.headers["content-type"].startswith("image/jpeg")


def test_learned_intent_examples_persist_in_db():
    phrase = f"custom ledger shortcut {uuid.uuid4().hex[:6]}"
    c1 = SemanticIntentClassifier(learned_path=None)
    res = c1.record_confirmed_correction(phrase, "OPEN_DELIVERY_HISTORY", confirmed=True)
    assert res["stored"] is True

    with db_mod._SessionLocal() as db:
        rows = db.query(LearnedIntentExample).filter(LearnedIntentExample.intent == "OPEN_DELIVERY_HISTORY").all()
        assert any(phrase in r.text for r in rows)

    c2 = SemanticIntentClassifier(learned_path=None)
    assert any(phrase in ex["normalized_text"] for ex in c2._learned_examples)


def test_copilot_turn_and_audio_idempotency(monkeypatch):
    _IDEMPOTENCY_CACHE.clear()
    client = TestClient(app)
    calls = {"count": 0}

    async def fake_process_copilot_turn(**kwargs):
        calls["count"] += 1
        return {
            "session_id": kwargs["session_id"],
            "transcript": kwargs["transcript"],
            "action": "UPDATE_COUNTS",
            "reply_text": f"call-{calls['count']}",
            "ui_command": "none",
            "card_data": {"call_num": calls["count"]},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": 0.0, "nlu_ms": 1.0, "total_ms": 1.0, "path": "fast_deterministic"},
        }

    monkeypatch.setattr("backend.main.process_copilot_turn", fake_process_copilot_turn)

    tid = f"turn-{uuid.uuid4().hex}"
    r1 = client.post(
        "/api/copilot/turn",
        json={"session_id": "s-idem", "transcript": "8 petti", "turn_id": tid},
        headers={"X-Idempotency-Key": tid},
    )
    r2 = client.post(
        "/api/copilot/turn",
        json={"session_id": "s-idem", "transcript": "8 petti", "turn_id": tid},
        headers={"X-Idempotency-Key": tid},
    )
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json() == r2.json()
    assert calls["count"] == 1

    audio_tid = f"audio-{uuid.uuid4().hex}"
    monkeypatch.setattr(
        "backend.main._transcribe_audio",
        lambda **kw: ASRResult(
            transcript="8 petti",
            engine="wispr",
            model="wispr-flow",
            mode="rest",
            latency_ms=42.0,
            asr_provider_used="wispr",
        ),
    )
    wav = _make_wav_bytes()
    a1 = client.post(
        "/api/copilot/audio",
        files={"audio": ("u.wav", wav, "audio/wav")},
        data={"session_id": "s-idem", "turn_id": audio_tid},
    )
    a2 = client.post(
        "/api/copilot/audio",
        files={"audio": ("u.wav", wav, "audio/wav")},
        data={"session_id": "s-idem", "turn_id": audio_tid},
    )
    assert a1.status_code == 200 and a2.status_code == 200
    assert a1.json()["asr_provider_used"] == "wispr"
    assert a1.json() == a2.json()
    assert calls["count"] == 2


def test_verify_grn_renders_db_backed_image_when_disk_file_deleted(tmp_path, monkeypatch):
    monkeypatch.setenv("EVIDENCE_DIR", str(tmp_path / "ephemeral_verify"))

    with SessionLocal() as db:
        sup = Supplier(id=str(uuid.uuid4()), name=f"Verify Sup {uuid.uuid4().hex[:6]}")
        db.add(sup)
        db.flush()
        grn = GoodsReceivedNote(
            id=str(uuid.uuid4()),
            grn_number=f"GRN-V-{uuid.uuid4().hex[:6]}",
            supplier_id=sup.id,
            total_accepted_value=500.0,
            total_discrepancy_value=120.0,
        )
        db.add(grn)
        db.commit()
        grn_id = grn.id

    client = TestClient(app)
    img_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    up = client.post(
        f"/api/grns/{grn_id}/evidence",
        files={"file": ("proof.jpg", img_bytes, "image/jpeg")},
        data={"recorded_by": "Tester"},
    )
    assert up.status_code == 200
    photo_url = up.json()["url"]

    for p in (tmp_path / "ephemeral_verify").glob("*"):
        p.unlink()

    page = client.get(f"/verify/{grn_id}")
    assert page.status_code == 200
    assert "data:image/jpeg;base64," in page.text or photo_url in page.text
    assert client.get(photo_url).content == img_bytes


def test_chunked_streaming_tts_multi_chunk_and_cache():
    from backend.tts_service import _TTS_CACHE

    _TTS_CACHE.clear()
    client = TestClient(app)

    class _ChunkedCommunicate:
        calls = 0

        def __init__(self, text, voice, rate="+6%"):
            _ChunkedCommunicate.calls += 1

        async def stream(self):
            yield {"type": "audio", "data": b"ID3CHUNK1"}
            yield {"type": "WordBoundary", "data": b""}
            yield {"type": "audio", "data": b"CHUNK2"}

    with patch("backend.tts_service.edge_tts.Communicate", _ChunkedCommunicate):
        r1 = client.post("/api/tts", json={"text": "Stream test 96 units.", "lang": "ta_en"})
        assert r1.status_code == 200
        assert r1.headers["content-type"].startswith("audio/mpeg")
        assert r1.content == b"ID3CHUNK1CHUNK2"
        assert _ChunkedCommunicate.calls == 1

        r2 = client.post("/api/tts", json={"text": "Stream test 96 units.", "lang": "ta_en"})
        assert r2.status_code == 200
        assert r2.content == b"ID3CHUNK1CHUNK2"
        assert _ChunkedCommunicate.calls == 1


def test_per_hop_latency_telemetry_in_copilot_responses(monkeypatch):
    _IDEMPOTENCY_CACHE.clear()
    client = TestClient(app)

    async def fake_turn(**kwargs):
        return {
            "session_id": kwargs["session_id"],
            "transcript": kwargs["transcript"],
            "action": "UPDATE_COUNTS",
            "reply_text": "ok",
            "ui_command": "none",
            "card_data": {},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": kwargs.get("asr_ms", 0.0), "nlu_ms": 2.5, "total_ms": 5.0, "path": "fast_deterministic"},
        }

    monkeypatch.setattr("backend.main.process_copilot_turn", fake_turn)
    monkeypatch.setattr(
        "backend.main._transcribe_audio",
        lambda **kw: ASRResult(
            transcript="8 petti",
            engine="wispr",
            model="wispr-flow",
            mode="rest",
            latency_ms=35.0,
            asr_provider_used="wispr",
        ),
    )

    t_res = client.post("/api/copilot/turn", json={"session_id": "s-tel", "transcript": "8 petti"})
    assert t_res.status_code == 200
    tel = t_res.json()["telemetry"]
    assert set(["stt_ms", "nlu_ms", "db_ms", "total_ms", "asr_provider_used"]).issubset(tel.keys())
    assert tel["asr_provider_used"] == "text"

    a_res = client.post(
        "/api/copilot/audio",
        files={"audio": ("u.wav", _make_wav_bytes(), "audio/wav")},
        data={"session_id": "s-tel"},
    )
    assert a_res.status_code == 200
    a_tel = a_res.json()["telemetry"]
    assert a_tel["stt_ms"] == 35.0
    assert a_tel["asr_provider_used"] == "wispr"
    assert a_tel["db_ms"] >= 0.0


def test_wispr_empty_keyterms_and_non_200_logging(monkeypatch, caplog):
    from unittest.mock import MagicMock
    from backend.wispr_asr_service import transcribe_audio_wispr

    monkeypatch.setenv("WISPR_API_KEY", "wispr-test-key")
    captured_payloads = []

    class _FakeResp:
        status_code = 404
        text = "Not Found"
        headers = {}

    class _FakeClient:
        def post(self, url, headers=None, json=None, timeout=None):
            captured_payloads.append(json)
            return _FakeResp()

    with patch("backend.wispr_asr_service._get_wispr_http_client", return_value=_FakeClient()):
        res = transcribe_audio_wispr(_make_wav_bytes(), keyterms="")
    assert "dictionary_context" not in captured_payloads[0]["context"]
    assert "HTTP 404" in (res.error or "")
    assert "HTTP 404" in caplog.text


def test_frontend_sprint2_dsp_bargein_and_telemetry_hooks():
    from pathlib import Path

    js_text = Path("frontend/app.js").read_text(encoding="utf-8")
    assert "sampleRate: 16000" in js_text
    assert "bargeInThresh" in js_text
    assert "_copilotConfirmInFlight" in js_text
    assert "p95_ms" in js_text
    assert "tts_ttfb_ms" in js_text
    assert Path("docs/pitch_architecture.mmd").exists()
