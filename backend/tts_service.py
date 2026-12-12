"""Neural Text-to-Speech (edge-tts) service with in-memory LRU caching."""
import asyncio
from collections import OrderedDict
import logging
import re
from typing import Tuple

import edge_tts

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

_TTS_CACHE: "OrderedDict[Tuple[str, str], bytes]" = OrderedDict()
_TTS_CACHE_MAX = 128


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
