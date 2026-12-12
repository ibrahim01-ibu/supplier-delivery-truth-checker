"""Production-Grade Tamil, Indian English, and Tanglish Voice Normalization & Extraction Engine.

Preserves raw transcripts for audit while normalizing:
- Tamil Unicode script (including regional/colloquial forms & agglutinative suffixes)
- Romanized Tamil (Tanglish)
- Indian English & business/warehouse vocabulary
- Code-mixed Tamil-English sentences (e.g., "50 bag வந்திருக்கு, அதுல 5 damage",
  "Invoiceல 60 இருக்கு, POல 50 தான்")

Deterministic rule-based extraction with explicit confidence scoring and ambiguity
detection so uncertain quantities trigger clarification instead of silent guessing.
"""
import re
from typing import Dict, Any, Optional, Tuple, List

# ---------------------------------------------------------------------------
# 1. Numeral Dictionaries (Tamil Unicode, Romanized Tanglish, English)
# ---------------------------------------------------------------------------

TAMIL_NUMERALS: Dict[str, float] = {
    "பூஜ்ஜியம்": 0, "சுழியம்": 0, "சைபர்": 0, "ஒன்னும்": 0,
    "ஒன்று": 1, "ஒன்னு": 1, "ஒரு": 1, "ஒண்ணு": 1,
    "இரண்டு": 2, "ரெண்டு": 2, "இரு": 2,
    "மூன்று": 3, "மூணு": 3,
    "நான்கு": 4, "நாலு": 4,
    "ஐந்து": 5, "அஞ்சு": 5,
    "ஆறு": 6,
    "ஏழு": 7,
    "எட்டு": 8,
    "ஒன்பது": 9, "ஒம்போது": 9,
    "பத்து": 10,
    "பதினொன்று": 11, "பதினொன்னு": 11, "பதினொண்ணு": 11,
    "பன்னிரண்டு": 12, "பன்னண்டு": 12, "பன்னெண்டு": 12,
    "பதின்மூன்று": 13, "பதின்மூணு": 13,
    "பதினான்கு": 14, "பதினாலு": 14,
    "பதினைந்து": 15, "பதினஞ்சு": 15,
    "பதினாறு": 16,
    "பதினேழு": 17,
    "பதினெட்டு": 18,
    "பத்தொன்பது": 19, "பத்தொம்போது": 19,
    "இருபது": 20, "இருவது": 20,
    "முப்பது": 30,
    "நாற்பது": 40, "நாப்பது": 40,
    "ஐம்பது": 50, "அம்பது": 50,
    "அறுபது": 60,
    "எழுபது": 70,
    "எண்பது": 80,
    "தொண்ணூறு": 90,
    "நூறு": 100, "இருநூறு": 200, "முந்நூறு": 300, "நானூறு": 400, "ஐந்நூறு": 500,
    "ஆயிரம்": 1000,
}

TAMIL_COMPOUND_TENS: Dict[str, int] = {
    "இருபத்தி": 20, "இருவத்தி": 20, "இருபத்த": 20, "இருவத்த": 20,
    "முப்பத்தி": 30, "முப்பத்த": 30,
    "நாற்பத்தி": 40, "நாப்பத்தி": 40, "நாற்பத்த": 40, "நாப்பத்த": 40,
    "ஐம்பத்தி": 50, "அம்பத்தி": 50, "ஐம்பத்த": 50, "அம்பத்த": 50,
    "அறுபத்தி": 60, "அறுபத்த": 60,
    "எழுபத்தி": 70, "எழுபத்த": 70,
    "எண்பத்தி": 80, "எண்பத்த": 80,
    "தொண்ணூற்றி": 90, "தொண்ணூத்த": 90, "தொண்ணூத்தி": 90,
}

TANGLISH_NUMERALS: Dict[str, float] = {
    "zero": 0, "pujjiyam": 0, "onnum": 0,
    "onnu": 1, "onru": 1, "ondu": 1, "oru": 1,
    "rendu": 2, "irandu": 2, "iruv": 2,
    "moonu": 3, "moonru": 3, "munu": 3,
    "naalu": 4, "naanku": 4, "nangu": 4, "nalu": 4,
    "anju": 5, "aindhu": 5, "ainthu": 5, "anchu": 5,
    "aaru": 6, "aru": 6,
    "ezhu": 7, "yelu": 7, "elu": 7,
    "ettu": 8,
    "onbadhu": 9, "ombathu": 9, "ombodhu": 9, "onpathu": 9,
    "paththu": 10, "pathu": 10,
    "padhinonnu": 11, "pathinonnu": 11,
    "pannendu": 12, "pannirendu": 12, "pannandu": 12,
    "padhimoonu": 13, "pathimoonu": 13,
    "padhinaalu": 14, "pathinaalu": 14,
    "padhinanju": 15, "pathinanju": 15,
    "padhinaaru": 16, "pathinaaru": 16,
    "padhinezh": 17, "padhinezhu": 17, "pathinezhu": 17,
    "padhinettu": 18, "pathinettu": 18,
    "paththonbadhu": 19, "pathonbadhu": 19,
    "iruvadhu": 20, "irupathu": 20, "iruvathu": 20,
    "muppadhu": 30, "muppathu": 30,
    "naappadhu": 40, "naarpadhu": 40, "nappadhu": 40, "nappathu": 40,
    "aimbadhu": 50, "ambathu": 50, "ambadhu": 50,
    "aruvadhu": 60, "arupathu": 60,
    "ezhuvadhu": 70, "elupathu": 70,
    "enbadhu": 80, "enpathu": 80,
    "thonnooru": 90, "thonnuru": 90,
    "nooru": 100, "nuru": 100,
    "irunooru": 200, "munnooru": 300, "naanooru": 400, "ainooru": 500,
    "aayiram": 1000,
}

TANGLISH_COMPOUND_TENS: Dict[str, int] = {
    "iruvathi": 20, "irupathi": 20, "iruvath": 20,
    "muppathi": 30, "muppath": 30,
    "naappathi": 40, "naapathi": 40, "nappathi": 40, "naarpathi": 40,
    "ambathi": 50, "aimbathi": 50, "ambath": 50,
    "aruvathi": 60, "arupathi": 60,
    "ezhuvathi": 70, "elupathi": 70,
    "enbathi": 80, "enpathi": 80,
    "thonnootri": 90, "thonnoothi": 90,
}

ENGLISH_NUMERALS: Dict[str, float] = {
    "zero": 0, "nil": 0, "none": 0,
    "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100, "thousand": 1000,
}

ENGLISH_COMPOUND_TENS: Dict[str, int] = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}

# ---------------------------------------------------------------------------
# 2. Units, Role Keywords & Intents
# ---------------------------------------------------------------------------

UNIT_MAPPINGS: Dict[str, str] = {
    "மூட்டை": "bag", "மூட்டைகள்": "bag", "மூட்ட": "bag", "சாக்கு": "bag",
    "mootai": "bag", "moota": "bag", "muttai": "bag", "bag": "bag", "bags": "bag",
    "கிலோ": "kg", "கிலோகிராம்": "kg", "kilo": "kg", "kg": "kg", "kgs": "kg", "kilogram": "kg",
    "பெட்டி": "box", "பெட்டிகள்": "box", "கார்டன்": "box",
    "petti": "box", "box": "box", "boxes": "box", "carton": "box", "cartons": "box",
    "பாக்கெட்": "packet", "பாக்கெட்டுகள்": "packet",
    "packet": "packet", "packets": "packet", "pack": "packet", "packs": "packet", "pkt": "packet",
    "லிட்டர்": "litre", "லி": "litre", "litre": "litre", "litres": "litre", "liter": "litre", "ltr": "litre",
    "எண்ணிக்கை": "piece", "பீஸ்": "piece", "piece": "piece", "pieces": "piece", "pcs": "piece", "nos": "piece",
    "டஜன்": "dozen", "dozen": "dozen",
}

AFFIRMATIVE_TERMS = {
    "yes", "yeah", "yep", "correct", "confirm", "confirmed", "right", "ok", "okay", "done", "proceed", "sure",
    "சரி", "ஆம்", "ஆமா", "ஆமாம்", "உறுதி", "கரெக்ட்", "சரிதான்", "முடிக்கலாம்", "ஓகே", "பண்ணுங்க",
    "sari", "seri", "aama", "aamam", "aamaa", "urudhi", "mudikkalam", "pannunga",
}

NEGATIVE_TERMS = {
    "no", "nope", "wrong", "cancel", "stop", "incorrect", "change", "correct it", "redo",
    "இல்லை", "இல்ல", "தவறு", "தப்பு", "வேண்டாம்", "நிறுத்து", "மாத்து", "மாத்துங்க", "சரியில்லை", "சரி இல்லை",
    "illa", "illai", "ille", "thappu", "thavaru", "vendaam", "vendam", "maathu", "maathunga", "sari illa",
}

# Negated affirmative phrases that must resolve to NEGATIVE, not AFFIRMATIVE
NEGATED_PHRASES = (
    "not ok", "not okay", "not right", "not correct", "not confirmed",
    "சரி இல்லை", "சரியில்லை", "சரி இல்ல", "கரெக்ட் இல்ல", "கரெக்ட் இல்லை",
    "sari illa", "sari illai", "seri illa", "correct illa", "ok illa",
)

DAMAGE_KEYWORDS = {
    "damage", "damaged", "damages", "broken", "defect", "defective", "waste",
    "spoiled", "torn", "leaking", "reject", "rejected", "crushed",
    "சேதம்", "சேதாரம்", "உடைந்த", "உடைந்தது", "உடைஞ்சு", "பழுது", "கெட்டுப்போனது",
    "கிழிஞ்சு", "டேமேஜ்", "ரிஜக்ட்", "ரிஜெக்ட்",
    "sedham", "odanja", "odanjiduchu", "pazhudhu", "ketta", "kizhinchu",
}

MISSING_KEYWORDS = {
    "missing", "short", "shortage", "less", "absent", "deficit",
    "காணவில்லை", "காணோம்", "வரல", "வரவில்லை", "கம்மி", "குறைவு", "மிஸ்ஸிங்", "ஷார்டேஜ்",
    "varala", "varavilla", "kaanom", "kammi", "kuraivu",
}

GOOD_KEYWORDS = {
    "good", "clean", "fine", "fresh", "intact", "usable", "accepted",
    "நல்லா", "நல்ல", "நல்லது", "நல்லாருக்கு", "சரியா",
    "nalla", "nalladhu", "nallarukku",
}

RECEIVED_KEYWORDS = {
    "received", "got", "arrived", "delivered", "came", "total", "vanthuchu", "vanthirukku",
    "vanthathu", "vandhuchu", "vandhirukku", "vandhathu", "irukku", "iruku", "kidaichadhu",
    "வந்தவை", "வந்தது", "வந்திருக்கு", "வந்துச்சு", "வந்தாச்சு", "எடுத்தது", "கிடைத்தது",
    "கிடைச்சது", "கிடைச்சுது", "டோட்டல்", "இருக்கு",
}

# Tamil agglutinative suffixes commonly attached to English/Tanglish words
TAMIL_CASE_SUFFIXES = (
    "லிருந்து", "யிலிருந்த", "இருந்து", "லேயே", "க்கு", "உக்கு", "ல", "ல்", "ஆ", "ஆக", "தான்", "ன்னு", "னு", "உம்", "யும்"
)


# ---------------------------------------------------------------------------
# 3. Normalization & Tokenization
# ---------------------------------------------------------------------------

def normalize_utterance(transcript: str) -> str:
    """Normalizes code-mixed Tamil-English transcripts while preserving original text separately.
    - Splits glued digit+unit or digit+word tokens ("50bag" -> "50 bag", "5damage" -> "5 damage")
    - Separates Tamil case suffixes attached to English/Roman words ("Invoiceல" -> "invoice ல", "POல" -> "po ல")
    - Strips punctuation noise while keeping hyphens in IDs like PO-101 / INV-8821
    """
    text = transcript.strip()

    # Separate digits glued to letters (Latin or Tamil) unless it's an ID like PO-101 / PO101
    text = re.sub(r'(?<![A-Za-z-])(\d+(?:\.\d+)?)([A-Za-z\u0B80-\u0BFF])', r'\1 \2', text)

    # Separate Tamil case suffixes attached to Latin/alphanumeric words (e.g. "Invoiceல", "POல", "damageஆ")
    for suffix in TAMIL_CASE_SUFFIXES:
        text = re.sub(rf'([A-Za-z0-9])({re.escape(suffix)})(?=$|[\s,.;:!?])', r'\1 \2', text)

    # Normalize hyphens between words and suffixes ("bag-ல" -> "bag ல", "damage-ஆ" -> "damage ஆ")
    text = re.sub(r'([A-Za-z0-9]+)-([\u0B80-\u0BFF]+)', r'\1 \2', text)

    # Normalize multiple spaces
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def normalize_text_tokens(text: str) -> List[str]:
    """Tokenizes while preserving Tamil Unicode and English/Tanglish tokens."""
    normalized = normalize_utterance(text).lower()
    return [t for t in re.split(r'[\s,;:!?."\'()]+', normalized) if t]


def parse_tamil_number(text: str) -> Optional[float]:
    """Parses pure or compound Tamil Unicode, Tanglish, or English numbers."""
    clean_text = text.strip().lower()
    if clean_text in TAMIL_NUMERALS:
        return float(TAMIL_NUMERALS[clean_text])
    if clean_text in TANGLISH_NUMERALS:
        return float(TANGLISH_NUMERALS[clean_text])
    if clean_text in ENGLISH_NUMERALS:
        return float(ENGLISH_NUMERALS[clean_text])

    parts = clean_text.split()
    if len(parts) == 2:
        p0, p1 = parts[0], parts[1]
        # Tamil Unicode compound ("நாப்பத்தி அஞ்சு")
        if p0 in TAMIL_COMPOUND_TENS and p1 in TAMIL_NUMERALS:
            return float(TAMIL_COMPOUND_TENS[p0] + TAMIL_NUMERALS[p1])
        # Tanglish compound ("naappathi anju")
        if p0 in TANGLISH_COMPOUND_TENS and p1 in TANGLISH_NUMERALS:
            return float(TANGLISH_COMPOUND_TENS[p0] + TANGLISH_NUMERALS[p1])
        # English compound ("forty five")
        if p0 in ENGLISH_COMPOUND_TENS and p1 in ENGLISH_NUMERALS and ENGLISH_NUMERALS[p1] < 10:
            return float(ENGLISH_COMPOUND_TENS[p0] + ENGLISH_NUMERALS[p1])

    # Joined forms ("நாப்பத்தியஞ்சு", "நாப்பத்தஞ்சு", "இருபத்தொன்று", "naappathianju")
    sandhi_units = {
        "ஞ்சு": 5, "ைந்து": 5, "ொன்று": 1, "ொன்னு": 1, "ொண்ணு": 1,
        "ாறு": 6, "ேழு": 7, "ெட்டு": 8, "ொன்பது": 9,
    }
    for prefix, base_val in TAMIL_COMPOUND_TENS.items():
        if clean_text.startswith(prefix):
            remainder = clean_text[len(prefix):]
            if remainder in TAMIL_NUMERALS:
                return float(base_val + TAMIL_NUMERALS[remainder])
            if remainder in sandhi_units:
                return float(base_val + sandhi_units[remainder])

    for prefix, base_val in TANGLISH_COMPOUND_TENS.items():
        if clean_text.startswith(prefix):
            remainder = clean_text[len(prefix):]
            if remainder in TANGLISH_NUMERALS:
                return float(base_val + TANGLISH_NUMERALS[remainder])

    return None


def _parse_single_number(term: str) -> Optional[float]:
    term = term.strip().lower()
    if not term:
        return None
    if re.fullmatch(r'\d+(?:\.\d+)?', term):
        return float(term)
    return parse_tamil_number(term)


# ---------------------------------------------------------------------------
# 4. Domain-Specific Extraction (Quantities, PO/Invoice Variances, Intents)
# ---------------------------------------------------------------------------

def _detect_intents(raw_lower: str, tokens: List[str]) -> Tuple[bool, bool]:
    """Detects affirmative and negative/correction intents safely.
    Handles negated affirmatives like 'சரி இல்லை' or 'not ok'.
    """
    for neg_phrase in NEGATED_PHRASES:
        if neg_phrase in raw_lower:
            return False, True

    token_set = set(tokens)
    has_neg = any(t in NEGATIVE_TERMS for t in token_set) or any(
        phrase in raw_lower for phrase in ("correct it", "not correct", "wrong count")
    )
    has_aff = any(t in AFFIRMATIVE_TERMS for t in token_set)

    # If negative is present alongside an affirmative filler (e.g. "No, change it" or "இல்ல சரி பண்ணு"),
    # negative/correction takes precedence.
    if has_neg:
        return False, True
    return has_aff, False


def _extract_number_spans(tokens: List[str]) -> List[Tuple[float, int, int]]:
    """Finds all numbers (digits, Tamil, Tanglish, English, and 2-word compounds) with token spans."""
    spans: List[Tuple[float, int, int]] = []
    i = 0
    while i < len(tokens):
        if i + 1 < len(tokens):
            two_word = f"{tokens[i]} {tokens[i + 1]}"
            val_comp = parse_tamil_number(two_word)
            if val_comp is not None:
                spans.append((val_comp, i, i + 1))
                i += 2
                continue

        val_single = _parse_single_number(tokens[i])
        if val_single is not None:
            spans.append((val_single, i, i))
        i += 1
    return spans


def _classify_number_role(tokens: List[str], start_idx: int, end_idx: int) -> str:
    """Determines the semantic role of a number from surrounding context tokens."""
    # Look in a tight window around the number: 2 tokens before, 2 tokens after
    before = tokens[max(0, start_idx - 2):start_idx]
    after = tokens[end_idx + 1:min(len(tokens), end_idx + 3)]
    immediate_after = tokens[end_idx + 1] if end_idx + 1 < len(tokens) else ""
    immediate_before = tokens[start_idx - 1] if start_idx - 1 >= 0 else ""

    # Check immediate neighbors first for highest precision
    if immediate_after in DAMAGE_KEYWORDS or immediate_before in DAMAGE_KEYWORDS:
        return "damaged"
    if immediate_after in MISSING_KEYWORDS or immediate_before in MISSING_KEYWORDS:
        return "missing"
    if any(t in {"invoice", "inv", "bill", "billed", "இன்வாய்ஸ்", "பில்"} for t in before):
        return "invoiced"
    if any(t in {"po", "order", "ordered", "ஆர்டர்", "பிஓ"} for t in before):
        return "po"

    # Skip unit word right after number (e.g., "45 bag damage" -> look after unit)
    after_unit = after[1:] if (immediate_after in UNIT_MAPPINGS and len(after) > 1) else after
    if any(t in DAMAGE_KEYWORDS for t in after_unit):
        return "damaged"
    if any(t in MISSING_KEYWORDS for t in after_unit):
        return "missing"
    if any(t in GOOD_KEYWORDS for t in after_unit) or any(t in GOOD_KEYWORDS for t in before):
        return "good"
    if any(t in RECEIVED_KEYWORDS for t in after_unit) or any(t in RECEIVED_KEYWORDS for t in before):
        return "received"

    # If a unit follows immediately, it's typically a received quantity unless flagged otherwise
    if immediate_after in UNIT_MAPPINGS:
        return "received_or_unit"

    return "unlabeled"


def extract_spoken_quantities(transcript: str) -> Dict[str, Any]:
    """Extracts structured delivery & variance entities from Tamil, English, and Tanglish speech."""
    normalized = normalize_utterance(transcript)
    raw_lower = normalized.lower()
    tokens = normalize_text_tokens(normalized)

    is_affirmative, is_negative = _detect_intents(raw_lower, tokens)

    # Extract explicit PO / Invoice references if spoken
    po_ref_match = re.search(r'\bpo[-\s]?(\d+[a-z0-9-]*)\b', raw_lower)
    inv_ref_match = re.search(r'\binv(?:oice)?[-\s]?(\d+[a-z0-9-]*)\b', raw_lower)

    unit = None
    for tok in tokens:
        if tok in UNIT_MAPPINGS:
            unit = UNIT_MAPPINGS[tok]
            break

    spans = _extract_number_spans(tokens)

    received_qty: Optional[float] = None
    good_qty: Optional[float] = None
    damaged_qty: float = 0.0
    damaged_explicit: bool = False
    missing_qty: float = 0.0
    po_qty: Optional[float] = None
    invoiced_qty: Optional[float] = None
    unlabeled_nums: List[float] = []
    rejected_nums: List[float] = []
    neg_markers = {"illa", "illai", "ille", "இல்லை", "இல்ல", "thappu", "தவறு", "wrong", "not", "no"}

    for val, s_idx, e_idx in spans:
        # Ignore numbers that are actually part of PO-101 / INV-8821 identifiers
        prev_tok = tokens[s_idx - 1] if s_idx > 0 else ""
        if prev_tok in {"po", "inv", "invoice", "grn"} and val >= 100 and any(c in raw_lower for c in ("po-", "inv-", "po ", "inv ")):
            # Check if it's an ID reference like "PO 101" when no item action is present
            if not any(k in tokens for k in RECEIVED_KEYWORDS | DAMAGE_KEYWORDS | MISSING_KEYWORDS | {"தான்", "இருக்கு"}):
                continue

        # Check if this number (or number + unit/damage word) is negated right after: e.g. "45 illa, 48" or "5 damage illa, 3 damage"
        lookahead = tokens[e_idx + 1:min(len(tokens), e_idx + 3)]
        if any(t in neg_markers for t in lookahead):
            rejected_nums.append(val)
            continue

        role = _classify_number_role(tokens, s_idx, e_idx)
        if role == "damaged":
            damaged_qty = val
            damaged_explicit = True
        elif role == "missing":
            missing_qty = val
        elif role == "good":
            good_qty = val
        elif role == "received":
            if received_qty is None:
                received_qty = val
        elif role == "invoiced":
            invoiced_qty = val
        elif role == "po":
            po_qty = val
        elif role == "received_or_unit":
            if received_qty is None:
                received_qty = val
        else:
            unlabeled_nums.append(val)

    is_correction = bool(rejected_nums) or (is_negative and (received_qty is not None or damaged_explicit))

    # Handle "X good, Y damage" -> total received = X + Y
    if received_qty is None and good_qty is not None:
        received_qty = good_qty + damaged_qty

    # Handle unlabeled numbers carefully without guessing blindly
    needs_clarification = False
    clarification_reason = None

    if received_qty is None and unlabeled_nums:
        if len(unlabeled_nums) == 1 and damaged_qty == 0 and missing_qty == 0 and po_qty is None and invoiced_qty is None:
            received_qty = unlabeled_nums[0]
        elif len(unlabeled_nums) == 1 and (damaged_qty > 0 or missing_qty > 0):
            received_qty = unlabeled_nums[0]
        elif len(unlabeled_nums) >= 2:
            # Ambiguous: multiple unlabeled numbers with no role keywords (e.g. "45 50 5")
            needs_clarification = True
            clarification_reason = "ambiguous_multiple_numbers"

    # If only damaged_qty was spoken (e.g. "5 damaged" without received total),
    # do NOT silently assume received_qty = 5 — flag for clarification unless this is a damage-only correction!
    if received_qty is None and damaged_qty > 0 and not is_negative and not is_correction:
        needs_clarification = True
        clarification_reason = "missing_received_total_with_damage"

    # Physical impossibility check: damaged cannot exceed received
    if received_qty is not None and damaged_qty > received_qty:
        needs_clarification = True
        clarification_reason = "damaged_exceeds_received"

    # Invoice overbilling variance (if both PO and Invoice quantities were spoken)
    invoice_overbilled_qty = None
    if po_qty is not None and invoiced_qty is not None:
        invoice_overbilled_qty = max(0.0, invoiced_qty - po_qty)

    # Confidence scoring
    confidence = 0.0
    if is_correction:
        confidence = 0.90
        intent = "CORRECTION"
    elif is_affirmative:
        confidence = 0.92
        intent = "CONFIRM"
    elif is_negative:
        confidence = 0.92
        intent = "DENY"
    elif po_qty is not None and invoiced_qty is not None:
        confidence = 0.90
        intent = "REPORT_VARIANCE"
    elif received_qty is not None and not needs_clarification:
        confidence = 0.95 if (unit is not None or any(t in RECEIVED_KEYWORDS for t in tokens)) else 0.85
        intent = "REPORT_QUANTITIES"
    elif po_ref_match or inv_ref_match:
        confidence = 0.85
        intent = "REFERENCE"
    elif needs_clarification:
        confidence = 0.35
        intent = "CLARIFICATION_NEEDED"
    else:
        intent = "UNCLEAR"

    return {
        "received_qty": received_qty,
        "good_qty": good_qty,
        "damaged_qty": damaged_qty,
        "damaged_explicit": damaged_explicit,
        "missing_qty": missing_qty,
        "po_qty": po_qty,
        "invoiced_qty": invoiced_qty,
        "invoice_overbilled_qty": invoice_overbilled_qty,
        "rejected_qty": rejected_nums[0] if rejected_nums else None,
        "unit": unit,
        "po_ref": f"PO-{po_ref_match.group(1).upper()}" if po_ref_match else None,
        "invoice_ref": f"INV-{inv_ref_match.group(1).upper()}" if inv_ref_match else None,
        "is_affirmative": is_affirmative,
        "is_negative": is_negative,
        "is_correction": is_correction,
        "intent": intent,
        "confidence": confidence,
        "needs_clarification": needs_clarification,
        "clarification_reason": clarification_reason,
        "normalized_text": normalized,
        "raw_text": transcript,
    }


def match_supplier_name(spoken_text: str, candidate_suppliers: List[str]) -> Optional[str]:
    """Matches spoken text to known supplier names using normalized token overlap."""
    normalized = normalize_utterance(spoken_text).lower()
    best_match = None
    best_overlap = 0

    for name in candidate_suppliers:
        target_clean = name.lower().strip()
        if target_clean in normalized or normalized in target_clean:
            return name

        target_tokens = set(normalize_text_tokens(target_clean))
        spoken_tokens = set(normalize_text_tokens(normalized))
        overlap = len(target_tokens.intersection(spoken_tokens))
        if overlap > best_overlap:
            best_overlap = overlap
            best_match = name

    return best_match if best_overlap > 0 else None


_FAST_PATH_CONFIRM = frozenset({
    "confirm", "yes", "ok", "okay", "sari", "aama", "correct", "done", "save",
    "yes confirm", "ok confirm", "ok save", "confirm pannu", "sari confirm",
    "சரி", "ஆமா", "ஆமாம்",
})
_FAST_PATH_CANCEL = frozenset({
    "cancel", "no", "illa", "vendam", "back", "undo",
    "இல்ல", "இல்லை", "வேண்டாம்",
})
_FAST_PATH_NEXT = frozenset({
    "next", "aduthathu", "skip", "அடுத்தது",
})
_FAST_PATH_ACTIONS = (
    ("take_photo", ("take photo", "photo edu", "camera", "capture photo", "evidence photo", "போட்டோ எடு")),
    ("scan_invoice", ("scan invoice", "bill scan", "invoice scan", "scan bill")),
    ("send_whatsapp", ("send whatsapp", "whatsapp anuppu", "whatsapp share", "share whatsapp", "share")),
)


_FAST_PATH_NEGATIONS = frozenset({
    "don't", "dont", "not", "never", "stop", "illa", "illai", "vendam",
    "இல்ல", "இல்லை", "வேண்டாம்",
})
_FAST_PATH_QUESTIONS = frozenset({
    "can", "could", "should", "would", "how", "what", "why", "when", "where",
    "is", "are", "do", "does", "enna", "epdi", "eppadi",
})
_FAST_PATH_CONJUNCTIONS = frozenset({
    "then", "and", "after", "apparam", "apram", "அப்புறம்",
})


def fast_path_voice_intent(transcript: str) -> Optional[Dict[str, Any]]:
    """Sub-5ms deterministic fast-path matcher for high-frequency control & action intents.

    Rejects questions, negated commands, multi-action phrases, and utterances with digits
    so only unambiguous single-intent commands bypass the normal parser / LLM.
    """
    raw = (transcript or "").strip()
    if not raw or "?" in raw:
        return None
    cleaned = re.sub(r"[.!?,।]+", " ", raw.lower())
    cleaned = " ".join(cleaned.split())
    if not cleaned or any(ch.isdigit() for ch in cleaned):
        return None
    words = cleaned.split()
    if len(words) > 5:
        return None

    # Exact cancel commands are allowed, but other negations/questions/conjunctions must not fast-track
    if cleaned in _FAST_PATH_CANCEL:
        return {"intent": "cancel", "latency_path": "fast_deterministic", "confidence": 0.99}

    word_set = set(words)
    if word_set & _FAST_PATH_NEGATIONS or words[0] in _FAST_PATH_QUESTIONS or word_set & _FAST_PATH_CONJUNCTIONS:
        return None

    for action_intent, phrases in _FAST_PATH_ACTIONS:
        if cleaned in phrases:
            return {"intent": action_intent, "latency_path": "fast_deterministic", "confidence": 0.99}

    if cleaned in _FAST_PATH_CONFIRM:
        return {"intent": "confirm", "latency_path": "fast_deterministic", "confidence": 0.99}
    if cleaned in _FAST_PATH_NEXT:
        return {"intent": "next", "latency_path": "fast_deterministic", "confidence": 0.99}

    return None


_EXPIRY_KW_RE = re.compile(r"\b(expired|expire|expiry|exp|kalavadhi)\b|காலாவதி", re.IGNORECASE)
_DAMAGED_RETURN_KW_RE = re.compile(
    r"\b(return|tiruppi|thiruppi|damaged\s+batch|damage\s+return|damaged\s+return)\b|திருப்பி",
    re.IGNORECASE,
)
_BATCH_CODE_RE = re.compile(
    r"\b(?:batch|lot)(?:\s*(?:no|number|code|#))?[\s:\-]*([a-zA-Z0-9][a-zA-Z0-9\-]{1,20})\b",
    re.IGNORECASE,
)
_EXPIRY_DATE_RE = re.compile(
    r"\b(?:exp|expiry)(?:\s*(?:date))?[\s:\-]*([0-9]{4}[-/][0-9]{1,2}(?:[-/][0-9]{1,2})?|[0-9]{1,2}[-/][0-9]{2,4})\b",
    re.IGNORECASE,
)


def extract_return_claim_metadata(transcript: str) -> Dict[str, Any]:
    """Deterministically detect EXPIRED_RETURN / DAMAGED_RETURN and batch/expiry fields."""
    raw = (transcript or "").strip()
    if not raw:
        return {"claim_type": "SHORTAGE", "batch_code": None, "expiry_date": None}

    if _EXPIRY_KW_RE.search(raw):
        claim_type = "EXPIRED_RETURN"
    elif _DAMAGED_RETURN_KW_RE.search(raw):
        claim_type = "DAMAGED_RETURN"
    else:
        claim_type = "SHORTAGE"

    batch_m = _BATCH_CODE_RE.search(raw)
    exp_m = _EXPIRY_DATE_RE.search(raw)
    batch_code = batch_m.group(1).upper() if batch_m else None
    expiry_date = exp_m.group(1) if exp_m else None

    return {
        "claim_type": claim_type,
        "batch_code": batch_code,
        "expiry_date": expiry_date,
    }


_TAMIL_UNICODE_RE = re.compile(r"[\u0B80-\u0BFF]")
_SWITCH_EN_RE = re.compile(
    r"\b(speak in english|english please|english-la pesu|talk in english|switch to english)\b",
    re.IGNORECASE,
)
_SWITCH_TA_RE = re.compile(
    r"\b(speak in tamil|tamil-la pesu|tamil please|switch to tamil|tanglish)\b",
    re.IGNORECASE,
)
_TANGLISH_MARKERS = frozenset({
    "petti", "petty", "peti", "vandhirukku", "vanthirukku", "vanthuruku", "vandhuruku",
    "kaatu", "pannanum", "pannava", "kitta", "evlo", "sari", "illa", "illai",
    "pothum", "podhum", "udanjirukku", "odanjirukku", "venum", "vendam",
    "edukkava", "anuppava", "sollunga", "irukku", "pannu", "paakanum", "eduthu",
    "oru", "rendu", "etttu", "ettu", "anj", "anju", "pathu", "bill-la",
})
_SHORT_INHERIT_RE = re.compile(
    r"^(?:[\d.,₹\s]+|yes|yeah|yep|no|ok|okay|confirm|cancel|skip|done|next|thanks|thank you)$",
    re.IGNORECASE,
)


def detect_turn_language(transcript: str, previous_lang: str = "en") -> str:
    """Detect strict turn language: 'en', 'ta', or 'tanglish', inheriting on short/numeric turns."""
    prev = previous_lang if previous_lang in ("en", "ta", "tanglish") else "en"
    raw = (transcript or "").strip()
    if not raw:
        return prev
    if _SWITCH_EN_RE.search(raw):
        return "en"
    if _SWITCH_TA_RE.search(raw):
        return "ta" if _TAMIL_UNICODE_RE.search(raw) else "tanglish"
    if _TAMIL_UNICODE_RE.search(raw):
        return "ta"
    low = raw.lower()
    tokens = set(re.split(r"[^a-z0-9\-]+", low))
    if tokens & _TANGLISH_MARKERS or "-la" in low or "-ku" in low:
        return "tanglish"
    if _SHORT_INHERIT_RE.match(raw):
        return prev
    return "en"


_CORRECTION_PREFIX_RE = re.compile(
    r"\b(wait no|no|actually|sorry|change|make that|make it|update|correct|illa|illai|matthu|maathu)\b",
    re.IGNORECASE,
)


def extract_mid_turn_correction(transcript: str) -> Optional[Dict[str, Any]]:
    """Extract single-field mid-turn draft corrections like 'make that 3 damaged' or 'change boxes to 7'."""
    raw = (transcript or "").strip()
    if not raw or not _CORRECTION_PREFIX_RE.search(raw):
        return None
    low = raw.lower()

    dmg_m = re.search(r"(\d+)\s*(?:damaged|damage|broken|cracked|spoiled|டேமேஜ்)", low)
    if dmg_m:
        return {"field": "damaged_units", "value": int(dmg_m.group(1))}

    box_m = re.search(r"(?:boxes?|petti|petty|cartons?|crates?)\s*(?:to|as|=)?\s*(\d+)|(\d+)\s*(?:boxes?|petti|petty|cartons?|crates?)", low)
    if box_m:
        val = int(box_m.group(1) or box_m.group(2))
        return {"field": "container_count", "value": val}

    per_m = re.search(r"(?:pieces?|pcs?|units?)\s*(?:per\s*(?:box|petti)|each)?\s*(?:to|as|=)?\s*(\d+)|(\d+)\s*(?:pieces?|pcs?)\s*(?:each|per)", low)
    if per_m:
        val = int(per_m.group(1) or per_m.group(2))
        return {"field": "units_per_container", "value": val}

    rec_m = re.search(r"(?:received|total|count|qty)\s*(?:to|as|=)?\s*(\d+)", low)
    if rec_m:
        return {"field": "direct_received_qty", "value": float(rec_m.group(1))}

    return None


_PAY_CHECK_KW_RE = re.compile(
    r"\b(pay|payable|deduct|balance|payment|transfer|settle)\b"
    r"|\bbill(?:-la)?\b.*\b(pay|deduct|settle|kodukkanum|anuppanum|pannanum)\b"
    r"|\b(pay|deduct|settle|kodukkanum|anuppanum|pannanum)\b.*\bbill(?:-la)?\b",
    re.IGNORECASE,
)
_PAY_IDENTIFIER_SPAN_RE = re.compile(
    r"\b(?:po|inv|invoice|grn|batch|lot|[a-z]{2,12})[-/][a-z0-9\-]*\d+[a-z0-9\-]*\b",
    re.IGNORECASE,
)
_PAY_CURRENCY_NUM_RE = re.compile(
    r"(?:₹|rs\.?|inr)\s*(\d[\d,]*(?:\.\d+)?)\s*(k)?\b",
    re.IGNORECASE,
)
_PAY_AMOUNT_RE = re.compile(
    r"\b(\d[\d,]*(?:\.\d+)?)\s*(k)?\b",
    re.IGNORECASE,
)


def extract_payment_check_query(transcript: str) -> Optional[Dict[str, Any]]:
    """Detect payment-check queries like 'Pay Kumar Electricals 50000' or '50000 bill-la evlo deduct pannanum'."""
    raw = (transcript or "").strip()
    if not raw or not _PAY_CHECK_KW_RE.search(raw):
        return None

    scrubbed = _PAY_IDENTIFIER_SPAN_RE.sub(" ", raw)

    currency_amounts: List[float] = []
    for m in _PAY_CURRENCY_NUM_RE.finditer(scrubbed):
        try:
            val = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        if m.group(2):
            val *= 1000.0
        if val >= 10.0:
            currency_amounts.append(val)

    candidates = currency_amounts
    if not candidates:
        candidates = []
        for m in _PAY_AMOUNT_RE.finditer(scrubbed):
            try:
                val = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if m.group(2):
                val *= 1000.0
            if val >= 10.0:
                candidates.append(val)

    distinct = list(dict.fromkeys(candidates))
    if not distinct:
        return None
    if len(distinct) > 1:
        return {"gross_amount": None, "ambiguous_amounts": distinct}
    return {"gross_amount": distinct[0]}
