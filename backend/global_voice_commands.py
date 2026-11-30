"""Global Voice Command Interpreter for Supplier Delivery Truth Checker.

Combines:
- Low-latency Tamil/Tamlish/English semantic intent classification
- Slot & short-lived conversation context resolution
- Strict allowlisted action execution with confidence thresholds
- Structured observability logging
"""
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from backend.semantic_intent_engine import (
    CONVERSATION_CONTEXT,
    interpret_semantic_intent,
    update_conversation_context,
)

logger = logging.getLogger("sdtc.global_voice")

PAGE_HELP_TEXT: Dict[str, str] = {
    "home": "You can say: Start receiving, Open delivery history, or Open settings.",
    "receive": "You can say: Start receiving, Speak supplier or PO, Download latest GRN, or Stop listening.",
    "deliveries": "You can say: Open latest GRN, Download latest report, Print GRN, or Open home.",
    "impact": "You can say: Open home, Start receiving, or Open delivery history.",
    "settings": "You can say: Switch to dark mode, Switch to light mode, Change language to Tamil, or Open home.",
}

_INTENT_LABELS: Dict[str, str] = {
    "OPEN_LATEST_GRN": "Open latest GRN",
    "OPEN_DELIVERY_HISTORY": "Open delivery history",
    "DOWNLOAD_LATEST_REPORT": "Download latest report",
    "PRINT_REPORT": "Print GRN report",
    "OPEN_DASHBOARD": "Open home dashboard",
    "OPEN_SUPPLIERS": "Add supplier",
    "OPEN_PURCHASE_ORDERS": "Create purchase order",
    "OPEN_INVOICES": "Add supplier invoice",
    "OPEN_SETTINGS": "Open settings",
    "START_NEW_RECEIVING": "Start voice receiving",
    "CANCEL_CURRENT_OPERATION": "Cancel",
    "HELP": "Help",
}


def _match_grn_target(
    raw_lower: str,
    norm_text: str,
    grns: List[Dict[str, Any]],
    selected_grn_id: Optional[str] = None,
    slots: Optional[Dict[str, Any]] = None,
    context_key: str = "global",
    semantic_intent: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve target GRN from utterance text, slots, context, and actual GRN records."""
    if not grns:
        return {
            "status": "missing",
            "grn": None,
            "message": "No GRN reports are available yet. Complete a delivery inspection first.",
        }

    slots = slots or {}
    ctx = CONVERSATION_CONTEXT.get(context_key, {})

    # 1. Explicit GRN number or PO number
    for idx, g in enumerate(grns):
        grn_num = (g.get("grn_number") or "").lower()
        if grn_num and grn_num in raw_lower:
            return {"status": "ok", "grn": g, "index": idx}
        po_num = (g.get("po_number") or "").lower()
        if po_num and po_num != "n/a" and po_num in raw_lower:
            matches = [(i, x) for i, x in enumerate(grns) if (x.get("po_number") or "").lower() == po_num]
            if len(matches) == 1:
                return {"status": "ok", "grn": matches[0][1], "index": matches[0][0]}
            return {
                "status": "ambiguous",
                "candidates": [m[1] for m in matches[:3]],
                "message": f"Multiple GRNs match {g.get('po_number')}. Please specify the GRN number or say download latest report.",
            }

    # 2. Supplier name match
    supplier_matches = [
        (i, g) for i, g in enumerate(grns)
        if g.get("supplier_name") and g["supplier_name"].lower() != "n/a"
        and g["supplier_name"].lower() in raw_lower
    ]
    if supplier_matches:
        if len(supplier_matches) == 1:
            return {"status": "ok", "grn": supplier_matches[0][1], "index": supplier_matches[0][0]}
        if slots.get("ordinal") == "latest":
            return {"status": "ok", "grn": supplier_matches[0][1], "index": supplier_matches[0][0]}
        names = ", ".join(m[1]["grn_number"] for m in supplier_matches[:3])
        return {
            "status": "ambiguous",
            "candidates": [m[1] for m in supplier_matches[:3]],
            "message": f"Found {len(supplier_matches)} reports for {supplier_matches[0][1]['supplier_name']}: {names}. Say download latest report or specify the GRN number.",
        }

    # 3. Context ordinal follow-up ("next one kaatu", "previous")
    if slots.get("ordinal") == "next" and ctx.get("last_grn_index") is not None:
        next_idx = min(len(grns) - 1, int(ctx["last_grn_index"]) + 1)
        return {"status": "ok", "grn": grns[next_idx], "index": next_idx}
    if slots.get("ordinal") == "previous" and ctx.get("last_grn_index") is not None:
        prev_idx = max(0, int(ctx["last_grn_index"]) - 1)
        return {"status": "ok", "grn": grns[prev_idx], "index": prev_idx}

    # 4. Anaphoric / selected GRN ("adha open pannu", "athai download pannu", "this")
    if slots.get("has_anaphora") or any(k in raw_lower for k in ("this", "current", "இந்த")):
        target_id = selected_grn_id or ctx.get("last_grn_id")
        if target_id:
            for idx, g in enumerate(grns):
                if g.get("id") == target_id:
                    return {"status": "ok", "grn": g, "index": idx}

    # 5. Temporal reference ("today" / "yesterday")
    if slots.get("temporal") in ("today", "yesterday"):
        dt = datetime.now() if slots["temporal"] == "today" else (datetime.now() - timedelta(days=1))
        date_prefix = dt.strftime("%d-%b-%Y").lower()
        t_matches = [(i, g) for i, g in enumerate(grns) if date_prefix in (g.get("received_date") or "").lower()]
        if len(t_matches) == 1:
            return {"status": "ok", "grn": t_matches[0][1], "index": t_matches[0][0]}
        if len(t_matches) > 1:
            return {"status": "ok", "grn": t_matches[0][1], "index": t_matches[0][0]}
        return {
            "status": "missing",
            "grn": None,
            "message": f"No GRN reports found for {slots['temporal']}.",
        }

    # 6. Explicit "latest" / "kadaisi" or only 1 GRN exists
    if slots.get("ordinal") == "latest" or any(k in norm_text.split() for k in ("latest", "last", "recent")) or len(grns) == 1:
        return {"status": "ok", "grn": grns[0], "index": 0}

    # 7. Unrecognized explicit GRN/PO ID
    if slots.get("grn_token") or slots.get("po_token"):
        return {
            "status": "missing",
            "grn": None,
            "message": "Sorry, I could not find the requested GRN report.",
        }

    # 7b. OPEN_LATEST_GRN without an unrecognized ID defaults to the latest GRN
    if semantic_intent == "OPEN_LATEST_GRN":
        return {"status": "ok", "grn": grns[0], "index": 0}

    # 8. Multiple GRNs exist and request didn't specify which one
    top_names = ", ".join(f"{g['grn_number']} ({g['supplier_name']})" for g in grns[:3])
    return {
        "status": "ambiguous",
        "candidates": grns[:3],
        "message": f"Multiple GRN reports are available: {top_names}. Say download latest report or name the GRN number.",
    }


def _execute_allowlisted_intent(
    semantic_intent: str,
    raw_lower: str,
    norm_text: str,
    current_page: str,
    grns: List[Dict[str, Any]],
    selected_grn_id: Optional[str],
    slots: Dict[str, Any],
    context_key: str,
) -> Dict[str, Any]:
    """Map an allowlisted semantic intent to a concrete, safe application action."""
    if semantic_intent == "HELP":
        page_key = current_page if current_page in PAGE_HELP_TEXT else "home"
        return {"intent": "help", "status": "ok", "page": page_key, "response_text": PAGE_HELP_TEXT[page_key]}

    if semantic_intent == "STOP_LISTENING":
        return {"intent": "stop_listening", "status": "ok", "response_text": "Microphone paused."}

    if semantic_intent == "START_LISTENING":
        return {"intent": "start_listening", "status": "ok", "response_text": "Listening."}

    if semantic_intent == "REPEAT":
        return {"intent": "repeat", "status": "ok", "response_text": ""}

    if semantic_intent == "CANCEL_CURRENT_OPERATION":
        return {"intent": "cancel", "status": "ok", "response_text": "Cancelled."}

    if semantic_intent == "GO_BACK":
        return {"intent": "go_back", "status": "ok", "response_text": "Going back."}

    if semantic_intent == "SET_THEME_DARK":
        return {"intent": "set_theme", "status": "ok", "theme": "dark", "response_text": "Switched to dark mode."}
    if semantic_intent == "SET_THEME_LIGHT":
        return {"intent": "set_theme", "status": "ok", "theme": "light", "response_text": "Switched to light mode."}
    if semantic_intent == "SET_THEME_SYSTEM":
        return {"intent": "set_theme", "status": "ok", "theme": "system", "response_text": "Using system theme."}

    if semantic_intent == "SET_LANGUAGE_TAMIL":
        return {"intent": "set_language", "status": "ok", "language": "ta-IN", "response_text": "Language changed to Tamil."}
    if semantic_intent == "SET_LANGUAGE_ENGLISH":
        return {"intent": "set_language", "status": "ok", "language": "en-IN", "response_text": "Language changed to English."}

    if semantic_intent == "OPEN_DASHBOARD":
        update_conversation_context(context_key, intent=semantic_intent, page="home")
        return {"intent": "navigate", "status": "ok", "page": "home", "response_text": "Opening home dashboard."}

    if semantic_intent == "OPEN_DELIVERY_HISTORY":
        update_conversation_context(context_key, intent=semantic_intent, page="deliveries")
        return {"intent": "navigate", "status": "ok", "page": "deliveries", "response_text": "Opening delivery history."}

    if semantic_intent == "OPEN_SETTINGS":
        update_conversation_context(context_key, intent=semantic_intent, page="settings")
        return {"intent": "navigate", "status": "ok", "page": "settings", "response_text": "Opening settings."}

    if semantic_intent == "OPEN_IMPACT":
        update_conversation_context(context_key, intent=semantic_intent, page="impact")
        return {"intent": "navigate", "status": "ok", "page": "impact", "response_text": "Opening impact and milestones."}

    if semantic_intent == "OPEN_RECEIVING":
        update_conversation_context(context_key, intent=semantic_intent, page="receive")
        return {"intent": "navigate", "status": "ok", "page": "receive", "response_text": "Opening voice receiving."}

    if semantic_intent == "START_NEW_RECEIVING":
        update_conversation_context(context_key, intent=semantic_intent, page="receive")
        return {"intent": "start_receiving", "status": "ok", "page": "receive", "response_text": "Starting voice receiving."}

    if semantic_intent == "OPEN_SUPPLIERS":
        return {"intent": "open_create_supplier", "status": "ok", "workflow_type": "supplier", "response_text": "Opening new supplier creation."}

    if semantic_intent == "OPEN_PURCHASE_ORDERS":
        return {"intent": "open_create_po", "status": "ok", "workflow_type": "po", "response_text": "Opening purchase order creation."}

    if semantic_intent == "OPEN_INVOICES":
        return {"intent": "open_create_invoice", "status": "ok", "workflow_type": "invoice", "response_text": "Opening supplier invoice registration."}

    if semantic_intent in ("OPEN_LATEST_GRN", "DOWNLOAD_LATEST_REPORT", "PRINT_REPORT"):
        action_map = {
            "OPEN_LATEST_GRN": "open_grn",
            "DOWNLOAD_LATEST_REPORT": "download_grn",
            "PRINT_REPORT": "print_grn",
        }
        action_name = action_map[semantic_intent]
        res = _match_grn_target(
            raw_lower,
            norm_text,
            grns,
            selected_grn_id,
            slots=slots,
            context_key=context_key,
            semantic_intent=semantic_intent,
        )
        if res["status"] == "ok":
            grn = res["grn"]
            update_conversation_context(
                context_key,
                intent=semantic_intent,
                grn_id=grn["id"],
                grn_number=grn["grn_number"],
                grn_index=res.get("index", 0),
            )
            msg_map = {
                "open_grn": f"Opening GRN {grn['grn_number']}.",
                "download_grn": f"Your GRN {grn['grn_number']} is ready. Downloading now.",
                "print_grn": f"Opening print view for {grn['grn_number']}.",
            }
            return {
                "intent": action_name,
                "status": "ok",
                "grn_id": grn["id"],
                "grn_number": grn["grn_number"],
                "response_text": msg_map[action_name],
            }
        return {
            "intent": action_name,
            "status": res["status"],
            "candidates": res.get("candidates", []),
            "response_text": res["message"],
        }

    return {
        "intent": "unknown",
        "status": "clarify",
        "response_text": "Sorry, I didn't recognize that command. Say Help for available commands.",
    }


def parse_global_voice_command(
    transcript: str,
    current_page: str = "home",
    grns: Optional[List[Dict[str, Any]]] = None,
    selected_grn_id: Optional[str] = None,
    language: str = "en-IN",
    context_key: str = "global",
) -> Dict[str, Any]:
    """Classify and execute a global voice command using the semantic intent engine."""
    raw = (transcript or "").strip()
    raw_lower = re.sub(r"[.!?,।]+", " ", raw.lower()).strip()
    raw_lower = re.sub(r"\s+", " ", raw_lower)
    grn_list = grns or []

    sem = interpret_semantic_intent(raw, context_key=context_key)
    policy = sem["policy_decision"]
    sem_intent = sem["semantic_intent"]
    norm_text = sem["normalized_transcript"]
    safety = sem.get("safety_metadata") or {}
    safety_reason = safety.get("reason", "")
    speech_act = safety.get("speech_act", "COMMAND")
    negation_flags = safety.get("negation_flags") or []
    conflict_status = safety.get("conflict_status", "NONE")

    t_exec0 = time.perf_counter()
    if policy == "low_empty":
        result: Dict[str, Any] = {
            "intent": "empty",
            "status": "clarify",
            "response_text": "No speech detected. Please speak a command.",
        }
    elif policy == "low_reject":
        if safety_reason in ("negated_command", "negated", "negated_clause") or any(negation_flags):
            result = {
                "intent": "rejected",
                "status": "rejected",
                "response_text": "Okay, no action was taken.",
            }
        elif safety_reason in ("out_of_domain", "out_of_domain_keyword_collision", "missing_language_switch_cue", "missing_navigation_cue"):
            result = {
                "intent": "unknown",
                "status": "clarify",
                "response_text": "That request is outside Supplier Delivery Truth Checker. Say Help for available commands.",
            }
        else:
            result = {
                "intent": "unknown",
                "status": "clarify",
                "response_text": "Sorry, I didn't recognize that command. Say Help for available commands.",
            }
    elif policy == "medium_clarify":
        if speech_act in ("CAPABILITY_QUESTION", "LOCATION_QUESTION", "EXPLANATION_QUESTION", "QUESTION"):
            top_label = _INTENT_LABELS.get(sem_intent, sem_intent)
            result = {
                "intent": "clarify",
                "status": "clarify",
                "candidate_intents": [sem_intent] if sem_intent and sem_intent != "UNKNOWN" else [],
                "response_text": f"It sounds like a question about {top_label}. Please give a direct command if you want me to run it.",
            }
        elif conflict_status in ("conflict_detected", "CONFLICT", "MULTI_CLAUSE"):
            clause_intents = [
                c.get("candidate_intent") or c.get("intent") for c in (safety.get("clauses") or [])
                if (c.get("candidate_intent") or c.get("intent")) not in (None, "EMPTY", "UNKNOWN") and not c.get("is_negated") and not c.get("negated")
            ]
            labels = [_INTENT_LABELS.get(i, i) for i in dict.fromkeys(clause_intents)]
            clarify_msg = (
                f"You mentioned multiple actions ({' vs '.join(labels[:3])}). Which one should I do?"
                if len(labels) >= 2
                else "You mentioned multiple actions. Please say one command at a time."
            )
            result = {
                "intent": "clarify",
                "status": "clarify",
                "candidate_intents": list(dict.fromkeys(clause_intents)),
                "response_text": clarify_msg,
            }
        else:
            top_label = _INTENT_LABELS.get(sem_intent, sem_intent)
            runner = sem.get("runner_up_intent")
            runner_label = _INTENT_LABELS.get(runner, runner) if runner else None
            clarify_msg = (
                f"Did you mean {top_label} or {runner_label}?"
                if runner_label and runner_label != top_label
                else f"Did you mean {top_label}? Please repeat clearly."
            )
            result = {
                "intent": "clarify",
                "status": "clarify",
                "candidate_intents": [i for i in (sem_intent, runner) if i],
                "response_text": clarify_msg,
            }
    else:
        result = _execute_allowlisted_intent(
            semantic_intent=sem_intent,
            raw_lower=raw_lower,
            norm_text=norm_text,
            current_page=current_page,
            grns=grn_list,
            selected_grn_id=selected_grn_id,
            slots=sem["slots"],
            context_key=context_key,
        )

    execution_ms = round((time.perf_counter() - t_exec0) * 1000.0, 3)
    safety_ms = sem["timings"].get("safety_analysis_ms", safety.get("safety_analysis_ms", 0.0))
    result["semantic_intent"] = sem_intent
    result["normalized_transcript"] = norm_text
    result["confidence"] = sem["confidence"]
    result["classification_method"] = sem["classification_method"]
    result["slots"] = sem["slots"]
    result["speech_act"] = speech_act
    result["negation_flags"] = negation_flags
    result["conflict_status"] = conflict_status
    result["decision_reason"] = safety_reason or policy
    result["intent_timings"] = {
        "normalization_ms": sem["timings"]["normalization_ms"],
        "classification_ms": sem["timings"]["classification_ms"],
        "safety_analysis_ms": safety_ms,
        "execution_ms": execution_ms,
    }

    logger.info(
        "global_voice_intent raw=%r norm=%r semantic_intent=%s speech_act=%s conflict=%s neg=%s reason=%s conf=%.4f method=%s status=%s norm_ms=%.3f cls_ms=%.3f safety_ms=%.3f exec_ms=%.3f",
        raw,
        norm_text,
        sem_intent,
        speech_act,
        conflict_status,
        negation_flags,
        result["decision_reason"],
        sem["confidence"],
        sem["classification_method"],
        result.get("status"),
        sem["timings"]["normalization_ms"],
        sem["timings"]["classification_ms"],
        safety_ms,
        execution_ms,
    )
    return result
