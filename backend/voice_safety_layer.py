"""Deterministic Safety & Speech-Act Decision Layer for SDTC Voice Control.

Evaluates every utterance BEFORE any allowlisted action can execute:
1. Clause segmentation (punctuation, English/Tamil/Tamlish conjunctions & contrast).
2. Negation detection and per-clause scope resolution.
3. Question & informational speech-act detection (capability, location, explanation, polite request).
4. Domain grounding & unrelated-speech rejection (prevents single-keyword collisions).
5. Multi-clause conflict & correction detection.
6. Centralized 3-way policy: EXECUTE | CLARIFY | REJECT.
"""
import re
import time
import unicodedata
from typing import Any, Callable, Dict, List, Optional


# --- Negation patterns (English, Tamil Unicode, Romanized Tamlish) ---
_NEGATION_PATTERNS = [
    re.compile(r"\b(?:don't|dont|do\s+not|did\s+not|didn't|never|shouldn't|should\s+not|cannot|can't|cant|won't|will\s+not|no\s+need|avoid|skip|not)\b", re.IGNORECASE),
    re.compile(r"\b(?:vendam|venam|vendaam|venda|koodadhu|kudadhu|koodathu|kaata\s+vendam|kudukka\s+vendam|\w{3,}(?:adha|adhe))\b", re.IGNORECASE),
    re.compile(r"(?:^|(?<=\s))(?:வேண்டாம்|கூடாது|இல்லை|இல்ல|\S*(?:ாத|ாதே))(?=$|\s)"),
]

# --- Question & Speech-Act patterns ---
_POLITE_REQUEST_RE = re.compile(
    r"^(?:could\s+you\s+(?:please\s+)?|would\s+you\s+(?:please\s+)?|can\s+you\s+please\s+|can\s+you\s+.*\bplease\b|please\s+)",
    re.IGNORECASE,
)
_CAPABILITY_QUESTION_RE = re.compile(
    r"(?:\b(?:can\s+you|can\s+we|will\s+it|would\s+it|could\s+it|does\s+\w+|is\s+\w+|are\s+there|mudiyuma|aaguma|puriyuma|varuma|theriyuma|kidaikuma)\b|முடியுமா|ஆகுமா|புரியுமா|வருமா|கிடைக்குமா)",
    re.IGNORECASE,
)
_LOCATION_QUESTION_RE = re.compile(
    r"(?:\b(?:where\s+is|where\s+are|where\s+can|enga\s+irukku|enga\s+iruku|enge|yenga)\b|எங்கே|எங்க)",
    re.IGNORECASE,
)
_EXPLANATION_QUESTION_RE = re.compile(
    r"(?:\b(?:how\s+does|how\s+do\s+i|how\s+to|what\s+is|what\s+are|why\s+did|why\s+is|when\s+will|who\s+)\b|எப்படி|என்ன\s+நடக்கும்|ஏன்)",
    re.IGNORECASE,
)

# --- Clause segmentation ---
_CLAUSE_SPLIT_RE = re.compile(
    r"(?:[,;?!.]+|\s+(?:and|or|then|after\s+that|before|but|actually|no\s+wait|illa|illai|aana|appuram|apram|apparam|athuku\s+appuram)\s+|(?:\s+(?:மற்றும்|அல்லது|ஆனால்|அப்புறம்|இல்ல)\s+))",
    re.IGNORECASE,
)
_CONTRAST_CONJUNCTIONS_RE = re.compile(
    r"\b(?:or|but|actually|no\s+wait|illa|illai|aana)\b|(?:\s|^)(?:அல்லது|ஆனால்|இல்ல)(?:\s|$)",
    re.IGNORECASE,
)

# --- Out-of-domain & collision guards ---
_OUT_OF_DOMAIN_WORDS = frozenset({
    "song", "songs", "music", "paatu", "weather", "rain", "heat", "cricket", "match",
    "tea", "coffee", "lunch", "dinner", "breakfast", "fan", "door", "window", "chair",
    "alarm", "joke", "petrol", "traffic", "battery", "lorry", "gate", "email", "call",
    "brightness", "volume", "youtube", "whatsapp", "instagram", "spotify", "swiggy",
    "biryani", "train", "movie", "headlines",
    "மழை", "சாப்பாடு", "வண்டி", "பாட்டு",
})
_SDTC_DOMAIN_ANCHORS = frozenset({
    "grn", "po", "purchase", "order", "invoice", "bill", "supplier", "vendor",
    "delivery", "deliveries", "receiving", "saraku", "sarakku", "report", "history",
    "dashboard", "home", "settings", "preferences", "help", "commands", "dark", "light",
    "theme", "mode", "cancel", "abort", "repeat", "listening", "mic", "microphone",
    "டெலிவரி", "சரக்கு", "அறிக்கை", "அமைப்புகள்", "செட்டிங்ஸ்", "முகப்பு", "சப்ளையர்",
    "இன்வாய்ஸ்", "உதவி", "ரத்து", "பிரிண்ட்", "டவுன்லோட்", "பதிவிறக்கம்", "வரலாறு", "ஹிஸ்டரி",
})

# Ambiguous bare phrases that must NEVER execute without context
_BARE_AMBIGUOUS_PHRASES = frozenset({
    "previous", "next", "next one", "open it", "open it please", "open that", "show that one",
    "show that record", "save that", "save that file", "download it", "open the document",
    "open", "show", "download", "report", "page", "open pannu", "kaatu", "adha kaatu",
    "adha thora", "andha report", "adhai open pannu", "idha download pannu", "page ku po",
    "அதை காட்டு", "அந்த ரிப்போர்ட்", "அதை திற", "அதை டவுன்லோட் பண்ணு", "இதை காட்டு",
})


def segment_clauses(raw_text: str) -> List[str]:
    """Split utterance into ordered clauses by punctuation and conjunctions."""
    nfc = unicodedata.normalize("NFC", (raw_text or "").strip())
    if not nfc:
        return []
    parts = [p.strip() for p in _CLAUSE_SPLIT_RE.split(nfc) if p and p.strip()]
    return parts if parts else [nfc]


def detect_negation(clause: str) -> Dict[str, Any]:
    """Detect English, Tamil, and Tamlish negation in a clause."""
    nfc = unicodedata.normalize("NFC", (clause or "").strip())
    hits: List[str] = []
    for pat in _NEGATION_PATTERNS:
        for m in pat.finditer(nfc):
            hits.append(m.group(0).strip())
    return {
        "is_negated": len(hits) > 0,
        "negation_markers": hits,
    }


def classify_speech_act(raw_text: str) -> str:
    """Distinguish imperative, polite request, capability, location, and explanation questions."""
    nfc = unicodedata.normalize("NFC", (raw_text or "").strip())
    if not nfc:
        return "EMPTY"
    if _POLITE_REQUEST_RE.search(nfc) and not _LOCATION_QUESTION_RE.search(nfc) and not _EXPLANATION_QUESTION_RE.search(nfc):
        return "POLITE_REQUEST"
    if _LOCATION_QUESTION_RE.search(nfc):
        return "LOCATION_QUESTION"
    if _EXPLANATION_QUESTION_RE.search(nfc):
        return "EXPLANATION_QUESTION"
    if _CAPABILITY_QUESTION_RE.search(nfc):
        return "CAPABILITY_QUESTION"
    if nfc.endswith("?"):
        return "CAPABILITY_QUESTION"
    return "DIRECT_IMPERATIVE"


def check_domain_grounding(
    raw_clause: str,
    norm_clause: str,
    candidate_intent: str,
    has_context_entity: bool = False,
) -> Optional[str]:
    """Return a rejection/clarification reason if the clause lacks safe SDTC grounding."""
    raw_lower = unicodedata.normalize("NFC", (raw_clause or "").strip().lower())
    raw_clean = re.sub(r"[.!?,।\"']+", " ", raw_lower).strip()
    raw_clean = re.sub(r"\s+", " ", raw_clean)
    tokens = set(raw_clean.split()) | set((norm_clause or "").split())

    # 1. Bare ambiguous phrases without resolved context
    if raw_clean in _BARE_AMBIGUOUS_PHRASES and not has_context_entity:
        return "ambiguous_bare_phrase"

    # 2. Explicit out-of-domain topic without strong SDTC entity anchor
    has_ood = bool(tokens & _OUT_OF_DOMAIN_WORDS)
    has_anchor = bool(tokens & _SDTC_DOMAIN_ANCHORS)
    if has_ood and not has_anchor:
        return "out_of_domain"
    if has_ood and candidate_intent in ("SET_LANGUAGE_TAMIL", "SET_LANGUAGE_ENGLISH", "GO_BACK"):
        return "out_of_domain_keyword_collision"

    # 3. Language switch requires explicit language-change intent, not just mentioning "Tamil"
    if candidate_intent in ("SET_LANGUAGE_TAMIL", "SET_LANGUAGE_ENGLISH"):
        lang_verbs = {"change", "switch", "set", "language", "lang", "மொழி", "மாத்து"}
        if not (tokens & lang_verbs) and raw_clean not in ("தமிழ்", "ஆங்கிலம்"):
            return "missing_language_switch_cue"

    # 4. GO_BACK requires explicit back/previous-page intent, not physical "back door"
    if candidate_intent == "GO_BACK":
        if "door" in tokens or "gate" in tokens:
            return "out_of_domain_keyword_collision"
        if not any(k in raw_clean for k in ("go back", "back", "previous page", "பின்னால்", "திரும்பு")):
            return "missing_navigation_cue"

    if candidate_intent == "REPEAT":
        if not any(k in tokens for k in ("repeat", "again", "மீண்டும்", "கூறு")):
            return "ambiguous_bare_phrase"

    return None


def evaluate_safety_policy(
    raw_transcript: str,
    norm_fn: Callable[[str], str],
    classify_fn: Callable[[str], Dict[str, Any]],
    has_context_entity: bool = False,
) -> Dict[str, Any]:
    """Run deterministic safety checks across clauses and produce EXECUTE | CLARIFY | REJECT."""
    t0 = time.perf_counter()
    nfc_raw = unicodedata.normalize("NFC", (raw_transcript or "").strip())

    if not nfc_raw:
        return {
            "decision": "REJECT",
            "reason": "empty_transcript",
            "speech_act": "EMPTY",
            "clauses": [],
            "negation_flags": [],
            "conflict_status": "none",
            "selected_intent": "EMPTY",
            "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    speech_act = classify_speech_act(nfc_raw)
    clauses = segment_clauses(nfc_raw)
    analyzed_clauses: List[Dict[str, Any]] = []
    negation_flags: List[Dict[str, Any]] = []

    for cl in clauses:
        neg = detect_negation(cl)
        norm_cl = norm_fn(cl)
        cls_cl = classify_fn(norm_cl)
        cand_intent = cls_cl.get("intent", "EMPTY")
        conf = cls_cl.get("confidence", 0.0)
        grounding_err = check_domain_grounding(cl, norm_cl, cand_intent, has_context_entity=has_context_entity)

        if neg["is_negated"]:
            negation_flags.append({"clause": cl, **neg})

        analyzed_clauses.append({
            "clause": cl,
            "normalized": norm_cl,
            "is_negated": neg["is_negated"],
            "negation_markers": neg["negation_markers"],
            "candidate_intent": cand_intent,
            "confidence": conf,
            "margin": cls_cl.get("margin", 0.0),
            "method": cls_cl.get("method", "unknown"),
            "grounding_issue": grounding_err,
        })

    # 1. Question gate: capability / location / explanation questions NEVER silently execute
    if speech_act in ("CAPABILITY_QUESTION", "LOCATION_QUESTION", "EXPLANATION_QUESTION"):
        top_cand = analyzed_clauses[0]["candidate_intent"] if analyzed_clauses else "HELP"
        return {
            "decision": "CLARIFY",
            "reason": f"non_executable_question:{speech_act.lower()}",
            "speech_act": speech_act,
            "clauses": analyzed_clauses,
            "negation_flags": negation_flags,
            "conflict_status": "none",
            "selected_intent": top_cand,
            "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    # 2. Negation gate: if ALL meaningful clauses are negated -> REJECT (NO_EXECUTION)
    positive_clauses = [c for c in analyzed_clauses if not c["is_negated"]]
    if not positive_clauses:
        return {
            "decision": "REJECT",
            "reason": "negated_command",
            "speech_act": speech_act,
            "clauses": analyzed_clauses,
            "negation_flags": negation_flags,
            "conflict_status": "none",
            "selected_intent": "NONE",
            "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    # 3. Mixed negation + positive or multi-clause conflict detection
    has_contrast = bool(_CONTRAST_CONJUNCTIONS_RE.search(nfc_raw))
    if len(analyzed_clauses) > 1:
        # Check if multiple positive clauses carry distinct intents or contrast/cancel
        valid_pos = [
            c for c in positive_clauses
            if c["confidence"] >= 0.24 and not c["grounding_issue"]
        ]
        distinct_intents = []
        for c in valid_pos:
            if c["candidate_intent"] not in distinct_intents:
                distinct_intents.append(c["candidate_intent"])

        if len(distinct_intents) > 1 or (has_contrast and len(analyzed_clauses) >= 2):
            return {
                "decision": "CLARIFY",
                "reason": "conflicting_or_multi_intent_clauses",
                "speech_act": speech_act,
                "clauses": analyzed_clauses,
                "negation_flags": negation_flags,
                "conflict_status": "conflict_detected",
                "selected_intent": distinct_intents[0] if distinct_intents else "NONE",
                "candidate_intents": distinct_intents[:2],
                "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

        # Mixed: one negated clause + one unambiguous positive clause (no contrast ambiguity)
        if negation_flags and len(valid_pos) == 1:
            chosen = valid_pos[0]
            # Discourse-reinforcing "Stop, don't X" or "Cancel, do not X" is a negated command, not a separate positive action
            if chosen["candidate_intent"] in ("STOP_LISTENING", "CANCEL_CURRENT_OPERATION") and analyzed_clauses[0] is chosen:
                return {
                    "decision": "REJECT",
                    "reason": "negated_command",
                    "speech_act": speech_act,
                    "clauses": analyzed_clauses,
                    "negation_flags": negation_flags,
                    "conflict_status": "none",
                    "selected_intent": "NONE",
                    "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                }
            return {
                "decision": "EXECUTE" if chosen["confidence"] >= 0.34 else "CLARIFY",
                "reason": "positive_clause_after_negated_clause",
                "speech_act": speech_act,
                "clauses": analyzed_clauses,
                "negation_flags": negation_flags,
                "conflict_status": "negated_plus_positive",
                "selected_intent": chosen["candidate_intent"],
                "confidence": chosen["confidence"],
                "method": chosen["method"],
                "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

        # If a clause was negated and no valid positive clause remains (e.g. "Hold on, do not X"), reject safely
        if negation_flags and not valid_pos:
            return {
                "decision": "REJECT",
                "reason": "negated_command",
                "speech_act": speech_act,
                "clauses": analyzed_clauses,
                "negation_flags": negation_flags,
                "conflict_status": "none",
                "selected_intent": "NONE",
                "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

    # 4. Single positive clause evaluation
    target = positive_clauses[0]
    if target["grounding_issue"] in ("out_of_domain", "out_of_domain_keyword_collision", "missing_language_switch_cue", "missing_navigation_cue"):
        return {
            "decision": "REJECT",
            "reason": target["grounding_issue"],
            "speech_act": speech_act,
            "clauses": analyzed_clauses,
            "negation_flags": negation_flags,
            "conflict_status": "none",
            "selected_intent": "UNKNOWN",
            "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    if target["grounding_issue"] == "ambiguous_bare_phrase":
        return {
            "decision": "CLARIFY",
            "reason": "ambiguous_bare_phrase",
            "speech_act": speech_act,
            "clauses": analyzed_clauses,
            "negation_flags": negation_flags,
            "conflict_status": "none",
            "selected_intent": target["candidate_intent"],
            "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    return {
        "decision": "PENDING_CLASSIFICATION",
        "reason": "safety_checks_passed",
        "speech_act": speech_act,
        "clauses": analyzed_clauses,
        "negation_flags": negation_flags,
        "conflict_status": "none",
        "selected_intent": target["candidate_intent"],
        "confidence": target["confidence"],
        "margin": target["margin"],
        "method": target["method"],
        "safety_analysis_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }
