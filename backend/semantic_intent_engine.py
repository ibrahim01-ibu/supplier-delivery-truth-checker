"""Low-Latency Tamil, Tamlish, and English Semantic Voice Intent Engine.

Architecture:
1. Bilingual & Morphological Normalizer: normalizes Tamil script, Romanized Tamil
   (Tamlish), ASR spelling variants, and code-mixed phrases into canonical semantic
   tokens without corrupting record IDs (e.g. PO-105 vs standalone 'ku po').
2. Cached TF-IDF + Character N-Gram Cosine Classifier: precomputes normalized
   prototype vectors once at startup (<1 ms per query, zero remote LLM calls).
3. Slot & Context Resolver: resolves latest/previous/next/today/yesterday/specific
   GRNs and anaphoric follow-ups ("adha open pannu", "next one kaatu") against
   actual database records.
4. Confidence & Allowlist Policy: high confidence executes allowlisted actions,
   medium/ambiguous confidence asks clarification, low confidence refuses safely.
5. Adaptive Learning Store: records user-confirmed corrections only, prevents
   duplicate or contradictory examples, and updates cached vectors live.
"""
import json
import logging
import math
import os
import re
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from backend.voice_safety_layer import evaluate_safety_policy
except ImportError:
    from voice_safety_layer import evaluate_safety_policy

logger = logging.getLogger("sdtc.semantic_intent")

LEARNED_EXAMPLES_PATH = Path(__file__).resolve().parent / "learned_intent_examples.json"

# Strict allowlisted canonical intents
ALLOWED_INTENTS = frozenset({
    "OPEN_LATEST_GRN",
    "OPEN_DELIVERY_HISTORY",
    "DOWNLOAD_LATEST_REPORT",
    "PRINT_REPORT",
    "OPEN_DASHBOARD",
    "OPEN_SUPPLIERS",
    "OPEN_PURCHASE_ORDERS",
    "OPEN_INVOICES",
    "OPEN_SETTINGS",
    "OPEN_IMPACT",
    "OPEN_RECEIVING",
    "START_NEW_RECEIVING",
    "CANCEL_CURRENT_OPERATION",
    "HELP",
    "SET_THEME_DARK",
    "SET_THEME_LIGHT",
    "SET_THEME_SYSTEM",
    "SET_LANGUAGE_TAMIL",
    "SET_LANGUAGE_ENGLISH",
    "START_LISTENING",
    "STOP_LISTENING",
    "REPEAT",
    "GO_BACK",
})

# Canonical semantic prototypes (kept distinct from held-out test paraphrases)
INTENT_PROTOTYPES: Dict[str, List[str]] = {
    "OPEN_LATEST_GRN": [
        "open latest grn",
        "show latest grn",
        "view recent goods received note",
        "கடைசி grn திற",
        "கடைசி grn காட்டு",
        "samibathiya grn open",
        "last grn view",
        "grn report screen open",
        "go to grn page",
        "open grn screen",
        "previous grn open",
        "show recent grn",
        "latest grn report show",
    ],
    "OPEN_DELIVERY_HISTORY": [
        "open delivery history",
        "show recent deliveries",
        "view all deliveries",
        "டெலிவரி வரலாறு காட்டு",
        "டெலிவரி ஹிஸ்டரி",
        "deliveries page open",
        "past delivery list show",
        "vantha saraku details show",
    ],
    "DOWNLOAD_LATEST_REPORT": [
        "download latest report",
        "download the grn report",
        "save this delivery report",
        "கடைசி ரிப்போர்ட் டவுன்லோட்",
        "grn report save",
        "report file download",
        "latest grn pdf html download",
        "last grn download",
        "save latest report file",
    ],
    "PRINT_REPORT": [
        "print the grn report",
        "print latest report",
        "பிரிண்ட் ரிப்போர்ட்",
        "report print",
    ],
    "OPEN_DASHBOARD": [
        "open home",
        "go to dashboard",
        "return home",
        "முகப்பு பக்கம்",
        "home screen open",
        "main dashboard",
        "home page show",
        "start page open",
        "main home go",
        "dashboard page open",
        "main screen",
    ],
    "OPEN_SUPPLIERS": [
        "add a new supplier",
        "create supplier",
        "open suppliers",
        "சப்ளையர் சேர்",
        "puthu supplier add",
        "create supplier record",
        "supplier entry screen",
        "supplier details create",
        "register new supplier",
        "add supplier screen",
        "supplier form open",
    ],
    "OPEN_PURCHASE_ORDERS": [
        "create a purchase order",
        "add purchase order",
        "new purchase order",
        "po create",
        "purchase order உருவாக்கு",
        "puthu po podu",
        "po entry screen",
        "purchase order page open",
        "new po record",
        "po form open",
        "po creation screen",
    ],
    "OPEN_INVOICES": [
        "add supplier invoice",
        "register invoice",
        "create invoice",
        "இன்வாய்ஸ் சேர்",
        "invoice save",
        "bill entry open",
        "create invoice record",
        "add new invoice",
        "enter new supplier invoice",
        "invoice form open",
    ],
    "OPEN_SETTINGS": [
        "open settings",
        "go to settings",
        "settings page",
        "அமைப்புகள்",
        "செட்டிங்ஸ் திற",
        "preferences page",
        "voice settings screen",
        "application preferences",
    ],
    "OPEN_IMPACT": [
        "open impact page",
        "open impact",
        "show milestones",
        "தாக்கம்",
    ],
    "OPEN_RECEIVING": [
        "open receiving",
        "open receive",
        "go to receiving",
        "ரிசீவிங்",
    ],
    "START_NEW_RECEIVING": [
        "start receiving",
        "start voice receiving",
        "begin receiving",
        "சரக்கு எடுக்கலாம்",
        "ரிசீவிங் தொடங்கு",
        "puthu delivery check start",
        "new goods receiving start",
        "latest goods receiving start",
        "start receiving check",
    ],
    "CANCEL_CURRENT_OPERATION": [
        "cancel",
        "cancel current operation",
        "never mind",
        "close this",
        "ரத்து",
        "வேண்டாம் விடு",
    ],
    "HELP": [
        "help",
        "what can i say",
        "available commands",
        "உதவி",
        "enna sollanum help",
        "help page show",
        "voice command guide",
        "command list show",
    ],
    "SET_THEME_DARK": [
        "switch to dark mode",
        "enable dark theme",
        "டார்க் மோடு",
    ],
    "SET_THEME_LIGHT": [
        "switch to light mode",
        "enable light theme",
        "லைட் மோடு",
    ],
    "SET_THEME_SYSTEM": [
        "use system theme",
        "system mode",
    ],
    "SET_LANGUAGE_TAMIL": [
        "change language to tamil",
        "switch to tamil",
        "தமிழ் மொழி",
    ],
    "SET_LANGUAGE_ENGLISH": [
        "change language to english",
        "switch to english",
        "ஆங்கிலம்",
    ],
    "START_LISTENING": [
        "start listening",
        "resume listening",
        "கேள்",
    ],
    "STOP_LISTENING": [
        "stop listening",
        "mute microphone",
        "stop mic",
        "நிறுத்து",
    ],
    "REPEAT": [
        "repeat that",
        "say again",
        "மீண்டும் கூறு",
    ],
    "GO_BACK": [
        "go back",
        "previous page",
        "பின்னால் போ",
    ],
}

# Tamil Unicode & Tamlish multi-word phrase normalizations (applied carefully)
# Note: Python \b fails around Tamil combining vowel signs, so Tamil Unicode
# patterns use whitespace/boundary-aware lookarounds instead of \b.
_PHRASE_NORMALIZATIONS: List[Tuple[str, str]] = [
    (r"\bedut[h]?u\s*k[uo]du\b", "download"),
    (r"\bedut[h]?uk[uo]du\b", "download"),
    (r"(?:^|(?<=\s))எடுத்துக்?\s*கொடு(?=\s|$)", "download"),
    (r"(?:^|(?<=\s))டவுன்லோட்\s*பண்ணு(?:ங்க|டு)?(?=\s|$)", "download"),
    (r"\bpannidu\b|\bpanidu\b|\bpannunga\b|\bpannu\b|\bpanu\b|\bpannungo\b|\bpanna\b", "do"),
    (r"\bthora\b|\bthira\b|\btira\b|\bthorandhu\b|\bthirandhu\b", "open"),
    (r"\bkaatu\b|\bkattu\b|\bkaattu\b|\bkaami\b|\bkamichu\b", "show"),
    (r"\bkadaisi\b|\bkadasi\b|\bkadisi\b|\bkadesi\b|\bsamibathiya\b|\blatst\b", "latest"),
    (r"\badutha\b", "next"),
    (r"\bmunthaiya\b|\bpona\b", "previous"),
    (r"\binnaiku\b|\bindru\b", "today"),
    (r"\bnethu\b|\bnetru\b", "yesterday"),
    (r"\bathai\b|\badha\b|\bathu\b|\bidha\b|\bithai\b|\badhu\b", "that_ref"),
    (r"\bdelivery\s+details\b", "delivery history"),
    # Common Tamlish / ASR spelling variants
    (r"\bdeliveri\b|\bdelivry\b|\bdelivris\b", "delivery"),
    (r"\bhistry\b", "history"),
    (r"\bdetals\b", "details"),
    (r"\bripot\b", "report"),
    (r"\bdownlod\b", "download"),
    (r"\bsetings\b|\bseting\b", "settings"),
    (r"\bpej\b", "page"),
    (r"\bhohm\b|\bhom\b", "home"),
    (r"\bsaplayar\b", "supplier"),
    (r"\binvoys\b", "invoice"),
    (r"\bregistar\b", "register"),
    (r"\bpuchase\b", "purchase"),
    (r"\bordar\b", "order"),
    (r"\bcriyat\b", "create"),
    (r"\bresiving\b", "receiving"),
    (r"\bstrat\b", "start"),
    (r"\bkansal\b", "cancel"),
    (r"\bhelpp\b", "help"),
    # Tamil Unicode stems (suffix-tolerant)
    (r"(?:^|(?<=\s))கடைசி(?=\s|$)|(?:^|(?<=\s))சமீபத்திய(?=\s|$)|(?:^|(?<=\s))புதிய(?=\s|$)", "latest"),
    (r"(?:^|(?<=\s))காட்டு(?:ங்க)?(?=\s|$)|(?:^|(?<=\s))காமி(?:ங்க)?(?=\s|$)", "show"),
    (r"(?:^|(?<=\s))திற(?:ங்க)?(?=\s|$)|(?:^|(?<=\s))தொற(?:ங்க)?(?=\s|$)", "open"),
    (r"(?:^|(?<=\s))டவுன்லோட்\S*(?=\s|$)|(?:^|(?<=\s))இறக்கு\S*(?=\s|$)|(?:^|(?<=\s))சேமித்து(?:\s+கொடு)?(?=\s|$)", "download"),
    (r"\bdeliveries\b", "delivery"),
    (r"\bfile\s+save\b", "download"),
    (r"\bvendor\b", "supplier"),
    (r"\bpreferences\b|\bconfiguration\b", "settings"),
    (r"\bthodangu\b", "start"),
    (r"\bbill\b", "invoice"),
    (r"\bfresh\b|\bputhu\b", "new"),
    (r"\bnewest\b|\brecent\b", "latest"),
    (r"\bexport\b|\bfetch\b", "download"),
    (r"\bdisplay\b", "show"),
    (r"\bbring\s+up\b", "open"),
    (r"\blog\b", "history"),
    (r"(?:^|(?<=\s))பில்\S*(?=\s|$)", "invoice"),
    (r"(?:^|(?<=\s))ஆர்டர்\S*(?=\s|$)", "purchase order"),
    (r"(?:^|(?<=\s))பக்கம்(?=\s|$)", "page"),
    (r"(?:^|(?<=\s))ஹோம்(?=\s|$)", "home"),
    (r"(?:^|(?<=\s))ஸ்கிரீன்(?=\s|$)|(?:^|(?<=\s))திரை(?=\s|$)", "screen"),
    (r"(?:^|(?<=\s))சரிபார்ப்பு(?=\s|$)", "receiving"),
    (r"(?:^|(?<=\s))சரக்கு(?=\s|$)", "goods"),
    (r"(?:^|(?<=\s))தொடங்கு(?:ங்க)?(?=\s|$)", "start"),
    (r"(?:^|(?<=\s))கட்டளைகள்\S*(?=\s|$)", "help commands"),
    (r"(?:^|(?<=\s))சேர்(?:க்கும்)?(?=\s|$)", "add"),
    (r"(?:^|(?<=\s))போட(?=\s|$)", "create"),
    (r"(?:^|(?<=\s))ரிப்போர்ட்\S*(?=\s|$)|(?:^|(?<=\s))அறிக்கை\S*(?=\s|$)", "report"),
    (r"(?:^|(?<=\s))டெலிவரி\S*(?=\s|$)", "delivery"),
    (r"(?:^|(?<=\s))வரலாறு\S*(?=\s|$)|(?:^|(?<=\s))ஹிஸ்டரி\S*(?=\s|$)|(?:^|(?<=\s))விவரங்கள்\S*(?=\s|$)|(?:^|(?<=\s))பட்டியல்\S*(?=\s|$)", "history"),
    (r"(?:^|(?<=\s))முகப்பு\S*(?=\s|$)", "home"),
    (r"(?:^|(?<=\s))அமைப்புகள்\S*(?=\s|$)|(?:^|(?<=\s))செட்டிங்ஸ்\S*(?=\s|$)", "settings"),
    (r"(?:^|(?<=\s))சப்ளையர்\S*(?=\s|$)", "supplier"),
    (r"(?:^|(?<=\s))இன்வாய்ஸ்\S*(?=\s|$)", "invoice"),
    (r"(?:^|(?<=\s))உதவி(?=\s|$)", "help"),
    (r"(?:^|(?<=\s))ரத்து(?=\s|$)", "cancel"),
    (r"(?:^|(?<=\s))நிறுத்து(?=\s|$)", "stop"),
    (r"(?:^|(?<=\s))பிரிண்ட்\S*(?=\s|$)", "print"),
    (r"(?:^|(?<=\s))சேர்க்கணும்(?=\s|$)|(?:^|(?<=\s))உருவாக்கணும்(?=\s|$)|(?:^|(?<=\s))பதிவு(?=\s|$)", "add"),
    (r"(?:^|(?<=\s))ஆரம்பி\S*(?=\s|$)", "start"),
    (r"(?:^|(?<=\s))சரக்கு\s*எடுக்கலாம்(?=\s|$)|(?:^|(?<=\s))ரிசீவிங்\s*தொடங்கு(?=\s|$)", "start receiving"),
    (r"(?:^|(?<=\s))ரிசீவிங்\S*(?=\s|$)", "receiving"),
    (r"(?:^|(?<=\s))டார்க்\s*மோடு(?=\s|$)", "dark mode"),
    (r"(?:^|(?<=\s))லைட்\s*மோடு(?=\s|$)", "light mode"),
    (r"(?:^|(?<=\s))தமிழ்\s*மொழி(?=\s|$)", "tamil language"),
    (r"(?:^|(?<=\s))ஆங்கிலம்(?=\s|$)", "english language"),
    (r"(?:^|(?<=\s))மீண்டும்\s*கூறு(?=\s|$)", "repeat"),
    (r"(?:^|(?<=\s))பின்னால்\s*போ(?=\s|$)", "go back"),
]

# Contextual "po" ("go") only after directional particle "ku po" (never touches "PO 105" or "PO-")
_DIRECTIONAL_GO_RE = re.compile(r"\b(ku|kku)\s+po\b")
_TAMIL_PARTICLES_RE = re.compile(r"(?:^|(?<=\s))(?:ah|uh|eh|ku|kku|la|le|ellam|ella|namma|oru|andha|indha|thaan|ஐ)(?=\s|$)")


def normalize_bilingual_command(transcript: str) -> str:
    """Normalize Tamil, Tamlish, and English text while preserving record IDs."""
    raw = unicodedata.normalize("NFC", (transcript or "")).strip().lower()
    if not raw:
        return ""
    text = re.sub(r"[.!?,।\"']+", " ", raw)
    text = re.sub(r"\s+", " ", text).strip()

    # Apply directional 'ku po' -> 'go' before particle stripping, preserving PO-105
    text = _DIRECTIONAL_GO_RE.sub(" go", text)

    for pattern, repl in _PHRASE_NORMALIZATIONS:
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)

    text = _TAMIL_PARTICLES_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _featurize(norm_text: str) -> Counter:
    """Extract weighted word unigrams/bigrams and character 3-5 grams."""
    feats: Counter = Counter()
    if not norm_text:
        return feats
    tokens = norm_text.split()
    for tok in tokens:
        feats[f"w:{tok}"] += 2.0
    for i in range(len(tokens) - 1):
        feats[f"bg:{tokens[i]}_{tokens[i+1]}"] += 2.2
    padded = f" {norm_text} "
    for n in (3, 4, 5):
        if len(padded) >= n:
            for i in range(len(padded) - n + 1):
                feats[f"c{n}:{padded[i:i+n]}"] += 0.45
    return feats


class SemanticIntentClassifier:
    """Fast local-first cached TF-IDF cosine classifier for multilingual intents."""

    def __init__(self, learned_path: Optional[Path] = None):
        self._use_db = learned_path is None
        self.learned_path = learned_path or LEARNED_EXAMPLES_PATH
        self._idf: Dict[str, float] = {}
        self._vectors: List[Tuple[str, Dict[str, float], float, str]] = []
        self._learned_examples: List[Dict[str, str]] = []
        self.rebuild_index()

    def _load_learned_examples(self) -> List[Dict[str, str]]:
        if self._use_db:
            try:
                from backend import database as db_mod
                if db_mod._SessionLocal is not None:
                    with db_mod._SessionLocal() as session:
                        rows = session.query(db_mod.LearnedIntentExample).all()
                        out: List[Dict[str, str]] = []
                        for r in rows:
                            if r.intent in ALLOWED_INTENTS and r.text:
                                out.append({"normalized_text": r.text, "intent": r.intent})
                        if out:
                            return out
            except Exception as exc:
                logger.warning("Could not load learned intent examples from DB: %s", exc)
        if not self.learned_path.exists():
            return []
        try:
            data = json.loads(self.learned_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [
                    x for x in data
                    if isinstance(x, dict)
                    and x.get("intent") in ALLOWED_INTENTS
                    and x.get("normalized_text")
                ]
        except Exception as exc:
            logger.warning("Could not load learned intent examples: %s", exc)
        return []

    def _save_learned_examples(self) -> None:
        if self._use_db:
            try:
                from backend import database as db_mod
                if db_mod._SessionLocal is not None:
                    import uuid
                    with db_mod._SessionLocal() as session:
                        session.query(db_mod.LearnedIntentExample).delete()
                        for item in self._learned_examples:
                            norm = item.get("normalized_text")
                            intent = item.get("intent")
                            if norm and intent in ALLOWED_INTENTS:
                                session.add(
                                    db_mod.LearnedIntentExample(
                                        id=str(uuid.uuid4()),
                                        text=norm,
                                        intent=intent,
                                    )
                                )
                        session.commit()
                    return
            except Exception as exc:
                logger.warning("Could not save learned intent examples to DB: %s", exc)
        self.learned_path.parent.mkdir(parents=True, exist_ok=True)
        self.learned_path.write_text(
            json.dumps(self._learned_examples, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def rebuild_index(self) -> None:
        self._learned_examples = self._load_learned_examples()
        docs: List[Tuple[str, Counter, str]] = []
        df: Counter = Counter()

        for intent, phrases in INTENT_PROTOTYPES.items():
            for p in phrases:
                norm = normalize_bilingual_command(p)
                feats = _featurize(norm)
                docs.append((intent, feats, "semantic_prototype"))
                for k in feats.keys():
                    df[k] += 1

        for item in self._learned_examples:
            norm = normalize_bilingual_command(item["normalized_text"])
            feats = _featurize(norm)
            docs.append((item["intent"], feats, "adaptive_learned"))
            for k in feats.keys():
                df[k] += 1

        n_docs = max(1, len(docs))
        self._idf = {k: math.log((n_docs + 1.0) / (cnt + 1.0)) + 1.0 for k, cnt in df.items()}

        self._vectors = []
        for intent, feats, source in docs:
            vec = {k: v * self._idf.get(k, 1.0) for k, v in feats.items()}
            norm_val = math.sqrt(sum(val * val for val in vec.values())) or 1.0
            self._vectors.append((intent, vec, norm_val, source))

    def classify(self, norm_text: str) -> Dict[str, Any]:
        if not norm_text:
            return {
                "intent": "EMPTY",
                "confidence": 0.0,
                "runner_up_intent": None,
                "runner_up_confidence": 0.0,
                "method": "empty",
            }

        q_feats = _featurize(norm_text)
        q_vec = {k: v * self._idf.get(k, 1.0) for k, v in q_feats.items()}
        q_norm = math.sqrt(sum(val * val for val in q_vec.values())) or 1.0

        best_per_intent: Dict[str, Tuple[float, str]] = {}
        for intent, p_vec, p_norm, source in self._vectors:
            dot = sum(q_val * p_vec.get(k, 0.0) for k, q_val in q_vec.items())
            sim = dot / (q_norm * p_norm)
            prev = best_per_intent.get(intent)
            if prev is None or sim > prev[0]:
                best_per_intent[intent] = (sim, source)

        ranked = sorted(best_per_intent.items(), key=lambda kv: kv[1][0], reverse=True)
        top_intent, (top_score, top_src) = ranked[0]
        second_intent, (second_score, _) = ranked[1] if len(ranked) > 1 else (None, (0.0, ""))

        return {
            "intent": top_intent,
            "confidence": round(float(top_score), 4),
            "runner_up_intent": second_intent,
            "runner_up_confidence": round(float(second_score), 4),
            "margin": round(float(top_score - second_score), 4),
            "method": top_src,
        }

    def record_confirmed_correction(
        self,
        original_transcript: str,
        corrected_intent: str,
        confirmed: bool = False,
    ) -> Dict[str, Any]:
        """Safely store a user-confirmed correction, rejecting unconfirmed/duplicate/contradictory entries."""
        if not confirmed:
            return {"stored": False, "reason": "unconfirmed_prediction_rejected"}
        if corrected_intent not in ALLOWED_INTENTS:
            return {"stored": False, "reason": "intent_not_allowlisted"}

        norm = normalize_bilingual_command(original_transcript)
        if not norm:
            return {"stored": False, "reason": "empty_transcript"}

        for existing in self._learned_examples:
            if existing["normalized_text"] == norm:
                if existing["intent"] == corrected_intent:
                    return {"stored": False, "reason": "duplicate_example"}
                # Replace contradictory prior label only when explicitly confirmed
                existing["intent"] = corrected_intent
                existing["original_transcript"] = original_transcript.strip()
                self._save_learned_examples()
                self.rebuild_index()
                return {"stored": True, "updated_contradiction": True, "normalized_text": norm, "intent": corrected_intent}

        self._learned_examples.append({
            "original_transcript": original_transcript.strip(),
            "normalized_text": norm,
            "intent": corrected_intent,
        })
        self._save_learned_examples()
        self.rebuild_index()
        return {"stored": True, "normalized_text": norm, "intent": corrected_intent}


# Module-level cached classifier & short-lived conversation context
_CLASSIFIER_INSTANCE: Optional[SemanticIntentClassifier] = None
CONVERSATION_CONTEXT: Dict[str, Dict[str, Any]] = {}


def get_semantic_classifier() -> SemanticIntentClassifier:
    global _CLASSIFIER_INSTANCE
    if _CLASSIFIER_INSTANCE is None:
        _CLASSIFIER_INSTANCE = SemanticIntentClassifier()
    return _CLASSIFIER_INSTANCE


def extract_slots(raw_text: str, norm_text: str) -> Dict[str, Any]:
    """Extract temporal, ordinal, anaphoric, and record-ID slots."""
    raw_lower = (raw_text or "").lower()
    slots: Dict[str, Any] = {
        "temporal": None,
        "ordinal": None,
        "has_anaphora": "that_ref" in norm_text.split(),
        "grn_token": None,
        "po_token": None,
    }
    if any(k in norm_text.split() for k in ("latest", "last", "recent")):
        slots["ordinal"] = "latest"
    elif "previous" in norm_text.split():
        slots["ordinal"] = "previous"
    elif "next" in norm_text.split():
        slots["ordinal"] = "next"

    if "today" in norm_text.split():
        slots["temporal"] = "today"
    elif "yesterday" in norm_text.split():
        slots["temporal"] = "yesterday"

    m_grn = re.search(r"\bgrn[-_\s]?(?=[a-z0-9-]*\d)[a-z0-9-]{4,}\b", raw_lower)
    if m_grn:
        slots["grn_token"] = m_grn.group(0).upper()
    m_po = re.search(r"\bpo[-_\s]?([0-9]+)\b", raw_lower)
    if m_po:
        slots["po_token"] = f"PO-{m_po.group(1)}"
    return slots


def update_conversation_context(
    context_key: str,
    intent: Optional[str] = None,
    grn_id: Optional[str] = None,
    grn_number: Optional[str] = None,
    grn_index: Optional[int] = None,
    page: Optional[str] = None,
) -> None:
    ctx = CONVERSATION_CONTEXT.setdefault(context_key, {})
    if intent:
        ctx["last_intent"] = intent
    if grn_id is not None:
        ctx["last_grn_id"] = grn_id
    if grn_number is not None:
        ctx["last_grn_number"] = grn_number
    if grn_index is not None:
        ctx["last_grn_index"] = grn_index
    if page:
        ctx["last_page"] = page
    ctx["updated_at"] = time.monotonic()


def interpret_semantic_intent(
    transcript: str,
    context_key: str = "global",
) -> Dict[str, Any]:
    """Run normalization + cached semantic classification + slot/context extraction."""
    t_norm0 = time.perf_counter()
    norm_text = normalize_bilingual_command(transcript)
    normalization_ms = round((time.perf_counter() - t_norm0) * 1000.0, 3)

    slots = extract_slots(transcript, norm_text)
    ctx = CONVERSATION_CONTEXT.get(context_key, {})
    has_ctx = bool(
        ctx.get("last_grn_id")
        or ctx.get("last_intent") in ("OPEN_LATEST_GRN", "OPEN_DELIVERY_HISTORY", "DOWNLOAD_LATEST_REPORT")
    )

    safety = evaluate_safety_policy(
        raw_transcript=transcript,
        norm_fn=normalize_bilingual_command,
        classify_fn=lambda n_txt: get_semantic_classifier().classify(n_txt),
        has_context_entity=has_ctx,
    )

    t_cls0 = time.perf_counter()
    cls_res = get_semantic_classifier().classify(norm_text)
    classification_ms = round((time.perf_counter() - t_cls0) * 1000.0, 3)

    intent = cls_res["intent"]
    confidence = cls_res["confidence"]
    margin = cls_res.get("margin", 0.0)
    method = cls_res["method"]

    # Safety-first gating: REJECT / CLARIFY from speech-act, negation, conflict, or domain check
    if safety["decision"] == "REJECT":
        policy = "low_empty" if safety["reason"] == "empty" else "low_reject"
        final_intent = "EMPTY" if safety["reason"] == "empty" else "UNKNOWN"
        return {
            "raw_transcript": transcript,
            "normalized_transcript": norm_text,
            "semantic_intent": final_intent,
            "runner_up_intent": cls_res.get("runner_up_intent"),
            "confidence": confidence,
            "margin": margin,
            "classification_method": method,
            "policy_decision": policy,
            "safety_decision": "REJECT",
            "safety_metadata": safety,
            "slots": slots,
            "timings": {
                "normalization_ms": normalization_ms,
                "classification_ms": classification_ms,
                "safety_analysis_ms": safety["safety_analysis_ms"],
            },
        }

    if safety["decision"] == "CLARIFY":
        selected = safety.get("selected_intent") or intent
        return {
            "raw_transcript": transcript,
            "normalized_transcript": norm_text,
            "semantic_intent": selected,
            "runner_up_intent": cls_res.get("runner_up_intent"),
            "confidence": confidence,
            "margin": margin,
            "classification_method": method,
            "policy_decision": "medium_clarify",
            "safety_decision": "CLARIFY",
            "safety_metadata": safety,
            "slots": slots,
            "timings": {
                "normalization_ms": normalization_ms,
                "classification_ms": classification_ms,
                "safety_analysis_ms": safety["safety_analysis_ms"],
            },
        }

    if safety["decision"] == "EXECUTE" and safety.get("selected_intent"):
        return {
            "raw_transcript": transcript,
            "normalized_transcript": norm_text,
            "semantic_intent": safety["selected_intent"],
            "runner_up_intent": cls_res.get("runner_up_intent"),
            "confidence": safety.get("confidence", confidence),
            "margin": max(margin, 0.05),
            "classification_method": safety.get("method", method),
            "policy_decision": "high_execute",
            "safety_decision": "EXECUTE",
            "safety_metadata": safety,
            "slots": slots,
            "timings": {
                "normalization_ms": normalization_ms,
                "classification_ms": classification_ms,
                "safety_analysis_ms": safety["safety_analysis_ms"],
            },
        }

    # Resolve anaphoric follow-ups ("that_ref" -> open/download/next)
    if slots["has_anaphora"] or slots["ordinal"] == "next":
        if "download" in norm_text and (ctx.get("last_grn_id") or ctx.get("last_intent") in ("OPEN_LATEST_GRN", "OPEN_DELIVERY_HISTORY", "DOWNLOAD_LATEST_REPORT")):
            intent = "DOWNLOAD_LATEST_REPORT"
            confidence = max(confidence, 0.72)
            method = "context_anaphora"
        elif ("open" in norm_text or "show" in norm_text or slots["ordinal"] == "next") and (ctx.get("last_grn_id") or ctx.get("last_intent") in ("OPEN_LATEST_GRN", "OPEN_DELIVERY_HISTORY")):
            intent = "OPEN_LATEST_GRN"
            confidence = max(confidence, 0.72)
            method = "context_anaphora"

    # Confidence policy
    HIGH_CONF = 0.36
    MED_CONF = 0.22
    MIN_MARGIN = 0.035

    if intent == "EMPTY":
        policy = "low_empty"
        safety_decision = "REJECT"
    elif confidence >= HIGH_CONF and (margin >= MIN_MARGIN or method in ("adaptive_learned", "context_anaphora")):
        policy = "high_execute"
        safety_decision = "EXECUTE"
    elif confidence >= MED_CONF:
        policy = "medium_clarify"
        safety_decision = "CLARIFY"
    else:
        policy = "low_reject"
        safety_decision = "REJECT"

    return {
        "raw_transcript": transcript,
        "normalized_transcript": norm_text,
        "semantic_intent": intent if policy != "low_reject" else "UNKNOWN",
        "runner_up_intent": cls_res.get("runner_up_intent"),
        "confidence": confidence,
        "margin": margin,
        "classification_method": method,
        "policy_decision": policy,
        "safety_decision": safety_decision,
        "safety_metadata": safety,
        "slots": slots,
        "timings": {
            "normalization_ms": normalization_ms,
            "classification_ms": classification_ms,
            "safety_analysis_ms": safety["safety_analysis_ms"],
        },
    }
