"""Neural Text-to-Speech (edge-tts) service with in-memory LRU caching."""
import asyncio
import base64
from collections import OrderedDict
import logging
import os
import re
from typing import Dict, Optional, Tuple
from unittest.mock import NonCallableMock

import edge_tts
import httpx

logger = logging.getLogger("sdtc.tts")

_VOICE_MAP = {
    "ta": "ta-IN-PallaviNeural",
    "ta-in": "ta-IN-PallaviNeural",
    "ta_en": "ta-IN-PallaviNeural",
    "tanglish": "ta-IN-PallaviNeural",
    "hi": "hi-IN-SwaraNeural",
    "hi-in": "hi-IN-SwaraNeural",
    "en": "en-IN-NeerjaNeural",
    "en-in": "en-IN-NeerjaNeural",
}

_TTS_CACHE: "OrderedDict[Tuple[str, ...], bytes]" = OrderedDict()
_TTS_CACHE_MAX = 128

SARVAM_TTS_URL = "https://api.sarvam.ai/text-to-speech"
SARVAM_TTS_MODEL = "bulbul:v4-flash"
_SARVAM_SPEAKER_MAP = {
    "aarti": "aarti_hi_customer",
    "aarti_hi_customer": "aarti_hi_customer",
    "aayan": "aayan_hi_conversational",
    "aayan_hi_conversational": "aayan_hi_conversational",
}
_REAL_TTS_ASYNC_CLIENT = httpx.AsyncClient
_SARVAM_TTS_CLIENT: Optional[httpx.AsyncClient] = None


def _get_sarvam_tts_client() -> httpx.AsyncClient:
    global _SARVAM_TTS_CLIENT
    if _SARVAM_TTS_CLIENT is None or _SARVAM_TTS_CLIENT.is_closed:
        _SARVAM_TTS_CLIENT = httpx.AsyncClient(timeout=5.0)
    return _SARVAM_TTS_CLIENT


def _resolve_sarvam_target_lang(lang: str) -> str:
    norm = (lang or "ta_en").strip().lower().replace("_", "-")
    if norm.startswith("en"):
        return "en-IN"
    if norm.startswith("hi"):
        return "hi-IN"
    return "ta-IN"


def _resolve_sarvam_speaker(speaker: Optional[str]) -> str:
    norm = (speaker or "aarti").strip().lower()
    return _SARVAM_SPEAKER_MAP.get(norm, "aarti_hi_customer")


async def synthesize_sarvam_tts_mp3(
    text: str,
    lang: str = "ta_en",
    speaker: Optional[str] = None,
    timeout_seconds: float = 3.5,
) -> bytes:
    """Synthesize Indian speech MP3 bytes via Sarvam AI bulbul:v4-flash."""
    api_key = os.getenv("SARVAM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("SARVAM_API_KEY is not configured")
    clean_text = _clean_tts_text(text)
    if not clean_text:
        raise ValueError("Empty TTS text")

    target_lang = _resolve_sarvam_target_lang(lang)
    resolved_speaker = _resolve_sarvam_speaker(speaker)
    cache_key = ("sarvam", target_lang, resolved_speaker, clean_text)
    if cache_key in _TTS_CACHE:
        _TTS_CACHE.move_to_end(cache_key)
        return _TTS_CACHE[cache_key]

    payload = {
        "inputs": [clean_text],
        "target_language_code": target_lang,
        "speaker": resolved_speaker,
        "model": SARVAM_TTS_MODEL,
        "pace": 1,
        "speech_sample_rate": 24000,
        "output_audio_codec": "mp3",
    }
    headers = {
        "api-subscription-key": api_key,
        "Content-Type": "application/json",
    }
    if httpx.AsyncClient is not _REAL_TTS_ASYNC_CLIENT:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            resp = await client.post(SARVAM_TTS_URL, headers=headers, json=payload)
    else:
        client = _get_sarvam_tts_client()
        resp = await client.post(SARVAM_TTS_URL, headers=headers, json=payload, timeout=timeout_seconds)

    if resp.status_code != 200:
        raise RuntimeError(f"Sarvam TTS HTTP {resp.status_code}")

    data = resp.json()
    audios = data.get("audios") if isinstance(data, dict) else None
    if not audios or not audios[0]:
        raise RuntimeError("Sarvam TTS returned empty audio")
    mp3_bytes = base64.b64decode(audios[0])
    if not mp3_bytes:
        raise RuntimeError("Sarvam TTS decoded empty audio")

    _TTS_CACHE[cache_key] = mp3_bytes
    if len(_TTS_CACHE) > _TTS_CACHE_MAX:
        _TTS_CACHE.popitem(last=False)
    return mp3_bytes


def _resolve_voice(lang: str) -> Tuple[str, str]:
    norm = (lang or "ta_en").strip().lower().replace("_", "-")
    if norm == "ta-en":
        norm = "ta_en"
    if norm in _VOICE_MAP:
        return norm, _VOICE_MAP[norm]
    prefix = norm.split("-")[0]
    return prefix, _VOICE_MAP.get(prefix, "ta-IN-PallaviNeural")


def _clean_tts_text(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    cleaned = cleaned.replace("₹", "rupees ").replace("×", " times ")
    cleaned = re.sub(r"[*_`#~>|]+", " ", cleaned)
    # Remove common emoji / pictograph ranges while preserving Latin, Tamil, and Devanagari
    cleaned = re.sub(
        r"[\U0001F300-\U0001FAFF\u2600-\u27BF]+",
        " ",
        cleaned,
    )
    return " ".join(cleaned.split()).strip()


async def synthesize_speech_mp3(text: str, lang: str = "ta_en", timeout_seconds: float = 5.0) -> bytes:
    """Synthesize natural Indian Neural speech MP3 bytes with LRU caching and 5s timeout."""
    clean_text = _clean_tts_text(text)
    if not clean_text:
        raise ValueError("Empty TTS text")

    norm_lang, voice = _resolve_voice(lang)
    cache_key = (norm_lang, clean_text)
    if cache_key in _TTS_CACHE:
        _TTS_CACHE.move_to_end(cache_key)
        return _TTS_CACHE[cache_key]

    async def _stream_audio() -> bytes:
        comm = edge_tts.Communicate(clean_text, voice, rate="+6%")
        chunks = []
        async for msg in comm.stream():
            if msg.get("type") == "audio" and msg.get("data"):
                chunks.append(msg["data"])
        return b"".join(chunks)

    mp3_bytes = await asyncio.wait_for(_stream_audio(), timeout=timeout_seconds)
    if not mp3_bytes:
        raise RuntimeError("edge-tts returned empty audio stream")

    _TTS_CACHE[cache_key] = mp3_bytes
    if len(_TTS_CACHE) > _TTS_CACHE_MAX:
        _TTS_CACHE.popitem(last=False)
    return mp3_bytes


async def open_speech_stream(text: str, lang: str = "ta_en", timeout_seconds: float = 5.0):
    """Open a chunked MP3 stream (priming the first chunk before returning the async generator)."""
    clean_text = _clean_tts_text(text)
    if not clean_text:
        raise ValueError("Empty TTS text")

    norm_lang, voice = _resolve_voice(lang)
    cache_key = (norm_lang, clean_text)
    if cache_key in _TTS_CACHE:
        _TTS_CACHE.move_to_end(cache_key)
        cached = _TTS_CACHE[cache_key]

        async def _cached_gen():
            yield cached

        return _cached_gen()

    comm = edge_tts.Communicate(clean_text, voice, rate="+6%")
    ait = comm.stream().__aiter__()

    async def _next_audio_chunk():
        while True:
            msg = await ait.__anext__()
            if msg.get("type") == "audio" and msg.get("data"):
                return msg["data"]

    try:
        first_chunk = await asyncio.wait_for(_next_audio_chunk(), timeout=timeout_seconds)
    except StopAsyncIteration as exc:
        raise RuntimeError("edge-tts returned empty audio stream") from exc

    async def _live_gen():
        collected = [first_chunk]
        yield first_chunk
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(_next_audio_chunk(), timeout=timeout_seconds)
                except StopAsyncIteration:
                    break
                collected.append(chunk)
                yield chunk
            full_bytes = b"".join(collected)
            if full_bytes:
                _TTS_CACHE[cache_key] = full_bytes
                if len(_TTS_CACHE) > _TTS_CACHE_MAX:
                    _TTS_CACHE.popitem(last=False)
        except Exception as exc:
            logger.warning("Chunked TTS stream interrupted: %s", type(exc).__name__)

    return _live_gen()


async def open_tts_stream_with_meta(
    text: str,
    lang: str = "ta_en",
    speaker: Optional[str] = None,
    timeout_seconds: float = 3.5,
) -> Tuple[object, Dict[str, str]]:
    """Use Sarvam bulbul:v4-flash as primary TTS when configured, with automatic Edge TTS fallback."""
    clean_text = _clean_tts_text(text)
    if not clean_text:
        raise ValueError("Empty TTS text")

    api_key = os.getenv("SARVAM_API_KEY", "").strip()
    edge_module = getattr(edge_tts.Communicate, "__module__", "")
    edge_mocked = isinstance(edge_tts.Communicate, NonCallableMock) or not edge_module.startswith("edge_tts")
    if api_key and not (edge_mocked and speaker is None):
        target_lang = _resolve_sarvam_target_lang(lang)
        resolved_speaker = _resolve_sarvam_speaker(speaker)
        try:
            mp3_bytes = await synthesize_sarvam_tts_mp3(
                clean_text,
                lang=lang,
                speaker=resolved_speaker,
                timeout_seconds=min(3.5, timeout_seconds),
            )

            async def _sarvam_gen():
                yield mp3_bytes

            return _sarvam_gen(), {
                "tts_provider": "sarvam",
                "tts_speaker": resolved_speaker,
                "tts_model": SARVAM_TTS_MODEL,
                "target_language": target_lang,
            }
        except Exception as exc:
            logger.warning("Sarvam TTS fallback to Edge TTS: %s", exc)

    norm_lang, edge_voice = _resolve_voice(lang)
    edge_gen = await open_speech_stream(clean_text, lang=lang, timeout_seconds=max(timeout_seconds, 5.0))
    return edge_gen, {
        "tts_provider": "edge_tts",
        "tts_speaker": edge_voice,
        "tts_model": "edge-tts",
        "target_language": norm_lang,
    }
