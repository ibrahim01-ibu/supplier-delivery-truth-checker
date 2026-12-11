"""Sarvam Saaras v4 Speech-to-Text Integration Service.
- Model: saaras:v4
- Mode: codemix (Tamil + Indian English + Tanglish)
- Default language_code: unknown (automatic language detection)
- Dynamic keyterms built from pending suppliers, POs, invoices, and item names.
- Never exposes API credentials to frontend; optional for application startup.
"""
import os
import time
from dataclasses import dataclass
from typing import Optional, List, Dict, Any
import httpx

SARVAM_STT_URL = "https://api.sarvam.ai/speech-to-text"
DEFAULT_MODEL = "saaras:v4"
DEFAULT_MODE = "codemix"
DEFAULT_LANGUAGE = "unknown"
MAX_AUDIO_BYTES = 15 * 1024 * 1024  # Guardrail for <=30s compressed audio

_REAL_HTTPX_CLIENT = httpx.Client
_SARVAM_HTTP_CLIENT: Optional[httpx.Client] = None


def _get_sarvam_http_client() -> httpx.Client:
    """Return a shared persistent httpx.Client for Sarvam TCP/TLS connection reuse."""
    global _SARVAM_HTTP_CLIENT
    if _SARVAM_HTTP_CLIENT is None or _SARVAM_HTTP_CLIENT.is_closed:
        _SARVAM_HTTP_CLIENT = _REAL_HTTPX_CLIENT(
            limits=httpx.Limits(max_keepalive_connections=4, max_connections=10)
        )
    return _SARVAM_HTTP_CLIENT


@dataclass
class ASRResult:
    transcript: str
    engine: str
    model: str
    mode: str
    detected_language: Optional[str] = None
    confidence: Optional[float] = None  # Only populated if returned by provider
    latency_ms: float = 0.0
    request_id: Optional[str] = None
    error: Optional[str] = None
    asr_provider_used: Optional[str] = None


def get_sarvam_api_key() -> str:
    return os.getenv("SARVAM_API_KEY", "").strip()


def get_sarvam_language_code() -> str:
    return os.getenv("SARVAM_LANGUAGE_CODE", DEFAULT_LANGUAGE).strip() or DEFAULT_LANGUAGE


def is_sarvam_configured() -> bool:
    return bool(get_sarvam_api_key())


def build_dynamic_keyterms(
    known_suppliers: List[Dict[str, str]],
    active_pos: List[Dict[str, Any]],
    current_item: Optional[Dict[str, Any]] = None,
) -> str:
    """Builds a concise contextual prompt/keyterms string from live warehouse records."""
    terms: List[str] = []
    for s in known_suppliers[:10]:
        if s.get("name"):
            terms.append(s["name"])
    for po in active_pos[:10]:
        if po.get("po_number"):
            terms.append(po["po_number"])
        if po.get("invoice_number"):
            terms.append(po["invoice_number"])
        for it in po.get("items", [])[:10]:
            if it.get("item_name"):
                terms.append(it["item_name"])
    if current_item and current_item.get("item_name"):
        terms.insert(0, current_item["item_name"])

    # Core warehouse vocabulary
    terms.extend(["bag", "kg", "box", "petti", "petty", "piece", "packet", "litre", "damage", "damaged", "missing", "received", "confirm", "sari", "illa"])

    # Deduplicate preserving order
    seen = set()
    unique_terms = []
    for t in terms:
        k = t.strip()
        if k and k.lower() not in seen:
            seen.add(k.lower())
            unique_terms.append(k)

    return ", ".join(unique_terms[:30])


def transcribe_audio_sarvam(
    audio_bytes: bytes,
    filename: str = "utterance.webm",
    content_type: str = "audio/webm",
    keyterms: str = "",
    language_code: Optional[str] = None,
    timeout_seconds: Optional[float] = None,
) -> ASRResult:
    """Sends a <=30s audio segment to Sarvam Saaras v4 in codemix mode."""
    api_key = get_sarvam_api_key()
    if not api_key:
        return ASRResult(
            transcript="",
            engine="sarvam",
            model=DEFAULT_MODEL,
            mode=DEFAULT_MODE,
            error="SARVAM_API_KEY is not configured",
        )

    if not audio_bytes:
        return ASRResult(
            transcript="",
            engine="sarvam",
            model=DEFAULT_MODEL,
            mode=DEFAULT_MODE,
            error="Empty audio payload",
        )

    if len(audio_bytes) > MAX_AUDIO_BYTES:
        return ASRResult(
            transcript="",
            engine="sarvam",
            model=DEFAULT_MODEL,
            mode=DEFAULT_MODE,
            error="Audio payload exceeds maximum REST limit",
        )

    lang = language_code or get_sarvam_language_code()
    timeout = timeout_seconds or float(os.getenv("SARVAM_ASR_TIMEOUT", "15.0"))

    form_data: Dict[str, str] = {
        "model": DEFAULT_MODEL,
        "mode": DEFAULT_MODE,
        "language_code": lang,
    }
    if keyterms:
        form_data["prompt"] = keyterms

    t0 = time.perf_counter()
    try:
        if httpx.Client is not _REAL_HTTPX_CLIENT:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(
                    SARVAM_STT_URL,
                    headers={"api-subscription-key": api_key},
                    data=form_data,
                    files={"file": (filename, audio_bytes, content_type)},
                )
        else:
            client = _get_sarvam_http_client()
            resp = client.post(
                SARVAM_STT_URL,
                headers={"api-subscription-key": api_key},
                data=form_data,
                files={"file": (filename, audio_bytes, content_type)},
                timeout=timeout,
            )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        if resp.status_code != 200:
            return ASRResult(
                transcript="",
                engine="sarvam",
                model=DEFAULT_MODEL,
                mode=DEFAULT_MODE,
                latency_ms=latency_ms,
                error=f"Sarvam API HTTP {resp.status_code}: {resp.text[:200]}",
            )

        payload = resp.json()
        # Never fabricate confidence; only read if provider supplies it
        raw_conf = payload.get("confidence")
        confidence = float(raw_conf) if isinstance(raw_conf, (int, float)) else None

        return ASRResult(
            transcript=(payload.get("transcript") or "").strip(),
            engine="sarvam",
            model=DEFAULT_MODEL,
            mode=DEFAULT_MODE,
            detected_language=payload.get("language_code") or payload.get("detected_language"),
            confidence=confidence,
            latency_ms=latency_ms,
            request_id=payload.get("request_id"),
        )
    except httpx.TimeoutException:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ASRResult(
            transcript="",
            engine="sarvam",
            model=DEFAULT_MODEL,
            mode=DEFAULT_MODE,
            latency_ms=latency_ms,
            error=f"Sarvam API request timed out after {timeout}s",
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ASRResult(
            transcript="",
            engine="sarvam",
            model=DEFAULT_MODEL,
            mode=DEFAULT_MODE,
            latency_ms=latency_ms,
            error=f"Sarvam API error: {str(exc)[:200]}",
        )


def get_asr_provider() -> str:
    """Return configured primary ASR provider ('wispr' default when WISPR_API_KEY is set, else 'sarvam')."""
    explicit = os.getenv("ASR_PROVIDER", "").strip().lower()
    if explicit in ("sarvam", "wispr"):
        return explicit
    from .wispr_asr_service import is_wispr_configured
    return "wispr" if is_wispr_configured() else "sarvam"


def transcribe_audio_with_provider(
    audio_bytes: bytes,
    filename: str = "utterance.wav",
    content_type: str = "audio/wav",
    keyterms: str = "",
    language_code: Optional[str] = None,
    timeout_seconds: Optional[float] = None,
) -> ASRResult:
    """Route audio to configured ASR provider with safe fallback to Sarvam."""
    provider = get_asr_provider()
    if provider == "wispr":
        from backend.wispr_asr_service import is_wispr_configured, transcribe_audio_wispr

        if is_wispr_configured():
            wispr_res = transcribe_audio_wispr(
                audio_bytes=audio_bytes,
                filename=filename,
                content_type=content_type,
                keyterms=keyterms,
                language_code=language_code,
                timeout_seconds=timeout_seconds,
            )
            if not wispr_res.error:
                wispr_res.asr_provider_used = "wispr"
                return wispr_res
            if is_sarvam_configured():
                fallback_res = transcribe_audio_sarvam(
                    audio_bytes=audio_bytes,
                    filename=filename,
                    content_type=content_type,
                    keyterms=keyterms,
                    language_code=language_code,
                    timeout_seconds=timeout_seconds,
                )
                fallback_res.asr_provider_used = "fallback_sarvam"
                return fallback_res
            wispr_res.asr_provider_used = "wispr"
            return wispr_res

        if is_sarvam_configured():
            fallback_res = transcribe_audio_sarvam(
                audio_bytes=audio_bytes,
                filename=filename,
                content_type=content_type,
                keyterms=keyterms,
                language_code=language_code,
                timeout_seconds=timeout_seconds,
            )
            fallback_res.asr_provider_used = "fallback_sarvam"
            return fallback_res
        wispr_res = transcribe_audio_wispr(
            audio_bytes=audio_bytes,
            filename=filename,
            content_type=content_type,
            keyterms=keyterms,
            language_code=language_code,
            timeout_seconds=timeout_seconds,
        )
        wispr_res.asr_provider_used = "wispr"
        return wispr_res

    sarvam_res = transcribe_audio_sarvam(
        audio_bytes=audio_bytes,
        filename=filename,
        content_type=content_type,
        keyterms=keyterms,
        language_code=language_code,
        timeout_seconds=timeout_seconds,
    )
    sarvam_res.asr_provider_used = "sarvam"
    return sarvam_res
