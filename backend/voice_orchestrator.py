"""Stateful Voice Orchestrator (Copilot) for Supplier Delivery Truth Checker.

Strict AI-vs-Math Boundary:
- Groq (qwen/qwen3.8-27b) extracts intents, entities, missing fields, and UI actions ONLY.
- Python (backend/reconciliation.py) performs 100% of quantity & rupee arithmetic.
- Sub-5ms fast-path (fast_path_voice_intent) bypasses LLM for simple confirmations and UI actions.
"""
import json
import logging
import re
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import case, func
from sqlalchemy.orm import Session, joinedload

from backend.database import GoodsReceivedNote, GRNItem, InvoiceItem, POItem, PurchaseOrder, Supplier, SupplierInvoice
from backend.llm_extractor import (
    NLU_MODEL,
    _parse_llm_json,
    _post_groq_chat,
    extract_voice_intent_with_llm,
    get_groq_api_key,
    is_groq_configured,
)
from backend.reconciliation import compute_received_quantity, reconcile_line_item, round_currency
from backend.voice_parser import (
    detect_turn_language,
    extract_mid_turn_correction,
    extract_payment_check_query,
    extract_return_claim_metadata,
    extract_spoken_quantities,
    fast_path_voice_intent,
    normalize_utterance,
)

logger = logging.getLogger("sdtc.voice_orchestrator")

COPILOT_SESSIONS: Dict[str, Dict[str, Any]] = {}

_ORCHESTRATOR_SYSTEM_PROMPT = """/no_think
You are the Voice Copilot planner for a warehouse receiving app in Tamil Nadu, India.
Users speak noisy Tamil, Tanglish (Romanized Tamil + English), or Indian English.
Extract the user's intent and entities into strict JSON ONLY. NEVER calculate totals, shortages, or rupee amounts.
Match partial supplier names against the provided known_suppliers list when possible.
Return ONLY a valid JSON object matching this exact schema:
{
  "action": "COMPOUND_RECEIVE | ADD_SUPPLIER | CONFIRM_ACTIVE | ASK_CLARIFICATION | QUERY_SUPPLIER_RISK | OPEN_INVOICE_SCAN | OPEN_EVIDENCE_CAMERA | TRIGGER_WHATSAPP_SHARE | LIST_OPEN_DISPUTES | CANCEL_RESET",
  "user_language": "ta_en | ta | en",
  "supplier_name": null,
  "supplier_phone": null,
  "supplier_city": null,
  "invoice_number": null,
  "item": {
    "name": null,
    "billed_qty": null,
    "unit_price": null,
    "container_count": null,
    "units_per_container": null,
    "loose_units": 0,
    "direct_received_qty": null,
    "damaged_units": 0,
    "unit_label": "piece"
  },
  "missing_fields": [],
  "reply_text": "Short 1-2 sentence response in user language WITHOUT inventing calculated totals."
}"""


def get_or_create_copilot_session(session_id: str) -> Dict[str, Any]:
    if session_id not in COPILOT_SESSIONS:
        COPILOT_SESSIONS[session_id] = {
            "session_id": session_id,
            "history": [],
            "active_supplier_id": None,
            "active_supplier_name": None,
            "active_invoice_id": None,
            "active_invoice_number": None,
            "active_grn_id": None,
            "pending_draft": {},
            "reconciled_preview": None,
            "lang_mode": "en",
            "anomaly_confirmed_qty": None,
            "draft_generation": 0,
        }
    return COPILOT_SESSIONS[session_id]


def _append_history(sess: Dict[str, Any], role: str, text: str) -> None:
    if not text:
        return
    sess["history"].append({"role": role, "text": text})
    if len(sess["history"]) > 12:
        sess["history"] = sess["history"][-12:]


def _resolve_supplier(db: Session, supplier_name: Optional[str], create_if_missing: bool = False) -> Optional[Supplier]:
    clean = (supplier_name or "").strip()
    if not clean:
        return None
    all_sups = db.query(Supplier).all()
    low = clean.lower()
    for s in all_sups:
        if s.name.lower() == low:
            return s
    for s in all_sups:
        if low in s.name.lower() or s.name.lower() in low:
            return s
    tokens = {t for t in re.split(r"\W+", low) if len(t) >= 3}
    best = None
    best_score = 0
    for s in all_sups:
        s_tokens = {t for t in re.split(r"\W+", s.name.lower()) if len(t) >= 3}
        score = len(tokens & s_tokens)
        if score > best_score:
            best_score = score
            best = s
    if best is not None and best_score > 0:
        return best
    if create_if_missing:
        new_sup = Supplier(id=str(uuid.uuid4()), name=clean)
        db.add(new_sup)
        db.commit()
        db.refresh(new_sup)
        return new_sup
    return None


def _get_supplier_summary_data(db: Session, supp: Supplier) -> Dict[str, Any]:
    row = db.query(
        func.count(GoodsReceivedNote.id).label("total_deliveries"),
        func.coalesce(func.sum(case((GoodsReceivedNote.total_discrepancy_value > 0, 1), else_=0)), 0).label("discrepancy_count"),
        func.coalesce(func.sum(GoodsReceivedNote.total_discrepancy_value), 0.0).label("total_disputed_value"),
        func.coalesce(func.sum(case((GoodsReceivedNote.dispute_status == "OPEN", 1), else_=0)), 0).label("open_claims_count"),
        func.coalesce(func.sum(case((GoodsReceivedNote.dispute_status == "RESOLVED", 1), else_=0)), 0).label("resolved_claims_count"),
    ).filter(GoodsReceivedNote.supplier_id == supp.id).one()
    pending_cn = compute_credit_notes_summary(db, supplier_id=supp.id)
    return {
        "supplier_id": supp.id,
        "supplier_name": supp.name,
        "total_deliveries": int(row.total_deliveries or 0),
        "discrepancy_count": int(row.discrepancy_count or 0),
        "total_disputed_value": round_currency(row.total_disputed_value or 0.0),
        "pending_credit_notes_inr": pending_cn["total_pending_inr"],
        "open_claims_count": int(row.open_claims_count or 0),
        "resolved_claims_count": int(row.resolved_claims_count or 0),
    }


def inject_scanned_invoice_into_copilot(session_id: str, db: Session, scanned: Dict[str, Any]) -> Dict[str, Any]:
    """Inject a camera-scanned invoice into the Copilot session context and draft."""
    sess = get_or_create_copilot_session(session_id)
    supp_name = scanned.get("supplier_name") or "Unknown Supplier"
    supp = _resolve_supplier(db, supp_name, create_if_missing=True)
    if supp:
        sess["active_supplier_id"] = supp.id
        sess["active_supplier_name"] = supp.name

    inv_num = scanned.get("invoice_number") or f"INV-{datetime.utcnow().strftime('%H%M%S')}"
    sess["active_invoice_number"] = inv_num
    items = scanned.get("items") or []
    first = items[0] if items else {}
    item_name = first.get("name") or "Goods"
    billed_qty = float(first.get("billed_qty") or 0.0)
    unit_price = float(first.get("unit_price") or 0.0)
    unit_label = first.get("unit") or "piece"

    sess["reconciled_preview"] = None
    sess["draft_generation"] = sess.get("draft_generation", 0) + 1
    sess["pending_draft"] = {
        "supplier_name": supp.name if supp else supp_name,
        "invoice_number": inv_num,
        "item": {
            "name": item_name,
            "billed_qty": billed_qty if billed_qty > 0 else None,
            "unit_price": unit_price if unit_price > 0 else None,
            "container_count": None,
            "units_per_container": None,
            "loose_units": 0,
            "direct_received_qty": None,
            "damaged_units": 0,
            "unit_label": unit_label,
        },
    }
    reply = f"{supp.name if supp else supp_name} bill {inv_num} loaded — {item_name} {billed_qty:g} {unit_label}. Evlo vandhirukku sollunga?"
    _append_history(sess, "assistant", reply)
    return {
        "session_id": session_id,
        "transcript": f"Scanned {inv_num}",
        "action": "OPEN_INVOICE_SCAN",
        "reply_text": reply,
        "ui_command": "none",
        "card_data": {"invoice": scanned, "draft": sess["pending_draft"]},
        "auto_rearm_mic": True,
        "timing_ms": {"asr_ms": 0.0, "nlu_ms": 0.0, "total_ms": 0.0, "path": "fast_deterministic"},
    }


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _phonetic_normalize(text: str) -> str:
    """Normalize Indian English / Tamil phonetic spelling variations for supplier matching."""
    s = re.sub(r"[^a-z0-9]", "", (text or "").lower())
    if not s:
        return ""
    s = s.replace("sh", "s").replace("ph", "f").replace("ee", "i").replace("oo", "u")
    s = s.replace("aa", "a").replace("ii", "i").replace("uu", "u")
    s = s.replace("g", "k").replace("d", "t").replace("b", "p").replace("w", "v")
    return re.sub(r"(.)\1+", r"\1", s)


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a):
        curr = [i + 1]
        for j, cb in enumerate(b):
            curr.append(min(prev[j + 1] + 1, curr[j] + 1, prev[j] + (0 if ca == cb else 1)))
        prev = curr
    return prev[-1]


def _match_supplier_from_transcript(
    transcript: str,
    known_suppliers: List[Dict[str, str]],
) -> tuple[Optional[Dict[str, str]], List[Dict[str, str]]]:
    """Exact full-name -> partial token -> Indian phonetic + bounded edit-distance supplier match."""
    low = (transcript or "").lower().strip()
    if not low:
        return None, []
    exact = [s for s in known_suppliers if s.get("name") and s["name"].lower() in low]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        exact.sort(key=lambda s: len(s["name"]), reverse=True)
        if len(exact[0]["name"]) > len(exact[1]["name"]):
            return exact[0], []
        return None, exact

    partials: List[Dict[str, str]] = []
    for s in known_suppliers:
        s_low = (s.get("name") or "").lower()
        if any(tok in low for tok in re.split(r"\W+", s_low) if len(tok) >= 4):
            partials.append(s)
    if len(partials) == 1:
        return partials[0], []
    if len(partials) > 1:
        return None, partials

    q_tokens = [_phonetic_normalize(t) for t in re.split(r"\W+", low) if len(t) >= 4]
    if not q_tokens:
        return None, []
    best_dist = 3
    best_matches: List[Dict[str, str]] = []
    for s in known_suppliers:
        s_tokens = [_phonetic_normalize(t) for t in re.split(r"\W+", (s.get("name") or "")) if len(t) >= 4]
        min_d = 99
        for qt in q_tokens:
            for st in s_tokens:
                if qt == st:
                    min_d = 0
                    break
                d = _levenshtein(qt, st)
                if d < min_d:
                    min_d = d
            if min_d == 0:
                break
        if min_d <= 2:
            if min_d < best_dist:
                best_dist = min_d
                best_matches = [s]
            elif min_d == best_dist:
                best_matches.append(s)
    if len(best_matches) == 1:
        return best_matches[0], []
    if len(best_matches) > 1:
        return None, best_matches
    return None, []


def _deterministic_fallback_plan(transcript: str, sess: Dict[str, Any], known_suppliers: List[Dict[str, str]]) -> Dict[str, Any]:
    """Deterministic fallback planner when GROQ_API_KEY is unset or Groq fails."""
    low = (transcript or "").lower().strip()
    matched_obj, ambiguous_sups = _match_supplier_from_transcript(transcript, known_suppliers)
    matched_sup = matched_obj["name"] if matched_obj else None

    pay_q = extract_payment_check_query(transcript)
    if pay_q:
        if ambiguous_sups:
            names = " or ".join(s["name"] for s in ambiguous_sups[:3])
            return {
                "action": "ASK_CLARIFICATION",
                "user_language": "ta_en",
                "supplier_name": None,
                "item": {},
                "reply_text": f"Which supplier do you mean: {names}?",
            }
        if pay_q.get("ambiguous_amounts"):
            return {
                "action": "ASK_CLARIFICATION",
                "user_language": "ta_en",
                "supplier_name": matched_sup,
                "item": {},
                "reply_text": "Multiple bill amounts heard — please state the single gross bill amount.",
            }
        return {
            "action": "QUERY_NET_PAYABLE",
            "user_language": "ta_en",
            "supplier_name": matched_sup,
            "supplier_id": matched_obj["id"] if matched_obj else None,
            "gross_amount": pay_q["gross_amount"],
            "item": {},
            "reply_text": "",
        }

    if any(k in low for k in ("credit note", "credit notes")):
        return {"action": "QUERY_CREDIT_NOTES", "user_language": "ta_en", "supplier_name": matched_sup, "ambiguous_suppliers": [s["name"] for s in ambiguous_sups], "item": {}, "reply_text": ""}

    if any(k in low for k in ("risk", "pending", "loss", "dispute", "claim", "evlo", "history", "scorecard")):
        if any(k in low for k in ("all", "open disputes", "list")) and not matched_sup:
            return {"action": "LIST_OPEN_DISPUTES", "user_language": "ta_en", "supplier_name": None, "item": {}, "reply_text": ""}
        return {"action": "QUERY_SUPPLIER_RISK", "user_language": "ta_en", "supplier_name": matched_sup, "ambiguous_suppliers": [s["name"] for s in ambiguous_sups], "item": {}, "reply_text": ""}

    if any(k in low for k in ("add supplier", "new supplier", "pudhu supplier")):
        phone_m = re.search(r"\b\d{10}\b", transcript)
        return {
            "action": "ADD_SUPPLIER",
            "user_language": "ta_en",
            "supplier_name": matched_sup or transcript.split(",")[0].strip(),
            "supplier_phone": phone_m.group(0) if phone_m else None,
            "item": {},
            "reply_text": "",
        }

    ext = extract_spoken_quantities(transcript)
    norm_low = (ext.get("normalized_text") or normalize_utterance(transcript) or transcript).lower()
    c_m = re.search(r"(\d+)\s*(?:petti|petty|peti|box|boxes|carton|cartons|crate|crates|பெட்டி|பெட்டிகள்)", norm_low)
    u_m = re.search(r"(\d+)\s*(?:(?:piece|pieces|pcs|pc|பீஸ்|எண்ணிக்கை)(?:\s*(?:each|per|ஈச்))?|each\b|per\s*(?:box|petti|carton))", norm_low)
    l_m = re.search(r"(\d+)\s*(?:loose|லூஸ்)", norm_low)
    b_m = re.search(r"(\d+)\s*(?:[a-z\s]{1,25})?\bbill\b", norm_low)
    d_m = re.search(r"(\d+)\s*(?:are\s+)?(?:damaged|damage|broken|cracked|spoiled|டேமேஜ்|சேதம்)", norm_low)
    p_m = re.search(r"(?:price|rate|rs\.?|₹)\s*(?:is|to|as|=)?\s*(\d+(?:\.\d+)?)", norm_low)

    c_cnt = int(c_m.group(1)) if c_m else None
    u_per = int(u_m.group(1)) if u_m else None
    damaged_val = int(ext.get("damaged_qty") or (int(d_m.group(1)) if d_m else 0))

    return {
        "action": "COMPOUND_RECEIVE",
        "user_language": "ta_en",
        "supplier_name": matched_sup,
        "ambiguous_suppliers": [s["name"] for s in ambiguous_sups],
        "item": {
            "name": None,
            "billed_qty": float(b_m.group(1)) if b_m else None,
            "unit_price": float(p_m.group(1)) if p_m else None,
            "container_count": c_cnt,
            "units_per_container": u_per,
            "loose_units": int(l_m.group(1)) if l_m else 0,
            "direct_received_qty": ext.get("received_qty") if not c_cnt else None,
            "damaged_units": damaged_val,
            "unit_label": ext.get("unit") or "piece",
        },
        "missing_fields": [],
        "reply_text": "",
    }


async def _call_groq_orchestrator(
    transcript: str,
    sess: Dict[str, Any],
    known_suppliers: List[Dict[str, str]],
    ui_context: Optional[Dict[str, Any]] = None,
    timeout_seconds: float = 2.5,
) -> Optional[Dict[str, Any]]:
    api_key = get_groq_api_key()
    if not api_key or not transcript.strip():
        return None

    compact_ctx = {
        "known_suppliers": known_suppliers[:15],
        "active_supplier": sess.get("active_supplier_name"),
        "active_invoice": sess.get("active_invoice_number"),
        "pending_draft": sess.get("pending_draft") or {},
        "recent_history": sess.get("history", [])[-6:],
        "ui_context": ui_context or {},
    }
    payload = {
        "model": NLU_MODEL,
        "temperature": 0.0,
        "max_tokens": 320,
        "reasoning_effort": "none",
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _ORCHESTRATOR_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"/no_think\nContext: {json.dumps(compact_ctx, ensure_ascii=False)}\nUtterance: {transcript.strip()}",
            },
        ],
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code == 400 and "reasoning_effort" in resp.text:
            payload.pop("reasoning_effort", None)
            resp = await _post_groq_chat(headers, payload, timeout_seconds)
        if resp.status_code != 200:
            logger.warning("Groq orchestrator HTTP %s", resp.status_code)
            return None
        data = resp.json()
        raw_content = data["choices"][0]["message"]["content"]
        return _parse_llm_json(raw_content)
    except Exception as exc:
        logger.warning("Groq orchestrator error: %s", type(exc).__name__)
        return None


def compute_credit_notes_summary(
    db: Session,
    supplier_query: Optional[str] = None,
    supplier_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically aggregate open / unacknowledged credit note claims with aging days."""
    q = (
        db.query(GoodsReceivedNote)
        .options(joinedload(GoodsReceivedNote.supplier))
        .filter(GoodsReceivedNote.total_discrepancy_value > 0)
    )
    if supplier_id:
        q = q.filter(GoodsReceivedNote.supplier_id == supplier_id)
    grns = q.order_by(GoodsReceivedNote.received_date.desc()).all()
    sup_filter = (supplier_query or "").strip().lower()
    now = datetime.utcnow()
    items: List[Dict[str, Any]] = []
    for g in grns:
        dispute_st = (g.dispute_status or "OPEN").upper()
        ack_st = (g.supplier_ack_status or "PENDING").upper()
        if dispute_st == "SETTLED" or getattr(g, "settled_at", None) is not None:
            continue
        if dispute_st != "OPEN" and ack_st not in ("PENDING", "CONTESTED"):
            continue
        sup_name = g.supplier.name if g.supplier else "N/A"
        if sup_filter and sup_filter not in sup_name.lower():
            tokens = [t for t in sup_filter.split() if len(t) >= 4]
            if not any(t in sup_name.lower() for t in tokens):
                continue
        days_pending = max(0, (now - g.received_date).days) if g.received_date else 0
        items.append({
            "grn_id": g.id,
            "grn_number": g.grn_number,
            "supplier_id": g.supplier_id,
            "supplier_name": sup_name,
            "claim_type": (g.claim_type or "SHORTAGE").upper(),
            "batch_code": g.batch_code,
            "expiry_date": g.expiry_date,
            "disputed_amount": round_currency(float(g.total_discrepancy_value or 0.0)),
            "dispute_status": dispute_st,
            "supplier_ack_status": ack_st,
            "days_pending": days_pending,
            "reminder_count": int(g.reminder_count or 0),
            "last_reminded_at": g.last_reminded_at.isoformat() if g.last_reminded_at else None,
            "verify_url": f"/verify/{g.id}",
        })

    total_pending = round_currency(sum(it["disputed_amount"] for it in items))
    oldest_days = max((it["days_pending"] for it in items), default=0)
    return {
        "total_pending_inr": total_pending,
        "pending_count": len(items),
        "oldest_pending_days": oldest_days,
        "items": items,
    }


def _lookup_supplier_unit_price(db: Session, supp: Optional[Supplier]) -> float:
    """Find latest known unit price for a supplier when logs omit explicit price."""
    if not supp:
        return 0.0
    po_item = (
        db.query(POItem)
        .join(PurchaseOrder, POItem.po_id == PurchaseOrder.id)
        .filter(PurchaseOrder.supplier_id == supp.id, POItem.unit_price > 0)
        .order_by(PurchaseOrder.created_at.desc())
        .first()
    )
    if po_item:
        return float(po_item.unit_price or 0.0)
    inv_item = (
        db.query(InvoiceItem)
        .join(SupplierInvoice, InvoiceItem.invoice_id == SupplierInvoice.id)
        .filter(SupplierInvoice.supplier_id == supp.id, InvoiceItem.unit_price > 0)
        .order_by(SupplierInvoice.created_at.desc())
        .first()
    )
    if inv_item:
        return float(inv_item.unit_price or 0.0)
    return 0.0


def _persist_active_preview(db: Session, sess: Dict[str, Any]) -> Dict[str, Any]:
    preview = sess.get("reconciled_preview")
    if not preview:
        return {"saved": False}

    supp = _resolve_supplier(db, preview.get("supplier_name"), create_if_missing=True)
    grn_num = f"GRN-{datetime.utcnow().strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"
    discrepancy_val = float(preview.get("discrepancy_cost") or 0.0)
    claim_type = (preview.get("claim_type") or "SHORTAGE").upper()
    is_return = claim_type in ("EXPIRED_RETURN", "DAMAGED_RETURN")
    dispute_status = "OPEN" if (discrepancy_val > 0 or is_return) else "NONE"
    status = "ACCEPTED_WITH_DISCREPANCY" if (discrepancy_val > 0 or is_return) else "ACCEPTED"

    grn = GoodsReceivedNote(
        id=str(uuid.uuid4()),
        grn_number=grn_num,
        po_id=None,
        invoice_id=sess.get("active_invoice_id"),
        supplier_id=supp.id,
        receiver_name="Voice Copilot",
        status=status,
        dispute_status=dispute_status,
        total_accepted_value=float(preview.get("accepted_value") or 0.0),
        total_discrepancy_value=discrepancy_val,
        claim_type=claim_type,
        batch_code=preview.get("batch_code"),
        expiry_date=preview.get("expiry_date"),
        reminder_count=0,
    )
    grn.items = [
        GRNItem(
            id=str(uuid.uuid4()),
            grn_id=grn.id,
            item_name=preview["item_name"],
            po_qty=float(preview.get("billed_qty") or 0.0),
            invoiced_qty=float(preview.get("billed_qty") or 0.0),
            received_qty=float(preview.get("received_qty") or 0.0),
            damaged_qty=float(preview.get("damaged_qty") or 0.0),
            missing_qty=float(preview.get("missing_qty") or 0.0),
            accepted_qty=float(preview.get("accepted_qty") or 0.0),
            unit=preview.get("unit_label") or "piece",
            unit_price=float(preview.get("unit_price") or 0.0),
            discrepancy_type=preview.get("discrepancy_type") or "NONE",
            discrepancy_cost=discrepancy_val,
            remarks=preview.get("remarks") or "",
        )
    ]
    db.add(grn)
    db.commit()
    db.refresh(grn)

    sess["active_grn_id"] = grn.id
    sess["pending_draft"] = {}
    sess["reconciled_preview"] = None
    sess["draft_generation"] = sess.get("draft_generation", 0) + 1

    return {
        "saved": True,
        "grn_id": grn.id,
        "grn_number": grn.grn_number,
        "invoice_number": preview.get("invoice_number") or grn.grn_number,
        "supplier_id": supp.id,
        "supplier_name": supp.name,
        "status": grn.status,
        "dispute_status": grn.dispute_status,
        "total_accepted_value": grn.total_accepted_value,
        "total_discrepancy_value": grn.total_discrepancy_value,
        "received_qty": preview.get("received_qty"),
        "missing_qty": preview.get("missing_qty"),
        "damaged_qty": preview.get("damaged_qty"),
        "shortage_summary": preview.get("remarks") or "",
        "verify_url": f"/verify/{grn.id}",
        "claim_type": grn.claim_type,
        "batch_code": grn.batch_code,
        "expiry_date": grn.expiry_date,
        "item_name": preview["item_name"],
    }


def _draft_recovery_reply(sess: Dict[str, Any], is_en: bool) -> str:
    """Return a guided recovery prompt: only offer 'confirm' when a saveable reconciled_preview exists."""
    if sess.get("reconciled_preview"):
        return (
            "I only handle delivery checks and credit notes. Say 'confirm' to save the current draft, or tell me what to change."
            if is_en
            else "Naan delivery check matrum credit note mattum dhaan handle pannuven. Current draft save panna 'confirm' sollunga, illa maathanumna sollunga."
        )
    if sess.get("pending_draft"):
        return (
            "I only handle delivery checks and credit notes. Please tell me the received quantity for this delivery."
            if is_en
            else "Naan delivery check matrum credit note mattum dhaan handle pannuven. Intha delivery-oda received quantity sollunga."
        )
    return (
        "I handle delivery counts, returns, and supplier credit notes. Try saying '8 boxes, 12 each, 2 damaged'."
        if is_en
        else "Naan delivery count, return, credit note check pannuven. '8 petti, 12 piece, 2 damage' nu sollunga."
    )


def _map_nlu_path(raw_path: Optional[str]) -> str:
    """Collapse the internal planner path into the two-tier label shown to mentors."""
    path = (raw_path or "").strip().lower()
    if "groq" in path or "llm" in path:
        return "tier2_llm_fallback"
    return "deterministic"


async def process_copilot_turn(
    db: Session,
    session_id: str,
    transcript: str,
    ui_context: Optional[Dict[str, Any]] = None,
    asr_ms: float = 0.0,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Public turn entrypoint: runs the planner, then attaches mentor trace fields."""
    result = await _process_copilot_turn_impl(
        db=db,
        session_id=session_id,
        transcript=transcript,
        ui_context=ui_context,
        asr_ms=asr_ms,
        dry_run=dry_run,
    )
    if isinstance(result, dict):
        _attach_voice_trace(result, session_id)
    return result


def _attach_voice_trace(result: Dict[str, Any], session_id: str) -> None:
    """Expose nlu_path / lang_mode / draft_generation (+ turn trace) on every turn."""
    timing = result.get("timing_ms") if isinstance(result.get("timing_ms"), dict) else {}
    result["nlu_path"] = _map_nlu_path(timing.get("path"))

    sess = COPILOT_SESSIONS.get(session_id) if isinstance(session_id, str) else None
    if not result.get("lang_mode"):
        result["lang_mode"] = (sess or {}).get("lang_mode") or "en"
    if result.get("draft_generation") is None:
        result["draft_generation"] = int((sess or {}).get("draft_generation", 0) or 0)
    result.setdefault("turn_id", uuid.uuid4().hex[:12])
    result.setdefault("asr_tier", result.get("asr_provider_used") or "text")
    result["financial_math"] = "python_deterministic"


async def _process_copilot_turn_impl(
    db: Session,
    session_id: str,
    transcript: str,
    ui_context: Optional[Dict[str, Any]] = None,
    asr_ms: float = 0.0,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Execute one Stateful Voice Copilot turn with strict AI-vs-Math separation."""
    t0 = time.perf_counter()
    clean_text = (transcript or "").strip()

    if dry_run:
        ephemeral_sess: Dict[str, Any] = {
            "session_id": session_id,
            "history": [],
            "active_supplier_id": None,
            "active_supplier_name": "Sample Supplier",
            "active_invoice_id": None,
            "active_invoice_number": None,
            "active_grn_id": None,
            "pending_draft": {},
            "reconciled_preview": None,
            "lang_mode": "en",
            "anomaly_confirmed_qty": None,
            "draft_generation": 0,
        }
        t_nlu0 = time.perf_counter()
        # Deterministic fast-path first on dry_run=True to cut onboarding latency
        fb_plan = _deterministic_fallback_plan(clean_text, ephemeral_sess, [])
        fb_item = fb_plan.get("item") if isinstance(fb_plan.get("item"), dict) else {}
        fb_c = _safe_int(fb_item.get("container_count"), 0) or 0
        fb_u = _safe_int(fb_item.get("units_per_container"), 0) or 0
        fb_direct = _safe_float(fb_item.get("direct_received_qty"))
        has_det_qty = (fb_c > 0 and fb_u > 0) or (fb_c == 0 and fb_direct is not None and fb_direct > 0)

        if has_det_qty:
            plan = fb_plan
            path = "fast_deterministic"
        else:
            plan = None
            path = "groq_orchestrator"
            if is_groq_configured():
                plan = await _call_groq_orchestrator(clean_text, ephemeral_sess, [], ui_context=ui_context)
            if not plan:
                plan = fb_plan
                path = "fast_deterministic"
        nlu_ms = round((time.perf_counter() - t_nlu0) * 1000.0, 2)

        item = plan.get("item") if isinstance(plan.get("item"), dict) else {}
        c_cnt = _safe_int(item.get("container_count"), 0) or 0
        u_per = _safe_int(item.get("units_per_container"), 0) or 0
        loose = _safe_int(item.get("loose_units"), 0) or 0
        direct_qty = _safe_float(item.get("direct_received_qty"))
        damaged = _safe_int(item.get("damaged_units"), 0) or 0
        unit_label = str(item.get("unit_label") or "piece").strip().lower()

        math_res = compute_received_quantity(
            container_count=c_cnt,
            units_per_container=u_per,
            loose_units=loose,
            direct_received_qty=direct_qty,
        )
        rec = reconcile_line_item(
            item_name="Copper Wire",
            unit=unit_label,
            po_qty=100.0,
            invoiced_qty=100.0,
            received_qty=math_res["received_qty"],
            damaged_qty=float(damaged),
            po_unit_price=120.0,
            invoiced_unit_price=120.0,
        )
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "dry_run": True,
            "transcript": clean_text,
            "action": "DRY_RUN_CALIBRATION",
            "reply_text": (
                f"Copper Wire: {math_res['formula']} received, "
                f"{rec.missing_qty:g} short, {rec.damaged_qty:g} damaged. "
                f"Disputed ₹{rec.total_discrepancy_cost:,.0f}."
            ),
            "ui_command": "show_reconciliation_card",
            "card_data": {
                "item_name": "Copper Wire",
                "billed_qty": 100.0,
                "unit_price": 120.0,
                "unit_label": unit_label,
                "formula": math_res["formula"],
                "received_qty": rec.received_qty,
                "missing_qty": rec.missing_qty,
                "damaged_qty": rec.damaged_qty,
                "accepted_qty": rec.accepted_qty,
                "disputed_value": rec.total_discrepancy_cost,
                "discrepancy_cost": rec.total_discrepancy_cost,
                "heard_transcript": clean_text,
            },
            "auto_rearm_mic": False,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    sess = get_or_create_copilot_session(session_id)
    lang_mode = detect_turn_language(clean_text, previous_lang=sess.get("lang_mode") or "en")
    sess["lang_mode"] = lang_mode
    is_en = lang_mode == "en"
    _append_history(sess, "user", clean_text)

    if re.search(r"^\s*(?:please\s+)?(?:speak in english|english please|english-la pesu|talk in english|switch to english|speak in tamil|tamil-la pesu|tamil please|switch to tamil)\s*[.!?]*\s*$", clean_text, re.IGNORECASE):
        reply = (
            "Switched to English. Tell me the delivery count or supplier name."
            if is_en
            else "Sari, Tamil-la pesalam. Delivery count illa supplier name sollunga."
        )
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "lang_mode": lang_mode,
            "action": "LANGUAGE_SWITCH",
            "reply_text": reply,
            "ui_command": "none",
            "card_data": {"lang_mode": lang_mode},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": 0.5, "total_ms": total_ms, "path": "fast_deterministic"},
        }

    # 1. Sub-5ms deterministic fast-path
    fp = fast_path_voice_intent(clean_text)
    if fp:
        fp_intent = fp["intent"]
        nlu_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if fp_intent == "confirm":
            if sess.get("reconciled_preview"):
                prev = sess["reconciled_preview"]
                if float(prev.get("damaged_qty") or 0) > float(prev.get("received_qty") or 0):
                    reply = (
                        f"Damaged count ({int(prev['damaged_qty'])}) is higher than received count ({int(prev['received_qty'])}). Please correct the numbers."
                        if is_en
                        else f"Damaged count ({int(prev['damaged_qty'])}) received count ({int(prev['received_qty'])})-ai vida adhigam. Sariyaana count sollunga."
                    )
                    _append_history(sess, "assistant", reply)
                    total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
                    return {
                        "session_id": session_id,
                        "transcript": clean_text,
                        "lang_mode": lang_mode,
                        "action": "ASK_CLARIFICATION",
                        "reply_text": reply,
                        "ui_command": "none",
                        "card_data": {"anomaly": "damaged_exceeds_received"},
                        "auto_rearm_mic": True,
                        "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": "fast_deterministic"},
                    }
                saved = _persist_active_preview(db, sess)
                if saved.get("saved"):
                    reply = (
                        "Saved. Should I take an evidence photo or share on WhatsApp?"
                        if is_en
                        else "Saved! Damaged goods photo edukkava, illa WhatsApp anuppava?"
                    )
                else:
                    reply = "Nothing pending to confirm." if is_en else "Confirm panna ethuvum pending illa."
                _append_history(sess, "assistant", reply)
                total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "session_id": session_id,
                    "transcript": clean_text,
                    "lang_mode": lang_mode,
                    "action": "CONFIRM_ACTIVE",
                    "reply_text": reply,
                    "ui_command": "show_evidence_share_card" if saved.get("saved") else "none",
                    "card_data": saved,
                    "auto_rearm_mic": True,
                    "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": "fast_deterministic"},
                }
            if sess.get("pending_draft"):
                reply = (
                    "Please tell me the received quantity for this delivery before confirming."
                    if is_en
                    else "Confirm panradhukku munnadi intha delivery-oda received quantity sollunga."
                )
                _append_history(sess, "assistant", reply)
                total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "session_id": session_id,
                    "transcript": clean_text,
                    "lang_mode": lang_mode,
                    "action": "ASK_CLARIFICATION",
                    "reply_text": reply,
                    "ui_command": "none",
                    "card_data": {"pending_draft": sess["pending_draft"], "missing_fields": ["received_qty"]},
                    "auto_rearm_mic": True,
                    "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": "fast_deterministic"},
                }
        if fp_intent == "cancel":
            sess["pending_draft"] = {}
            sess["reconciled_preview"] = None
            sess["draft_generation"] = sess.get("draft_generation", 0) + 1
            reply = "Cancelled. Ready for your next delivery." if is_en else "Cancelled. Sollunga, next delivery enna?"
            _append_history(sess, "assistant", reply)
            total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
            return {
                "session_id": session_id,
                "transcript": clean_text,
                "lang_mode": lang_mode,
                "action": "CANCEL_RESET",
                "reply_text": reply,
                "ui_command": "none",
                "card_data": {},
                "auto_rearm_mic": True,
                "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": "fast_deterministic"},
            }
        ui_map = {
            "take_photo": ("OPEN_EVIDENCE_CAMERA", "open_evidence_camera", "Opening camera for evidence photo."),
            "scan_invoice": ("OPEN_INVOICE_SCAN", "open_invoice_scan", "Opening camera to scan paper invoice."),
            "send_whatsapp": ("TRIGGER_WHATSAPP_SHARE", "trigger_whatsapp_share", "Opening WhatsApp to share discrepancy report."),
        }
        if fp_intent in ui_map:
            act, uicmd, reply = ui_map[fp_intent]
            _append_history(sess, "assistant", reply)
            total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
            return {
                "session_id": session_id,
                "transcript": clean_text,
                "action": act,
                "reply_text": reply,
                "ui_command": uicmd,
                "card_data": {},
                "auto_rearm_mic": True,
                "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": "fast_deterministic"},
            }

    # 1b. Mid-turn correction fast-path when a draft already exists
    corr = extract_mid_turn_correction(clean_text)
    has_active_draft = bool((sess.get("pending_draft") or {}).get("item"))
    if corr and has_active_draft:
        draft_ref = dict(sess.get("pending_draft") or {})
        item_ref = dict(draft_ref.get("item") or {})
        item_ref[corr["field"]] = corr["value"]
        draft_ref["item"] = item_ref
        sess["pending_draft"] = draft_ref
        plan = {
            "action": "COMPOUND_RECEIVE",
            "user_language": lang_mode,
            "supplier_name": draft_ref.get("supplier_name"),
            "invoice_number": draft_ref.get("invoice_number"),
            "item": item_ref,
            "missing_fields": [],
            "reply_text": "",
        }
        path = "fast_deterministic"
        known_suppliers = [{"id": s.id, "name": s.name} for s in db.query(Supplier).all()]
        claim_meta = extract_return_claim_metadata(clean_text)
        nlu_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    else:
        known_suppliers = [{"id": s.id, "name": s.name} for s in db.query(Supplier).all()]
        claim_meta = extract_return_claim_metadata(clean_text)

        t_nlu0 = time.perf_counter()
        plan = None
        path = "groq_orchestrator"
        if "credit note" in clean_text.lower() or extract_payment_check_query(clean_text):
            plan = _deterministic_fallback_plan(clean_text, sess, known_suppliers)
            path = "fast_deterministic"
        det_fb = _deterministic_fallback_plan(clean_text, sess, known_suppliers)
        det_item = det_fb.get("item") or {}
        det_has_qty = bool(
            det_item.get("direct_received_qty")
            or det_item.get("container_count")
            or det_item.get("units_per_container")
            or det_item.get("damaged_units")
        )
        draft_item_ready = bool((sess.get("pending_draft") or {}).get("item_name"))
        if not plan and draft_item_ready and det_item.get("container_count") and det_item.get("units_per_container"):
            plan = det_fb
            path = "fast_deterministic"
        if not plan and is_groq_configured():
            plan = await _call_groq_orchestrator(clean_text, sess, known_suppliers, ui_context=ui_context)
        if not plan and not det_has_qty and not det_fb.get("supplier_name") and is_groq_configured():
            llm_slots = await extract_voice_intent_with_llm(
                clean_text,
                context={"known_suppliers": [s["name"] for s in known_suppliers], "has_active_draft": has_active_draft},
                timeout_seconds=1.5,
            )
            if llm_slots:
                intent_up = llm_slots.get("intent") or "OUT_OF_SCOPE"
                if intent_up == "OUT_OF_SCOPE" or llm_slots.get("needs_clarification"):
                    reply = _draft_recovery_reply(sess, is_en)
                    _append_history(sess, "assistant", reply)
                    total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
                    return {
                        "session_id": session_id,
                        "transcript": clean_text,
                        "lang_mode": lang_mode,
                        "action": "ASK_CLARIFICATION",
                        "reply_text": reply,
                        "ui_command": "none",
                        "card_data": {"out_of_scope": intent_up == "OUT_OF_SCOPE"},
                        "auto_rearm_mic": True,
                        "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": round((time.perf_counter() - t_nlu0) * 1000.0, 2), "total_ms": total_ms, "path": "tier2_fast_nlu"},
                    }
                if intent_up == "CONFIRM" and sess.get("reconciled_preview"):
                    plan = {"action": "CONFIRM_ACTIVE", "user_language": lang_mode, "item": {}}
                elif intent_up == "CANCEL":
                    plan = {"action": "CANCEL_RESET", "user_language": lang_mode, "item": {}}
                elif intent_up == "QUERY_CREDIT_NOTES":
                    plan = {"action": "QUERY_CREDIT_NOTES", "user_language": lang_mode, "supplier_name": llm_slots.get("supplier_name"), "item": {}}
                elif intent_up == "QUERY_SUPPLIER_RISK":
                    plan = {"action": "QUERY_SUPPLIER_RISK", "user_language": lang_mode, "supplier_name": llm_slots.get("supplier_name"), "item": {}}
                else:
                    qty_val = llm_slots.get("return_qty") if llm_slots.get("return_qty") is not None else llm_slots.get("received_qty")
                    plan = {
                        "action": "COMPOUND_RECEIVE",
                        "user_language": lang_mode,
                        "supplier_name": llm_slots.get("supplier_name"),
                        "item": {
                            "direct_received_qty": qty_val,
                            "damaged_units": int(llm_slots.get("damaged_qty") or 0),
                        },
                    }
                    if llm_slots.get("claim_type") in ("EXPIRED_RETURN", "DAMAGED_RETURN"):
                        claim_meta["claim_type"] = llm_slots["claim_type"]
                    if llm_slots.get("batch_code"):
                        claim_meta["batch_code"] = llm_slots["batch_code"]
                path = "tier2_fast_nlu"
        if not plan:
            plan = det_fb
            path = "fast_deterministic"
        nlu_ms = round((time.perf_counter() - t_nlu0) * 1000.0, 2)

    action = (plan.get("action") or "COMPOUND_RECEIVE").strip().upper()
    user_lang = plan.get("user_language") or "ta_en"

    # 3. Deterministic execution of Action Plan
    if action == "CONFIRM_ACTIVE":
        if sess.get("reconciled_preview"):
            saved = _persist_active_preview(db, sess)
            reply = "Saved! Damaged goods photo edukkava, illa WhatsApp anuppava?"
            _append_history(sess, "assistant", reply)
            total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
            return {
                "session_id": session_id,
                "transcript": clean_text,
                "action": "CONFIRM_ACTIVE",
                "reply_text": reply,
                "ui_command": "show_evidence_share_card",
                "card_data": saved,
                "auto_rearm_mic": True,
                "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
            }
        action = "ASK_CLARIFICATION"

    if action == "CANCEL_RESET":
        sess["pending_draft"] = {}
        sess["reconciled_preview"] = None
        sess["draft_generation"] = sess.get("draft_generation", 0) + 1
        reply = "Cancelled. Sollunga, next delivery enna?"
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "action": "CANCEL_RESET",
            "reply_text": reply,
            "ui_command": "none",
            "card_data": {},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    if action in ("OPEN_INVOICE_SCAN", "OPEN_EVIDENCE_CAMERA", "TRIGGER_WHATSAPP_SHARE"):
        ui_cmd_map = {
            "OPEN_INVOICE_SCAN": ("open_invoice_scan", "Opening camera to scan paper invoice."),
            "OPEN_EVIDENCE_CAMERA": ("open_evidence_camera", "Opening camera for evidence photo."),
            "TRIGGER_WHATSAPP_SHARE": ("trigger_whatsapp_share", "Opening WhatsApp to share discrepancy report."),
        }
        uicmd, default_reply = ui_cmd_map[action]
        reply = plan.get("reply_text") or default_reply
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "action": action,
            "reply_text": reply,
            "ui_command": uicmd,
            "card_data": {},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    if action == "ADD_SUPPLIER":
        sup_name = (plan.get("supplier_name") or "").strip()
        if not sup_name:
            reply = "Supplier peru sollunga?"
            _append_history(sess, "assistant", reply)
            total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
            return {
                "session_id": session_id,
                "transcript": clean_text,
                "action": "ASK_CLARIFICATION",
                "reply_text": reply,
                "ui_command": "none",
                "card_data": {},
                "auto_rearm_mic": True,
                "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
            }
        existing = _resolve_supplier(db, sup_name, create_if_missing=False)
        if existing and existing.name.lower() == sup_name.lower():
            supp = existing
            reply = f"{supp.name} already exists in suppliers."
        else:
            supp = Supplier(
                id=str(uuid.uuid4()),
                name=sup_name,
                contact_phone=plan.get("supplier_phone"),
                gstin=None,
            )
            db.add(supp)
            db.commit()
            db.refresh(supp)
            reply = f"Added supplier {supp.name}."
        sess["active_supplier_id"] = supp.id
        sess["active_supplier_name"] = supp.name
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "action": "ADD_SUPPLIER",
            "reply_text": reply,
            "ui_command": "show_supplier_card",
            "card_data": _get_supplier_summary_data(db, supp),
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    if action == "QUERY_NET_PAYABLE":
        supp_id = plan.get("supplier_id")
        supp_query = plan.get("supplier_name") or sess.get("active_supplier_name") or None
        if not supp_id and supp_query:
            resolved_s = _resolve_supplier(db, supp_query, create_if_missing=False)
            if resolved_s:
                supp_id = resolved_s.id
                supp_query = resolved_s.name
        gross_amount = round_currency(float(plan.get("gross_amount") or 0.0))
        cn_summary = (
            compute_credit_notes_summary(db, supplier_id=supp_id)
            if supp_id
            else compute_credit_notes_summary(db, supplier_query=supp_query)
        )
        pending_inr = round_currency(float(cn_summary.get("total_pending_inr") or 0.0))
        net_payable = round_currency(max(0.0, gross_amount - pending_inr))
        supp_label = supp_query or ("All Suppliers" if is_en else "Ella Suppliers")
        reply = (
            f"{supp_label}: Bill ₹{gross_amount:,.0f}, {cn_summary['pending_count']} pending credit notes ₹{pending_inr:,.0f}. Net Payable: ₹{net_payable:,.0f}."
            if is_en
            else f"{supp_label}: Bill ₹{gross_amount:,.0f}, {cn_summary['pending_count']} pending credit note ₹{pending_inr:,.0f}. Net Payable: ₹{net_payable:,.0f}."
        )
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "lang_mode": lang_mode,
            "action": "QUERY_NET_PAYABLE",
            "reply_text": reply,
            "ui_command": "show_supplier_card",
            "card_data": {
                "supplier_name": supp_label,
                "gross_amount": gross_amount,
                "pending_count": cn_summary["pending_count"],
                "open_claims_count": cn_summary["pending_count"],
                "total_disputed_value": pending_inr,
                "net_payable": net_payable,
            },
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    if action == "QUERY_CREDIT_NOTES":
        supp_query = plan.get("supplier_name") or None
        cn_summary = compute_credit_notes_summary(db, supplier_query=supp_query)
        if supp_query:
            if cn_summary["pending_count"] > 0:
                reply = (
                    f"{supp_query}-la {cn_summary['pending_count']} pending credit note, "
                    f"total ₹{cn_summary['total_pending_inr']:,.0f}, oldest {cn_summary['oldest_pending_days']} days pending."
                )
            else:
                reply = f"{supp_query}-la pending credit notes illa."
            ui_cmd = "show_supplier_card"
        else:
            reply = (
                f"{cn_summary['pending_count']} pending credit notes totaling ₹{cn_summary['total_pending_inr']:,.0f}."
            )
            ui_cmd = "open_credit_notes_ledger"
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "action": "QUERY_CREDIT_NOTES",
            "reply_text": reply,
            "ui_command": ui_cmd,
            "card_data": cn_summary,
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    if action in ("QUERY_SUPPLIER_RISK", "LIST_OPEN_DISPUTES"):
        supp = _resolve_supplier(db, plan.get("supplier_name") or sess.get("active_supplier_name"), create_if_missing=False)
        if supp and action == "QUERY_SUPPLIER_RISK":
            summary = _get_supplier_summary_data(db, supp)
            reply = (
                f"{summary['supplier_name']} has {summary['total_deliveries']} deliveries, {summary['open_claims_count']} open claims, total ₹{summary['total_disputed_value']:,.0f} disputed."
                if is_en
                else f"{summary['supplier_name']}-la {summary['total_deliveries']} deliveries, {summary['open_claims_count']} open claims, total ₹{summary['total_disputed_value']:,.0f} disputed."
            )
            _append_history(sess, "assistant", reply)
            total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
            return {
                "session_id": session_id,
                "transcript": clean_text,
                "lang_mode": lang_mode,
                "action": "QUERY_SUPPLIER_RISK",
                "reply_text": reply,
                "ui_command": "show_supplier_card",
                "card_data": summary,
                "auto_rearm_mic": True,
                "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
            }
        open_grns = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.dispute_status == "OPEN").all()
        total_open_val = round_currency(sum(g.total_discrepancy_value or 0.0 for g in open_grns))
        reply = f"{len(open_grns)} open discrepancies totaling ₹{total_open_val:,.0f}."
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "action": "LIST_OPEN_DISPUTES",
            "reply_text": reply,
            "ui_command": "show_supplier_card",
            "card_data": {"open_claims_count": len(open_grns), "total_disputed_value": total_open_val},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    # COMPOUND_RECEIVE / ASK_CLARIFICATION: Guard against out-of-scope chatter hijacking active draft
    draft = sess.get("pending_draft") or {}
    draft_item = dict(draft.get("item") or {})
    new_item = plan.get("item") if isinstance(plan.get("item"), dict) else {}

    has_turn_qty = any(
        (_safe_float(new_item.get(k)) or 0.0) > 0.0
        for k in ("container_count", "units_per_container", "direct_received_qty", "damaged_units", "loose_units", "billed_qty", "unit_price")
    )
    new_unit = str(new_item.get("unit_label") or "").strip().lower()
    old_unit = str(draft_item.get("unit_label") or "piece").strip().lower()
    has_explicit_unit = bool(
        new_unit
        and new_unit != old_unit
        and (new_unit != "piece" or re.search(r"\b(?:piece|pieces|pcs|unit)\b", clean_text, re.IGNORECASE))
    )
    known_sup_names = {s["name"].lower() for s in known_suppliers}
    matched_known_sup = bool(plan.get("supplier_name") and str(plan.get("supplier_name")).strip().lower() in known_sup_names)
    has_turn_signal = bool(
        has_turn_qty
        or has_explicit_unit
        or (matched_known_sup and not draft)
        or (matched_known_sup and plan.get("supplier_name") != draft.get("supplier_name"))
        or plan.get("invoice_number")
        or new_item.get("name")
        or claim_meta.get("claim_type") in ("EXPIRED_RETURN", "DAMAGED_RETURN")
        or claim_meta.get("batch_code")
        or claim_meta.get("expiry_date")
    )
    if (action == "OUT_OF_SCOPE" or not has_turn_signal) and (draft or sess.get("reconciled_preview")):
        reply = _draft_recovery_reply(sess, is_en)
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "lang_mode": lang_mode,
            "action": "ASK_CLARIFICATION",
            "reply_text": reply,
            "ui_command": "none",
            "card_data": {"out_of_scope": True, "draft_preserved": True},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    supp_name = plan.get("supplier_name") or draft.get("supplier_name") or sess.get("active_supplier_name")
    inv_num = plan.get("invoice_number") or draft.get("invoice_number") or sess.get("active_invoice_number")

    for k in ("name", "billed_qty", "unit_price", "container_count", "units_per_container", "direct_received_qty"):
        val = new_item.get(k)
        if val is not None and val != "" and val != 0:
            draft_item[k] = val
    for k in ("loose_units", "damaged_units"):
        val = _safe_int(new_item.get(k), 0) or 0
        if val > 0 or k not in draft_item:
            draft_item[k] = val
    if new_item.get("unit_label"):
        draft_item["unit_label"] = str(new_item["unit_label"]).strip().lower()
    elif "unit_label" not in draft_item:
        draft_item["unit_label"] = "piece"

    active_claim_type = claim_meta["claim_type"]
    if active_claim_type == "SHORTAGE" and draft.get("claim_type") in ("EXPIRED_RETURN", "DAMAGED_RETURN"):
        active_claim_type = draft["claim_type"]
    batch_code = claim_meta.get("batch_code") or draft.get("batch_code")
    expiry_date = claim_meta.get("expiry_date") or draft.get("expiry_date")

    # Special multi-turn case: Turn 1 gave container_count=8, Turn 2 says "12 piece, 2 damaged" (LLM might put 12 in direct_received_qty or units_per_container)
    c_cnt = _safe_int(draft_item.get("container_count"), 0) or 0
    u_per = _safe_int(draft_item.get("units_per_container"), 0) or 0
    direct_qty = _safe_float(draft_item.get("direct_received_qty"))
    if c_cnt > 0 and u_per == 0 and direct_qty is not None and direct_qty > 0:
        u_per = int(direct_qty)
        draft_item["units_per_container"] = u_per
        draft_item["direct_received_qty"] = None

    sess["pending_draft"] = {
        "supplier_name": supp_name,
        "invoice_number": inv_num,
        "claim_type": active_claim_type,
        "batch_code": batch_code,
        "expiry_date": expiry_date,
        "item": draft_item,
    }

    # Clarification guard: container_count > 0 without units_per_container
    if c_cnt > 0 and u_per <= 0:
        reply = "How many pieces per box?" if is_en else "Oru petti-la ethana piece?"
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "lang_mode": lang_mode,
            "action": "ASK_CLARIFICATION",
            "reply_text": reply,
            "ui_command": "none",
            "card_data": {"pending_draft": sess["pending_draft"], "missing_fields": ["units_per_container"]},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    amb_sups = plan.get("ambiguous_suppliers") or []
    if amb_sups and not plan.get("supplier_name"):
        names = " or ".join(amb_sups[:3])
        reply = f"Which supplier did you mean: {names}?" if is_en else f"Endha supplier: {names}?"
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "lang_mode": lang_mode,
            "action": "ASK_CLARIFICATION",
            "reply_text": reply,
            "ui_command": "none",
            "card_data": {"ambiguous_suppliers": amb_sups},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    # Check if we have a computable quantity
    has_qty = (c_cnt > 0 and u_per > 0) or (direct_qty is not None and direct_qty > 0)
    if not has_qty:
        default_ask = (
            "I handle delivery counts, returns, and supplier credit notes. Try saying '8 boxes, 12 each, 2 damaged'."
            if is_en
            else "Delivery quantity illa return count sollunga, e.g. '8 petti, 12 piece, 2 damage'."
        )
        reply = plan.get("reply_text") or default_ask
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "lang_mode": lang_mode,
            "action": "ASK_CLARIFICATION",
            "reply_text": reply,
            "ui_command": "none",
            "card_data": {"pending_draft": sess["pending_draft"], "missing_fields": plan.get("missing_fields") or ["received_qty"]},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    # Deterministic Python Math!
    loose = _safe_int(draft_item.get("loose_units"), 0) or 0
    damaged = _safe_int(draft_item.get("damaged_units"), 0) or 0
    math_res = compute_received_quantity(
        container_count=c_cnt,
        units_per_container=u_per,
        loose_units=loose,
        direct_received_qty=direct_qty,
    )
    received_qty = math_res["received_qty"]
    explicit_billed = _safe_float(draft_item.get("billed_qty"))
    billed_qty = explicit_billed if (explicit_billed is not None and explicit_billed > 0) else received_qty
    unit_price = _safe_float(draft_item.get("unit_price")) or 0.0
    item_name = draft_item.get("name") or "Goods"
    unit_label = draft_item.get("unit_label") or "piece"

    if float(damaged) > float(received_qty):
        sess["reconciled_preview"] = None
        reply = (
            f"Damaged count ({damaged}) is higher than received count ({received_qty:g}). Please correct the numbers."
            if is_en
            else f"Damaged count ({damaged}) received count ({received_qty:g})-ai vida adhigam. Sariyaana count sollunga."
        )
        _append_history(sess, "assistant", reply)
        total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
        return {
            "session_id": session_id,
            "transcript": clean_text,
            "lang_mode": lang_mode,
            "action": "ASK_CLARIFICATION",
            "reply_text": reply,
            "ui_command": "none",
            "card_data": {"anomaly": "damaged_exceeds_received", "pending_draft": sess["pending_draft"]},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
        }

    supp = _resolve_supplier(db, supp_name, create_if_missing=True) if supp_name else None
    resolved_supp_name = supp.name if supp else (supp_name or "Walk-in Supplier")
    if supp:
        sess["active_supplier_id"] = supp.id
        sess["active_supplier_name"] = supp.name

    is_return_claim = active_claim_type in ("EXPIRED_RETURN", "DAMAGED_RETURN")
    if is_return_claim and unit_price <= 0 and supp:
        unit_price = _lookup_supplier_unit_price(db, supp)

    if is_return_claim:
        return_qty = float(received_qty)
        credit_total = round_currency(return_qty * float(unit_price or 0.0))
        batch_suffix = f" · Batch {batch_code}" if batch_code else ""
        exp_suffix = f" · Exp {expiry_date}" if expiry_date else ""
        preview = {
            "supplier_name": resolved_supp_name,
            "invoice_number": inv_num,
            "item_name": item_name,
            "unit_label": unit_label,
            "billed_qty": return_qty,
            "unit_price": unit_price,
            "container_count": c_cnt,
            "units_per_container": u_per,
            "loose_units": loose,
            "formula": math_res["formula"],
            "received_qty": return_qty,
            "damaged_qty": return_qty,
            "missing_qty": 0.0,
            "accepted_qty": 0.0,
            "accepted_value": 0.0,
            "discrepancy_cost": credit_total,
            "discrepancy_type": active_claim_type,
            "claim_type": active_claim_type,
            "batch_code": batch_code,
            "expiry_date": expiry_date,
            "remarks": f"{active_claim_type.replace('_', ' ').title()}{batch_suffix}{exp_suffix}",
            "heard_transcript": clean_text,
        }
        sess["reconciled_preview"] = preview
        claim_label = "expired return" if active_claim_type == "EXPIRED_RETURN" else "damaged batch return"
        reply = f"{resolved_supp_name}: {return_qty:g} {unit_label} {claim_label} logged"
        if batch_code:
            reply += f" (Batch {batch_code})"
        if credit_total > 0:
            reply += f", ₹{credit_total:,.0f} credit note due."
        else:
            reply += "."
        reply += " Confirm pannava, illa label photo edukkava?"
    else:
        rec = reconcile_line_item(
            item_name=item_name,
            unit=unit_label,
            po_qty=billed_qty,
            invoiced_qty=billed_qty,
            received_qty=received_qty,
            damaged_qty=float(damaged),
            po_unit_price=unit_price,
            invoiced_unit_price=unit_price,
        )

        preview = {
            "supplier_name": resolved_supp_name,
            "invoice_number": inv_num,
            "item_name": item_name,
            "unit_label": unit_label,
            "billed_qty": billed_qty,
            "unit_price": unit_price,
            "container_count": c_cnt,
            "units_per_container": u_per,
            "loose_units": loose,
            "formula": math_res["formula"],
            "received_qty": rec.received_qty,
            "damaged_qty": rec.damaged_qty,
            "missing_qty": rec.missing_qty,
            "accepted_qty": rec.accepted_qty,
            "accepted_value": rec.accepted_value,
            "discrepancy_cost": rec.total_discrepancy_cost,
            "discrepancy_type": rec.discrepancy_type.value,
            "claim_type": "SHORTAGE",
            "batch_code": batch_code,
            "expiry_date": expiry_date,
            "remarks": rec.remarks,
            "heard_transcript": clean_text,
        }
        sess["reconciled_preview"] = preview

        if is_en:
            parts = [f"{resolved_supp_name}, {item_name}: {math_res['formula']} received"]
            if rec.missing_qty > 0:
                parts.append(f"{rec.missing_qty:g} short")
            if rec.damaged_qty > 0:
                parts.append(f"{rec.damaged_qty:g} damaged")
            summary_line = ", ".join(parts) + "."
            if rec.total_discrepancy_cost > 0:
                summary_line += f" Total ₹{rec.total_discrepancy_cost:,.0f} disputed."
            if explicit_billed and explicit_billed > 0 and received_qty > 1.5 * explicit_billed:
                summary_line += f" Received {received_qty:g} is over 1.5x billed {explicit_billed:g} — please verify before confirming."
            reply = f"{summary_line} Should I confirm or take a photo?"
        else:
            parts = [f"{resolved_supp_name}, {item_name}: {math_res['formula']} vandhirukku"]
            if rec.missing_qty > 0:
                parts.append(f"{rec.missing_qty:g} short")
            if rec.damaged_qty > 0:
                parts.append(f"{rec.damaged_qty:g} damaged")
            summary_line = ", ".join(parts) + "."
            if rec.total_discrepancy_cost > 0:
                summary_line += f" Total ₹{rec.total_discrepancy_cost:,.0f} loss."
            if explicit_billed and explicit_billed > 0 and received_qty > 1.5 * explicit_billed:
                summary_line += f" Bill {explicit_billed:g}-ai vida 1.5x adhigam, check pannittu confirm sollunga."
            reply = f"{summary_line} Confirm pannava, illa photo edukkava?"

    _append_history(sess, "assistant", reply)
    total_ms = round(asr_ms + (time.perf_counter() - t0) * 1000.0, 2)
    return {
        "session_id": session_id,
        "transcript": clean_text,
        "lang_mode": lang_mode,
        "action": "COMPOUND_RECEIVE",
        "reply_text": reply,
        "ui_command": "show_reconciliation_card",
        "card_data": preview,
        "auto_rearm_mic": True,
        "timing_ms": {"asr_ms": round(asr_ms, 2), "nlu_ms": nlu_ms, "total_ms": total_ms, "path": path},
    }
