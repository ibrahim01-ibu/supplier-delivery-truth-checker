"""Shared Entity Extraction, Validation, and Confirmation Helpers
for Voice-Controlled Supplier, Purchase Order, and Invoice Workflows.

Reuses Tamil/Tanglish/English numeral & unit normalization from backend.voice_parser
without altering the goods receiving parser.
"""
import re
from typing import Any, Dict, List, Optional, Tuple

from backend.voice_parser import (
    AFFIRMATIVE_TERMS,
    NEGATIVE_TERMS,
    NEGATED_PHRASES,
    UNIT_MAPPINGS,
    normalize_utterance,
)


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def is_cancellation(text: str) -> bool:
    t = re.sub(r"[.!?,।]+", " ", (text or "").lower()).strip()
    return t in ("cancel", "abort", "stop", "exit", "close", "ரத்து", "நிறுத்து", "வேண்டாம்") or any(
        p in t for p in ("cancel this", "cancel it", "never mind", "ரத்து பண்ணு", "வேண்டாம் விடு")
    )


def is_skip(text: str) -> bool:
    t = re.sub(r"[.!?,।]+", " ", (text or "").lower()).strip()
    return t in ("skip", "none", "no", "na", "n/a", "nil", "இல்லை", "இல்ல", "ஸ்கிப்", "வேண்டாம்")


def is_confirmation(text: str) -> bool:
    t = re.sub(r"[.!?,।]+", " ", (text or "").lower()).strip()
    if not t:
        return False
    for neg in NEGATED_PHRASES:
        if neg in t:
            return False
    tokens = set(t.split())
    if tokens & NEGATIVE_TERMS:
        return False
    if tokens & AFFIRMATIVE_TERMS:
        return True
    return any(p in t for p in ("save it", "save po", "save invoice", "save supplier", "confirm", "பண்றேன்", "சேவ் பண்ணு"))


def is_done_adding(text: str) -> bool:
    t = re.sub(r"[.!?,।]+", " ", (text or "").lower()).strip()
    if t in ("no", "nope", "done", "finish", "finished", "that's all", "thats all", "nothing else", "save", "proceed", "இல்லை", "இல்ல", "போதும்", "முடிஞ்சது"):
        return True
    return any(p in t for p in ("no more", "that is all", "that's it", "save it", "proceed to save", "வேற இல்லை", "போதும் சேவ்"))


def extract_po_number(text: str) -> Optional[str]:
    norm = normalize_utterance(_clean_text(text))
    m = re.search(r"\bpo[-\s#]*([a-z0-9]+)\b", norm, re.IGNORECASE)
    if m:
        return f"PO-{m.group(1).upper()}"
    m_num = re.search(r"\b([0-9]{1,6})\b", norm)
    if m_num:
        return f"PO-{m_num.group(1)}"
    return None


def extract_invoice_number(text: str) -> Optional[str]:
    norm = normalize_utterance(_clean_text(text))
    m = re.search(r"\b(?:inv|invoice)[-\s#]*(?:number|no)?[-\s#]*([a-z0-9]+)\b", norm, re.IGNORECASE)
    if m:
        return f"INV-{m.group(1).upper()}"
    m_num = re.search(r"\b([0-9]{1,6})\b", norm)
    if m_num:
        return f"INV-{m_num.group(1)}"
    return None


def extract_phone_number(text: str) -> Optional[str]:
    if is_skip(text):
        return None
    norm = normalize_utterance(_clean_text(text))
    digits = re.sub(r"\D", "", norm)
    if len(digits) >= 7:
        return digits[:15]
    return None


def extract_gstin(text: str) -> Optional[str]:
    if is_skip(text):
        return None
    compact = re.sub(r"[\s-]+", "", (text or "").upper())
    m = re.search(r"\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", compact)
    if m:
        return m.group(0)
    if 8 <= len(compact) <= 15 and re.match(r"^[A-Z0-9]+$", compact) and any(c.isdigit() for c in compact):
        return compact
    return None


def _normalize_unit(token: str) -> Optional[str]:
    t = (token or "").lower().strip(".,!?")
    return UNIT_MAPPINGS.get(t)


def extract_line_item(text: str) -> Dict[str, Any]:
    """Extract {item_name, qty, unit, unit_price} from natural English/Tamil/Tanglish speech."""
    raw = _clean_text(text)
    norm = normalize_utterance(raw)
    lower = norm.lower()

    # Strip leading filler verbs
    cleaned = re.sub(
        r"^(?:add|create|include|put|i want|please add|சேர்)\s+",
        "",
        lower,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(r"\b(?:add|save)\s*(?:பண்ணு|பண்ணுங்க)\b", "", cleaned, flags=re.IGNORECASE).strip()

    # Extract unit price: "at 2000 rupees per bag", "@ 2000", "price 2000", "2000 rupees"
    unit_price: Optional[float] = None
    price_patterns = [
        r"(?:at|@|price|rate|cost|rupees?|rs\.?|₹|விலை)\s*(?:of|is|:)?\s*₹?\s*(\d+(?:\.\d+)?)\s*(?:rupees?|rs\.?|₹)?(?:\s*(?:per|a|each|/)\s*[a-zA-Z\u0B80-\u0BFF]+)?",
        r"₹\s*(\d+(?:\.\d+)?)",
        r"(\d+(?:\.\d+)?)\s*(?:rupees?|rs\.?|ரூபாய்)\b",
    ]
    remainder = cleaned
    for pat in price_patterns:
        m = re.search(pat, remainder, re.IGNORECASE)
        if m:
            unit_price = float(m.group(1))
            remainder = (remainder[: m.start()] + " " + remainder[m.end() :]).strip()
            break

    # Extract quantity + optional unit: "50 bags of Ponni rice" or "50 kg Tomato"
    qty: Optional[float] = None
    unit: str = "piece"
    unit_words = "|".join(sorted((re.escape(u) for u in UNIT_MAPPINGS.keys()), key=len, reverse=True))
    qty_unit_pat = rf"\b(\d+(?:\.\d+)?)\s*({unit_words})?\b"
    m_qty = re.search(qty_unit_pat, remainder, re.IGNORECASE)
    if m_qty:
        qty = float(m_qty.group(1))
        if m_qty.group(2):
            mapped = _normalize_unit(m_qty.group(2))
            if mapped:
                unit = mapped
        remainder = (remainder[: m_qty.start()] + " " + remainder[m_qty.end() :]).strip()

    # Clean connecting words around item name
    item_name = re.sub(r"\b(?:of|the|a|an|for|per|each|in|on|ஆக)\b", " ", remainder, flags=re.IGNORECASE)
    item_name = re.sub(r"[,.;:!?]+", " ", item_name)
    item_name = re.sub(r"\s+", " ", item_name).strip()

    # Title-case English words while preserving Tamil Unicode
    if item_name:
        item_name = " ".join(w.capitalize() if w.isascii() and w.isalpha() else w for w in item_name.split())

    return {
        "item_name": item_name or None,
        "qty": qty,
        "unit": unit,
        "unit_price": unit_price,
    }


def extract_correction(text: str, items: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Detect item quantity/price corrections or item removals with ambiguity checks."""
    norm = normalize_utterance(_clean_text(text))
    lower = norm.lower()

    is_remove = any(k in lower for k in ("remove", "delete", "drop", "நீக்கு", "எடுத்துடு"))
    is_change = any(k in lower for k in ("change", "update", "modify", "set", "correct", "மாத்து", "change பண்ணு"))

    if not is_remove and not is_change:
        return None

    # Resolve target item index
    target_idx: Optional[int] = None
    matched_indices = [
        idx for idx, it in enumerate(items)
        if it.get("item_name") and it["item_name"].lower() in lower
    ]
    if len(matched_indices) == 1:
        target_idx = matched_indices[0]
    elif len(matched_indices) > 1:
        return {"action": "ambiguous", "message": "Multiple items matched. Please name the exact item to update."}
    elif "last" in lower or "கடைசி" in lower or len(items) == 1:
        target_idx = len(items) - 1 if items else None
    elif len(items) > 1:
        names = ", ".join(it["item_name"] for it in items)
        return {
            "action": "ambiguous",
            "message": f"Which item should I update? You currently have: {names}.",
        }

    if target_idx is None or not items:
        return {"action": "missing", "message": "There are no items yet to modify."}

    if is_remove:
        return {"action": "remove", "index": target_idx}

    is_price = any(k in lower for k in ("price", "rate", "rupees", "rs", "₹", "விலை"))
    m_num = re.search(r"(\d+(?:\.\d+)?)", lower)
    if not m_num:
        return {"action": "clarify", "message": "What new value should I set?"}

    new_val = float(m_num.group(1))
    if new_val <= 0 and not is_price:
        return {"action": "invalid", "message": "Quantity must be greater than zero."}
    if new_val < 0 and is_price:
        return {"action": "invalid", "message": "Unit price cannot be negative."}

    return {
        "action": "update_price" if is_price else "update_qty",
        "index": target_idx,
        "value": new_val,
    }
