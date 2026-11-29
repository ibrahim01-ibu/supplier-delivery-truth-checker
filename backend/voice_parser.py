"""Tamil, English and Tanglish Speech and Number Extraction Engine.
Converts spoken numbers (Tamil words, English words, digits) and extracts:
- Quantities (received, damaged, missing, rejected)
- Units (kg, bag/மூட்டை, box/பெட்டி, packet, litre, piece/எண்ணிக்கை)
- Commands (confirm/சரி/உறுதி, cancel, next, correct)
Deterministic & Rule-based fallback ensures reliable zero-latency execution.
"""
import re
from typing import Dict, Any, Optional, Tuple, List

# Tamil numeral words to numeric value mapping
TAMIL_NUMERALS: Dict[str, float] = {
    # Basic digits
    "பூஜ்ஜியம்": 0, "சுழியம்": 0, "சைபர்": 0,
    "ஒன்று": 1, "ஒன்னு": 1, "ஒரு": 1,
    "இரண்டு": 2, "ரெண்டு": 2, "இரு": 2,
    "மூன்று": 3, "மூணு": 3,
    "நான்கு": 4, "நாலு": 4,
    "ஐந்து": 5, "அஞ்சு": 5,
    "ஆறு": 6,
    "ஏழு": 7,
    "எட்டு": 8,
    "ஒன்பது": 9,
    # Tens
    "பத்து": 10,
    "பதினொன்று": 11, "பதினொன்னு": 11,
    "பன்னிரண்டு": 12, "பன்னிரண்டு": 12, "பன்னண்டு": 12,
    "பதின்மூன்று": 13, "பதின்மூணு": 13,
    "பதினான்கு": 14, "பதினாலு": 14,
    "பதினைந்து": 15, "பதினஞ்சு": 15,
    "பதினாறு": 16,
    "பதினேழு": 17,
    "பதினெட்டு": 18,
    "பத்தொன்பது": 19,
    "இருபது": 20, "இருவது": 20,
    "முப்பது": 30,
    "நாற்பது": 40, "நாப்பது": 40,
    "ஐம்பது": 50, "அம்பது": 50,
    "அறுபது": 60,
    "எழுபது": 70,
    "எண்பது": 80,
    "தொண்ணூறு": 90,
    # Hundreds / Thousands
    "நூறு": 100, "இருநூறு": 200, "முந்நூறு": 300, "நானூறு": 400, "ஐந்நூறு": 500,
    "ஆயிரம்": 1000,
}

# Compound prefix multipliers
TAMIL_COMPOUND_TENS: Dict[str, int] = {
    "இருபத்தி": 20, "இருவத்தி": 20,
    "முப்பத்தி": 30,
    "நாற்பத்தி": 40, "நாப்பத்தி": 40,
    "ஐம்பத்தி": 50, "அம்பத்தி": 50,
    "அறுபத்தி": 60,
    "எழுபத்தி": 70,
    "எண்பத்தி": 80,
    "தொண்ணூற்றி": 90,
}

# English numeral words
ENGLISH_NUMERALS: Dict[str, float] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30,
    "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
    "eighty": 80, "ninety": 90, "hundred": 100, "thousand": 1000
}

# Unit mappings from Tamil & English to canonical names
UNIT_MAPPINGS: Dict[str, str] = {
    "மூட்டை": "bag", "மூட்டைகள்": "bag", "bag": "bag", "bags": "bag", "சாக்கு": "bag",
    "கிலோ": "kg", "kg": "kg", "kgs": "kg", "kilogram": "kg", "கிலோகிராம்": "kg",
    "பெட்டி": "box", "பெட்டிகள்": "box", "box": "box", "boxes": "box", "கார்டன்": "box",
    "பாக்கெட்": "packet", "பாக்கெட்டுகள்": "packet", "packet": "packet", "packets": "packet",
    "லிட்டர்": "litre", "லி": "litre", "litre": "litre", "litres": "litre", "liter": "litre",
    "எண்ணிக்கை": "piece", "பீஸ்": "piece", "piece": "piece", "pieces": "piece", "pcs": "piece",
    "டஜன்": "dozen", "dozen": "dozen"
}

# Confirmation / Action intents
AFFIRMATIVE_TERMS = {
    "yes", "yeah", "yep", "correct", "confirm", "confirmed", "right", "ok", "okay",
    "சரி", "ஆம்", "ஆமா", "ஆமாம்", "உறுதி", "கரெக்ட்", "சரிதான்", "முடிக்கலாம்", "done"
}

NEGATIVE_TERMS = {
    "no", "nope", "wrong", "cancel", "stop", "incorrect", "change",
    "இல்லை", "இல்ல", "தவறு", "வேண்டாம்", "நிறுத்து", "மாத்து"
}

def parse_tamil_number(text: str) -> Optional[float]:
    """Parses pure or compound Tamil numbers like 'நாப்பத்தி அஞ்சு' -> 45."""
    clean_text = text.strip()
    if clean_text in TAMIL_NUMERALS:
        return TAMIL_NUMERALS[clean_text]

    # Check for compound forms like "நாப்பத்தி அஞ்சு", "இருபத்தி இரண்டு", "அம்பத்தி ஐந்து"
    parts = clean_text.split()
    if len(parts) == 2:
        prefix = parts[0]
        suffix = parts[1]
        base_ten = TAMIL_COMPOUND_TENS.get(prefix)
        unit_val = TAMIL_NUMERALS.get(suffix)
        if base_ten is not None and unit_val is not None:
            return float(base_ten + unit_val)

    # Check joined forms e.g. "நாப்பத்தியஞ்சு", "இருபத்திரண்டு"
    for prefix, base_val in TAMIL_COMPOUND_TENS.items():
        if clean_text.startswith(prefix):
            remainder = clean_text[len(prefix):]
            if remainder in TAMIL_NUMERALS:
                return float(base_val + TAMIL_NUMERALS[remainder])

    return None

def normalize_text_tokens(text: str) -> List[str]:
    """Tokenizes while preserving Tamil and English characters."""
    return [t for t in re.split(r'[\s,;:!?]+', text.strip()) if t]

def extract_spoken_quantities(transcript: str) -> Dict[str, Any]:
    """Extracts received, damaged, missing, and unit information from spoken text.
    Handles English, Tamil, and Tanglish phrases:
      '45 bags received and 5 damaged'
      'நாப்பத்தி அஞ்சு மூட்டை வந்தது ஐந்து சேதம்'
      '40 good condition, 10 damaged'
      '50 received, everything good'
      '5 missing'
    """
    raw_lower = transcript.lower().strip()
    tokens = normalize_text_tokens(raw_lower)

    result = {
        "received_qty": None,
        "damaged_qty": 0.0,
        "missing_qty": 0.0,
        "unit": None,
        "is_affirmative": any(term in raw_lower for term in AFFIRMATIVE_TERMS),
        "is_negative": any(term in raw_lower for term in NEGATIVE_TERMS),
        "raw_text": transcript
    }

    # Identify units
    for token in tokens:
        if token in UNIT_MAPPINGS:
            result["unit"] = UNIT_MAPPINGS[token]
            break

    # Identify damage first to prevent it getting treated as received
    damage_regex = re.compile(
        r'(?:damage|damaged|broken|defect|defective|waste|சேதம்|உடைந்த|உடைந்தது|பழுது|ரிஜக்ட்|ரிஜெக்ட்)'
        r'[\s:]*([0-9]+|[^\s,]+)?'
        r'|([0-9]+|[^\s,]+)[\s]*(?:damage|damaged|broken|defect|defective|சேதம்|உடைந்தது|பழுது)',
        re.IGNORECASE
    )
    damage_match = damage_regex.search(raw_lower)
    if damage_match:
        val_str = damage_match.group(1) or damage_match.group(2)
        if val_str:
            parsed_d = _parse_single_number(val_str)
            if parsed_d is not None:
                result["damaged_qty"] = parsed_d

    # Identify missing/shortage
    missing_regex = re.compile(
        r'(?:missing|short|shortage|காணவில்லை|இல்லை)[\s:]*([0-9]+|[^\s,]+)?'
        r'|([0-9]+|[^\s,]+)[\s]*(?:missing|short|shortage|காணவில்லை)',
        re.IGNORECASE
    )
    missing_match = missing_regex.search(raw_lower)
    if missing_match:
        val_str = missing_match.group(1) or missing_match.group(2)
        if val_str:
            parsed_m = _parse_single_number(val_str)
            if parsed_m is not None:
                result["missing_qty"] = parsed_m

    # Scan all tokens and compound pairs for numbers with positions
    extracted_spans: List[Tuple[float, int, int]] = [] # (value, start_token_idx, end_token_idx)
    i = 0
    while i < len(tokens):
        # Try two-word compound first (e.g. "நாப்பத்தி அஞ்சு", "twenty five")
        if i + 1 < len(tokens):
            two_word = f"{tokens[i]} {tokens[i+1]}"
            val_comp = parse_tamil_number(two_word)
            if val_comp is not None:
                extracted_spans.append((val_comp, i, i + 1))
                i += 2
                continue

        # Single word or digit
        val_single = _parse_single_number(tokens[i])
        if val_single is not None:
            extracted_spans.append((val_single, i, i))
        i += 1

    # Filter out values that correspond to damaged or missing if they matched
    candidates = []
    for val, start_idx, end_idx in extracted_spans:
        # Check if this token was part of damage or missing expression
        is_damage_token = False
        # Check neighbors for damage terms
        for check_idx in [start_idx - 1, end_idx + 1]:
            if 0 <= check_idx < len(tokens):
                t = tokens[check_idx]
                if t in {"சேதம்", "உடைந்தது", "பழுது", "damage", "damaged", "broken", "defect"}:
                    is_damage_token = True
                    break
        if is_damage_token and result["damaged_qty"] == 0:
            result["damaged_qty"] = val
            continue

        if val == result["damaged_qty"] and is_damage_token:
            continue
        if val == result["missing_qty"]:
            continue
        candidates.append(val)

    if candidates:
        result["received_qty"] = candidates[0]
    elif result["damaged_qty"] > 0:
        result["received_qty"] = result["damaged_qty"]

    return result

def _parse_single_number(term: str) -> Optional[float]:
    term = term.strip().lower()
    if term.isdigit():
        return float(term)
    try:
        return float(term)
    except ValueError:
        pass
    if term in ENGLISH_NUMERALS:
        return float(ENGLISH_NUMERALS[term])
    if term in TAMIL_NUMERALS:
        return float(TAMIL_NUMERALS[term])
    return parse_tamil_number(term)

def match_supplier_name(spoken_text: str, candidate_suppliers: List[str]) -> Optional[str]:
    """Matches spoken text to known supplier names using fuzzy / token matching."""
    text_clean = spoken_text.lower().strip()
    best_match = None
    best_overlap = 0

    for name in candidate_suppliers:
        target_clean = name.lower().strip()
        if target_clean in text_clean or text_clean in target_clean:
            return name

        # Word-level overlap
        target_tokens = set(normalize_text_tokens(target_clean))
        spoken_tokens = set(normalize_text_tokens(text_clean))
        overlap = len(target_tokens.intersection(spoken_tokens))
        if overlap > best_overlap:
            best_overlap = overlap
            best_match = name

    return best_match if best_overlap > 0 else None
