"""Groq Intelligence Layer for Supplier Delivery Truth Checker (SDTC).

Provides:
1. parse_natural_utterance(transcript, context) -> dict | None
   Uses llama-3.3-70b-versatile via Groq OpenAI-compatible REST API.
2. extract_invoice_from_image(image_base64, mime_type) -> dict | None
   Uses meta-llama/llama-4-scout-17b-16e-instruct for Invoice Vision OCR.

Strict AI-vs-Math Boundary:
- Extracts entities and intents into strict JSON ONLY.
- Never calculates totals, shortages, or rupee amounts.
- Returns None on missing key, timeout, or API error so callers fall back
  cleanly to deterministic voice_parser.py / semantic_intent_engine.py.
"""
import json
import logging
import os
import re
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger("sdtc.llm_extractor")

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
FAST_NLU_MODEL = os.getenv("GROQ_FAST_NLU_MODEL", "llama-3.1-8b-instant")
NLU_MODEL = os.getenv("GROQ_NLU_MODEL", "qwen/qwen3.8-27b")
VISION_MODEL = os.getenv("GROQ_VISION_MODEL", "qwen/qwen3.8-27b")

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_LLM_HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def init_llm_http_client() -> httpx.AsyncClient:
    """Initialize or return the shared persistent httpx.AsyncClient pool for Groq."""
    global _LLM_HTTP_CLIENT
    if _LLM_HTTP_CLIENT is None or _LLM_HTTP_CLIENT.is_closed:
        _LLM_HTTP_CLIENT = _REAL_ASYNC_CLIENT(
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            timeout=15.0,
        )
    return _LLM_HTTP_CLIENT


async def close_llm_http_client() -> None:
    """Close the shared Groq httpx.AsyncClient pool cleanly on shutdown."""
    global _LLM_HTTP_CLIENT
    if _LLM_HTTP_CLIENT is not None and not _LLM_HTTP_CLIENT.is_closed:
        await _LLM_HTTP_CLIENT.aclose()
    _LLM_HTTP_CLIENT = None


async def _post_groq_chat(headers: Dict[str, str], payload: Dict[str, Any], timeout_seconds: float) -> httpx.Response:
    """Send a chat completion request using the persistent pool (or patched AsyncClient in tests)."""
    if httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            return await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
    client = init_llm_http_client()
    return await client.post(GROQ_CHAT_URL, headers=headers, json=payload, timeout=timeout_seconds)


def _parse_llm_json(raw_content: str) -> Optional[Dict[str, Any]]:
    """Strip optional <think> tags / markdown code fences and parse JSON object."""
    text = (raw_content or "").strip()
    if not text:
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        brace_match = re.search(r"\{[\s\S]*\}", text)
        if brace_match:
            try:
                parsed = json.loads(brace_match.group(0))
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                return None
        return None

_NLU_SYSTEM_PROMPT = """/no_think
You are an entity and intent extractor for a warehouse goods-receiving app in Tamil Nadu, India.
The user speaks Tamil, Tanglish (Romanized Tamil + English), or Indian English.
Ignore filler words (e.g., machan, anna, sir, please, konjam, vandhu).
NEVER perform arithmetic, totals, shortages, or rupee calculations.
Return ONLY a valid JSON object matching this exact schema:
{
  "intent": "add_supplier | add_invoice | start_receiving | record_delivery | unknown",
  "confidence": 0.0,
  "supplier": {
    "name": null,
    "phone": null,
    "city": null
  },
  "delivery_item": {
    "item_name": null,
    "container_count": 0,
    "units_per_container": 0,
    "loose_units": 0,
    "direct_received_qty": null,
    "damaged_units": 0,
    "unit_label": "piece"
  },
  "invoice": {
    "supplier_name": null,
    "invoice_number": null,
    "items": [
      { "name": "string", "billed_qty": 0, "unit": "piece", "unit_price": 0.0 }
    ]
  }
}
Rules:
- If the user mentions containers/boxes/petti with units per container (e.g. "8 petti, oru petti 12 piece, 2 loose"), set container_count=8, units_per_container=12, loose_units=2, direct_received_qty=null.
- If the user states a single direct quantity (e.g. "45 bags received"), set direct_received_qty=45 and container_count=0, units_per_container=0, loose_units=0.
- unit_label must be one of: piece, box, petti, bag, kg, packet, litre.
"""

_OCR_SYSTEM_PROMPT = """You are an Invoice OCR entity extractor.
Extract the supplier name, invoice number, invoice date, and line items from the invoice image.
NEVER calculate or modify totals. Extract printed values only.
Return ONLY a valid JSON object matching this exact schema:
{
  "supplier_name": null,
  "invoice_number": null,
  "invoice_date": null,
  "items": [
    { "name": "string", "billed_qty": 0.0, "unit": "piece", "unit_price": 0.0 }
  ]
}"""


def get_groq_api_key() -> str:
    return os.getenv("GROQ_API_KEY", "").strip()


def is_groq_configured() -> bool:
    return bool(get_groq_api_key())


def _safe_float(val: Any, default: Optional[float] = 0.0) -> Optional[float]:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


async def parse_natural_utterance(
    transcript: str,
    context: Optional[Dict[str, Any]] = None,
    timeout_seconds: float = 8.0,
) -> Optional[Dict[str, Any]]:
    """Extract intent and entities from noisy Tamil/Tanglish/English speech via Groq."""
    api_key = get_groq_api_key()
    clean_text = (transcript or "").strip()
    if not api_key or not clean_text:
        return None

    ctx_summary = json.dumps(context or {}, ensure_ascii=False)[:1500]
    payload = {
        "model": NLU_MODEL,
        "temperature": 0.0,
        "max_tokens": 220,
        "reasoning_effort": "none",
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _NLU_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"/no_think\nContext: {ctx_summary}\nUtterance: {clean_text}",
            },
        ],
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code == 400 and "reasoning_effort" in resp.text:
            payload.pop("reasoning_effort", None)
            resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code != 200:
            logger.warning("Groq NLU HTTP %s", resp.status_code)
            return None

        data = resp.json()
        raw_content = data["choices"][0]["message"]["content"]
        parsed = _parse_llm_json(raw_content)
        if not parsed:
            return None

        sup = parsed.get("supplier") if isinstance(parsed.get("supplier"), dict) else {}
        di = parsed.get("delivery_item") if isinstance(parsed.get("delivery_item"), dict) else {}
        inv = parsed.get("invoice") if isinstance(parsed.get("invoice"), dict) else {}

        unit_label = str(di.get("unit_label") or "piece").strip().lower()
        if unit_label not in ("piece", "box", "petti", "bag", "kg", "packet", "litre"):
            unit_label = "piece"

        inv_items = []
        for it in (inv.get("items") or []):
            if isinstance(it, dict) and it.get("name"):
                inv_items.append({
                    "name": str(it["name"]).strip(),
                    "billed_qty": _safe_float(it.get("billed_qty"), 0.0) or 0.0,
                    "unit": str(it.get("unit") or "piece").strip(),
                    "unit_price": _safe_float(it.get("unit_price"), 0.0) or 0.0,
                })

        return {
            "intent": str(parsed.get("intent") or "unknown").strip(),
            "confidence": _safe_float(parsed.get("confidence"), 0.0) or 0.0,
            "supplier": {
                "name": sup.get("name") or None,
                "phone": sup.get("phone") or None,
                "city": sup.get("city") or None,
            },
            "delivery_item": {
                "item_name": di.get("item_name") or None,
                "container_count": max(0, _safe_int(di.get("container_count"), 0)),
                "units_per_container": max(0, _safe_int(di.get("units_per_container"), 0)),
                "loose_units": max(0, _safe_int(di.get("loose_units"), 0)),
                "direct_received_qty": _safe_float(di.get("direct_received_qty"), None),
                "damaged_units": max(0, _safe_int(di.get("damaged_units"), 0)),
                "unit_label": unit_label,
            },
            "invoice": {
                "supplier_name": inv.get("supplier_name") or None,
                "invoice_number": inv.get("invoice_number") or None,
                "items": inv_items,
            },
        }
    except httpx.TimeoutException:
        logger.warning("Groq NLU timed out after %.1fs", timeout_seconds)
        return None
    except Exception as exc:
        logger.warning("Groq NLU error: %s", type(exc).__name__)
        return None


async def extract_invoice_from_image(
    image_base64: str,
    mime_type: str = "image/jpeg",
    timeout_seconds: float = 15.0,
) -> Optional[Dict[str, Any]]:
    """Extract structured invoice header & line items from a base64 image via Groq Vision."""
    api_key = get_groq_api_key()
    if not api_key or not image_base64:
        return None

    clean_mime = (mime_type or "image/jpeg").strip().lower()
    if clean_mime not in ("image/jpeg", "image/jpg", "image/png", "image/webp"):
        clean_mime = "image/jpeg"

    payload = {
        "model": VISION_MODEL,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _OCR_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Extract supplier name, invoice number, invoice date, and line items from this invoice."},
                    {"type": "image_url", "image_url": {"url": f"data:{clean_mime};base64,{image_base64}"}},
                ],
            },
        ],
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code == 400 and "response_format" in resp.text:
            payload.pop("response_format", None)
            resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code != 200:
            logger.warning("Groq Vision OCR HTTP %s", resp.status_code)
            return None

        data = resp.json()
        raw_content = data["choices"][0]["message"]["content"]
        parsed = _parse_llm_json(raw_content)
        if not parsed:
            return None

        items = []
        for it in (parsed.get("items") or []):
            if isinstance(it, dict) and it.get("name"):
                raw_name = " ".join(str(it["name"]).split()).strip()
                clean_name = raw_name.title() if raw_name.isupper() and len(raw_name) > 4 else raw_name
                items.append({
                    "name": clean_name,
                    "billed_qty": _safe_float(it.get("billed_qty"), 0.0) or 0.0,
                    "unit": str(it.get("unit") or "piece").strip().lower(),
                    "unit_price": _safe_float(it.get("unit_price"), 0.0) or 0.0,
                })

        if not items and not parsed.get("supplier_name") and not parsed.get("invoice_number"):
            logger.warning("Groq Vision OCR returned empty invoice structure")
            return None

        return {
            "supplier_name": parsed.get("supplier_name") or None,
            "invoice_number": parsed.get("invoice_number") or None,
            "invoice_date": parsed.get("invoice_date") or None,
            "items": items,
        }
    except httpx.TimeoutException:
        logger.warning("Groq Vision OCR timed out after %.1fs", timeout_seconds)
        return None
    except Exception as exc:
        logger.warning("Groq Vision OCR error: %s", type(exc).__name__)
        return None


_FAST_INTENT_SYSTEM_PROMPT = """You extract warehouse delivery receiving intents and entity slots from English, Tamil, or Tanglish speech.
Use "intent": "OUT_OF_SCOPE" for non-delivery chatter (weather, jokes, general questions).
NEVER calculate totals, shortages, or rupee amounts. Return ONLY a strict JSON object with keys:
{
  "intent": "COMPOUND_RECEIVE | RETURN_CLAIM | QUERY_NET_PAYABLE | QUERY_CREDIT_NOTES | QUERY_SUPPLIER_RISK | CONFIRM | CANCEL | OUT_OF_SCOPE",
  "supplier_name": string | null,
  "received_qty": number | null,
  "damaged_qty": number | null,
  "return_qty": number | null,
  "claim_type": "SHORTAGE | EXPIRED_RETURN | DAMAGED_RETURN | null",
  "batch_code": string | null,
  "gross_amount": number | null,
  "is_correction": boolean,
  "needs_clarification": boolean
}"""


async def extract_voice_intent_with_llm(
    transcript: str,
    context: Optional[Dict[str, Any]] = None,
    timeout_seconds: float = 1.5,
) -> Optional[Dict[str, Any]]:
    """Tier 2 fast-LLM structured NLU fallback (strict JSON, temperature=0, 1.5s timeout)."""
    api_key = get_groq_api_key()
    clean = (transcript or "").strip()
    if not api_key or not clean:
        return None

    ctx = context or {}
    payload = {
        "model": FAST_NLU_MODEL,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _FAST_INTENT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps({
                    "transcript": clean,
                    "known_suppliers": ctx.get("known_suppliers", [])[:15],
                    "has_active_draft": bool(ctx.get("has_active_draft")),
                }, ensure_ascii=False),
            },
        ],
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code == 400 and "response_format" in resp.text:
            payload.pop("response_format", None)
            resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code != 200:
            logger.warning("Tier 2 Fast NLU HTTP %s", resp.status_code)
            return None
        data = resp.json()
        raw_content = data["choices"][0]["message"]["content"]
        parsed = _parse_llm_json(raw_content)
        if not isinstance(parsed, dict) or not parsed.get("intent"):
            return None
        return {
            "intent": str(parsed.get("intent") or "").strip().upper(),
            "supplier_name": parsed.get("supplier_name") or None,
            "received_qty": _safe_float(parsed.get("received_qty"), None),
            "damaged_qty": _safe_float(parsed.get("damaged_qty"), None),
            "return_qty": _safe_float(parsed.get("return_qty"), None),
            "claim_type": parsed.get("claim_type") or None,
            "batch_code": parsed.get("batch_code") or None,
            "gross_amount": _safe_float(parsed.get("gross_amount"), None),
            "is_correction": bool(parsed.get("is_correction")),
            "needs_clarification": bool(parsed.get("needs_clarification")),
        }
    except httpx.TimeoutException:
        logger.warning("Tier 2 Fast NLU timed out after %.1fs", timeout_seconds)
        return None
    except Exception as exc:
        logger.warning("Tier 2 Fast NLU error: %s", type(exc).__name__)
        return None


_LABEL_OCR_PROMPT = """You extract product batch and expiry label fields from a warehouse photo in India.
Return ONLY a valid JSON object with these exact keys (use null when not visible):
{"batch_code": string | null, "expiry_date": string | null, "mrp": number | null}"""


async def extract_batch_label_from_image(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    timeout_seconds: float = 12.0,
) -> Dict[str, Any]:
    """Extract { batch_code, expiry_date, mrp } from product/carton label bytes via Groq Vision."""
    empty = {"batch_code": None, "expiry_date": None, "mrp": None}
    api_key = get_groq_api_key()
    if not api_key or not image_bytes:
        return empty

    import base64
    clean_mime = (mime_type or "image/jpeg").strip().lower()
    if clean_mime not in ("image/jpeg", "image/jpg", "image/png", "image/webp"):
        clean_mime = "image/jpeg"
    img_b64 = base64.b64encode(image_bytes).decode("ascii")

    payload = {
        "model": VISION_MODEL,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _LABEL_OCR_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Read batch_code, expiry_date, and mrp from this label."},
                    {"type": "image_url", "image_url": {"url": f"data:{clean_mime};base64,{img_b64}"}},
                ],
            },
        ],
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code == 400 and "response_format" in resp.text:
            payload.pop("response_format", None)
            resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code != 200:
            logger.warning("Groq Vision Label OCR HTTP %s", resp.status_code)
            return empty

        data = resp.json()
        raw_content = data["choices"][0]["message"]["content"]
        parsed = _parse_llm_json(raw_content)
        if not isinstance(parsed, dict):
            return empty

        batch_val = str(parsed.get("batch_code") or "").strip() or None
        exp_val = str(parsed.get("expiry_date") or "").strip() or None
        mrp_val = _safe_float(parsed.get("mrp"), None)
        return {
            "batch_code": batch_val,
            "expiry_date": exp_val,
            "mrp": mrp_val,
        }
    except Exception as exc:
        logger.warning("Groq Vision Label OCR failed: %s", type(exc).__name__)
        return empty
