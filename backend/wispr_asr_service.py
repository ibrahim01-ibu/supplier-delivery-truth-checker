"""Official Wispr Flow Voice Interface API Speech-to-Text Service.

Verified against https://api-docs.wisprflow.ai/rest_api_transcribe.md and request_schema.md:
- REST endpoint: POST https://platform-api.wisprflow.ai/api/v1/dash/api
- WebSocket endpoint (streaming reference): wss://platform-api.wisprflow.ai/api/v1/dash/ws
- Auth header: Authorization: Bearer <WISPR_API_KEY>
- Audio payload: Base64-encoded 16kHz WAV (max 25 MB / 6 minutes)
- Language parameter: optional array of ISO 639-1 codes (e.g. ["ta", "en"]);
  Tamil benefits from explicit selection rather than auto-detect alone.
- Context parameter: official `context` object (`app`, `dictionary_context`),
  replacing deprecated `properties`.
- Access note: Wispr Flow API requires partner/enterprise approval via platform.wisprflow.ai.
"""
import base64
import logging
import os
import time
from typing import Any, Dict, List, Optional

import httpx

from backend.asr_service import ASRResult

logger = logging.getLogger("sdtc.wispr_asr")

WISPR_REST_URL = "https://platform-api.wisprflow.ai/api/v1/dash/api"
WISPR_WS_URL = "wss://platform-api.wisprflow.ai/api/v1/dash/ws"
WISPR_MODEL = "flow-v1"
WISPR_MODE = "codemix"
WISPR_MAX_AUDIO_BYTES = 25 * 1024 * 1024  # 25 MB documented REST limit

_REAL_HTTPX_CLIENT = httpx.Client
_WISPR_HTTP_CLIENT: Optional[httpx.Client] = None


def _get_wispr_http_client() -> httpx.Client:
    """Return a shared persistent httpx.Client for Wispr TCP/TLS connection reuse."""
    global _WISPR_HTTP_CLIENT
    if _WISPR_HTTP_CLIENT is None or _WISPR_HTTP_CLIENT.is_closed:
        _WISPR_HTTP_CLIENT = _REAL_HTTPX_CLIENT(
            limits=httpx.Limits(max_keepalive_connections=4, max_connections=10)
        )
    return _WISPR_HTTP_CLIENT


def get_wispr_api_key() -> str:
    return os.getenv("WISPR_API_KEY", "").strip()


def is_wispr_configured() -> bool:
    return bool(get_wispr_api_key())


def get_wispr_rest_url() -> str:
    return os.getenv("WISPR_API_URL", WISPR_REST_URL).strip() or WISPR_REST_URL


def _map_language_codes(language_code: Optional[str]) -> Optional[List[str]]:
    """Convert SDTC/env language hints to ISO 639-1 code list for Wispr Flow."""
    raw = (language_code or "").strip()
    if not raw or raw.lower() == "unknown":
        raw = os.getenv("WISPR_LANGUAGES", "ta,en").strip()
    if not raw or raw.lower() in ("auto", "none", "unknown"):
        return None
    codes: List[str] = []
    for part in raw.split(","):
        token = part.strip().lower()
        if not token:
            continue
        iso = token.split("-")[0]
        if len(iso) == 2 and iso not in codes:
            codes.append(iso)
    return codes or None


def transcribe_audio_wispr(
    audio_bytes: bytes,
    filename: str = "utterance.wav",
    content_type: str = "audio/wav",
    keyterms: str = "",
    language_code: Optional[str] = None,
    timeout_seconds: Optional[float] = None,
    max_retries: int = 2,
) -> ASRResult:
    """Send a <=25MB 16kHz WAV audio segment to Wispr Flow REST API."""
    api_key = get_wispr_api_key()
    if not api_key:
        return ASRResult(
            transcript="",
            engine="wispr",
            model=WISPR_MODEL,
            mode=WISPR_MODE,
            error="WISPR_API_KEY is not configured",
        )

    if not audio_bytes:
        return ASRResult(
            transcript="",
            engine="wispr",
            model=WISPR_MODEL,
            mode=WISPR_MODE,
            error="Empty audio payload",
        )

    if len(audio_bytes) > WISPR_MAX_AUDIO_BYTES:
        return ASRResult(
            transcript="",
            engine="wispr",
            model=WISPR_MODEL,
            mode=WISPR_MODE,
            error="Audio payload exceeds Wispr maximum 25MB limit",
        )

    url = get_wispr_rest_url()
    timeout = timeout_seconds or float(os.getenv("WISPR_ASR_TIMEOUT", "15.0"))
    lang_list = _map_language_codes(language_code)

    payload: Dict[str, Any] = {
        "audio": base64.b64encode(audio_bytes).decode("ascii"),
    }
    if lang_list:
        payload["language"] = lang_list

    dict_terms = [t.strip() for t in (keyterms or "").split(",") if t.strip()][:50]
    context_obj: Dict[str, Any] = {
        "app": {
            "name": "Supplier Delivery Truth Checker",
            "type": "other",
        },
    }
    if dict_terms:
        context_obj["dictionary_context"] = dict_terms
    payload["context"] = context_obj

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    t0 = time.perf_counter()
    last_error = "Wispr API request failed"
    for attempt in range(max_retries + 1):
        try:
            if httpx.Client is not _REAL_HTTPX_CLIENT:
                with httpx.Client(timeout=timeout) as client:
                    resp = client.post(url, headers=headers, json=payload)
            else:
                client = _get_wispr_http_client()
                resp = client.post(url, headers=headers, json=payload, timeout=timeout)

            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

            if resp.status_code == 200:
                data = resp.json()
                body = data.get("body") if isinstance(data.get("body"), dict) else data
                transcript = (body.get("text") or data.get("text") or "").strip()
                detected_lang = body.get("detected_language") or data.get("detected_language")
                return ASRResult(
                    transcript=transcript,
                    engine="wispr",
                    model=WISPR_MODEL,
                    mode=WISPR_MODE,
                    detected_language=detected_lang,
                    confidence=None,
                    latency_ms=latency_ms,
                    request_id=data.get("request_id") or data.get("id"),
                )

            if resp.status_code in (401, 403):
                logger.warning("Wispr API non-200 response: HTTP %s", resp.status_code)
                return ASRResult(
                    transcript="",
                    engine="wispr",
                    model=WISPR_MODEL,
                    mode=WISPR_MODE,
                    latency_ms=latency_ms,
                    error=f"Wispr API authentication failed (HTTP {resp.status_code})",
                )

            if resp.status_code == 429:
                logger.warning("Wispr API non-200 response: HTTP 429 (attempt %s)", attempt + 1)
                last_error = "Wispr API rate limit exceeded (HTTP 429)"
                if attempt < max_retries:
                    retry_after = resp.headers.get("Retry-After")
                    delay = min(2.0, float(retry_after)) if retry_after and retry_after.replace(".", "", 1).isdigit() else 0.25 * (attempt + 1)
                    time.sleep(delay)
                    continue
                return ASRResult(
                    transcript="",
                    engine="wispr",
                    model=WISPR_MODEL,
                    mode=WISPR_MODE,
                    latency_ms=latency_ms,
                    error=last_error,
                )

            if resp.status_code >= 500 and attempt < max_retries:
                logger.warning("Wispr API non-200 response: HTTP %s (retrying)", resp.status_code)
                last_error = f"Wispr API HTTP {resp.status_code}"
                time.sleep(0.2 * (attempt + 1))
                continue

            logger.warning("Wispr API non-200 response: HTTP %s", resp.status_code)
            return ASRResult(
                transcript="",
                engine="wispr",
                model=WISPR_MODEL,
                mode=WISPR_MODE,
                latency_ms=latency_ms,
                error=f"Wispr API HTTP {resp.status_code}: {resp.text[:200]}",
            )
        except httpx.TimeoutException:
            last_error = f"Wispr API request timed out after {timeout}s"
            if attempt < max_retries:
                time.sleep(0.2 * (attempt + 1))
                continue
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return ASRResult(
                transcript="",
                engine="wispr",
                model=WISPR_MODEL,
                mode=WISPR_MODE,
                latency_ms=latency_ms,
                error=last_error,
            )
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            logger.warning("Wispr ASR error: %s", type(exc).__name__)
            return ASRResult(
                transcript="",
                engine="wispr",
                model=WISPR_MODEL,
                mode=WISPR_MODE,
                latency_ms=latency_ms,
                error=f"Wispr API error: {str(exc)[:200]}",
            )

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return ASRResult(
        transcript="",
        engine="wispr",
        model=WISPR_MODEL,
        mode=WISPR_MODE,
        latency_ms=latency_ms,
        error=last_error,
    )
