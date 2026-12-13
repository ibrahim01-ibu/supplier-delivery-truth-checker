import base64
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from backend import tts_service
from backend.main import app


client = TestClient(app)


def test_sarvam_lang_and_speaker_mapping():
    assert tts_service._resolve_sarvam_target_lang("en") == "en-IN"
    assert tts_service._resolve_sarvam_target_lang("ta") == "ta-IN"
    assert tts_service._resolve_sarvam_target_lang("tanglish") == "ta-IN"
    assert tts_service._resolve_sarvam_target_lang("ta_en") == "ta-IN"

    assert tts_service._resolve_sarvam_speaker("aarti") == "aarti_hi_customer"
    assert tts_service._resolve_sarvam_speaker("aayan") == "aayan_hi_conversational"
    assert tts_service._resolve_sarvam_speaker(None) == "aarti_hi_customer"
    assert tts_service._resolve_sarvam_speaker("unknown") == "aarti_hi_customer"


def test_sarvam_tts_endpoint_primary_and_cache(monkeypatch):
    tts_service._TTS_CACHE.clear()
    monkeypatch.setenv("SARVAM_API_KEY", "test-sarvam-key")

    fake_mp3 = b"ID3" + b"\x00" * 1200
    encoded = base64.b64encode(fake_mp3).decode("ascii")
    calls = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append((url, headers, json))
            return httpx.Response(
                200,
                json={"audios": [encoded]},
                request=httpx.Request("POST", url),
            )

    with patch("backend.tts_service.httpx.AsyncClient", FakeAsyncClient):
        resp1 = client.post(
            "/api/tts",
            json={"text": "8 petti vandhirukku", "lang": "tanglish", "speaker": "aayan"},
        )
        assert resp1.status_code == 200
        assert resp1.content == fake_mp3
        assert resp1.headers.get("X-TTS-Provider") == "sarvam"
        assert resp1.headers.get("X-TTS-Speaker") == "aayan_hi_conversational"
        assert resp1.headers.get("X-TTS-Model") == tts_service.SARVAM_TTS_MODEL
        assert len(calls) == 1
        assert calls[0][2]["target_language_code"] == "ta-IN"
        assert calls[0][2]["speaker"] == "aayan_hi_conversational"
        assert calls[0][2]["model"] == "bulbul:v4-flash"
        assert calls[0][2]["speech_sample_rate"] == 24000
        assert calls[0][2]["pace"] == 1

        # Second identical call should hit _TTS_CACHE without calling Sarvam again
        resp2 = client.post(
            "/api/tts",
            json={"text": "8 petti vandhirukku", "lang": "tanglish", "speaker": "aayan"},
        )
        assert resp2.status_code == 200
        assert resp2.content == fake_mp3
        assert resp2.headers.get("X-TTS-Provider") == "sarvam"
        assert len(calls) == 1


def test_sarvam_tts_fallback_to_edge_on_http_error(monkeypatch):
    tts_service._TTS_CACHE.clear()
    monkeypatch.setenv("SARVAM_API_KEY", "test-sarvam-key")

    class FailingAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, headers=None, json=None):
            return httpx.Response(
                502,
                text="Bad Gateway",
                request=httpx.Request("POST", url),
            )

    edge_chunk = b"EDGE_MP3_BYTES"

    class FakeEdgeCommunicate:
        def __init__(self, text, voice, rate="+6%"):
            self.text = text
            self.voice = voice
            self.rate = rate

        async def stream(self):
            yield {"type": "audio", "data": edge_chunk}

    with (
        patch("backend.tts_service.httpx.AsyncClient", FailingAsyncClient),
        patch("backend.tts_service.edge_tts.Communicate", FakeEdgeCommunicate),
    ):
        resp = client.post(
            "/api/tts",
            json={"text": "Claim logged", "lang": "en", "speaker": "aarti"},
        )
        assert resp.status_code == 200
        assert resp.content == edge_chunk
        assert resp.headers.get("X-TTS-Provider") == "edge_tts"


def test_sarvam_tts_fallback_to_edge_on_timeout_and_missing_key(monkeypatch):
    tts_service._TTS_CACHE.clear()
    monkeypatch.setenv("SARVAM_API_KEY", "test-sarvam-key")

    class TimeoutAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, headers=None, json=None):
            raise httpx.ReadTimeout("timed out")

    edge_chunk = b"EDGE_FALLBACK_AUDIO"

    class FakeEdgeCommunicate:
        def __init__(self, text, voice, rate="+6%"):
            self.text = text
            self.voice = voice
            self.rate = rate

        async def stream(self):
            yield {"type": "audio", "data": edge_chunk}

    with (
        patch("backend.tts_service.httpx.AsyncClient", TimeoutAsyncClient),
        patch("backend.tts_service.edge_tts.Communicate", FakeEdgeCommunicate),
    ):
        resp_timeout = client.post(
            "/api/tts",
            json={"text": "Timeout fallback test", "lang": "en", "speaker": "aarti"},
        )
        assert resp_timeout.status_code == 200
        assert resp_timeout.content == edge_chunk
        assert resp_timeout.headers.get("X-TTS-Provider") == "edge_tts"

    # Also verify missing SARVAM_API_KEY falls back to Edge TTS
    tts_service._TTS_CACHE.clear()
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    with patch("backend.tts_service.edge_tts.Communicate", FakeEdgeCommunicate):
        resp_no_key = client.post(
            "/api/tts",
            json={"text": "Missing key fallback", "lang": "ta", "speaker": "aayan"},
        )
        assert resp_no_key.status_code == 200
        assert resp_no_key.content == edge_chunk
        assert resp_no_key.headers.get("X-TTS-Provider") == "edge_tts"
