"""55-Utterance Tamil, Indian English, and Code-Mixed Tanglish Benchmark Suite.
Verifies extraction accuracy, normalization, ambiguity/clarification handling,
raw transcript preservation, and active session language-switch resilience.
"""
import time
import pytest
from backend.voice_parser import extract_spoken_quantities, match_supplier_name
from backend.receiving_state_machine import ReceivingSession, SessionState

# Format: (transcript, expected_fields_dict)
BENCHMARK_CASES = [
    # --- 1. Tamil-English Code-Mixed Sentences (Prompt Examples & Warehouse) ---
    ("50 bag வந்திருக்கு, அதுல 5 damage.", {"received_qty": 50.0, "damaged_qty": 5.0, "unit": "bag"}),
    ("Invoiceல 60 இருக்கு, POல 50 தான்.", {"invoiced_qty": 60.0, "po_qty": 50.0, "invoice_overbilled_qty": 10.0}),
    ("45 bag வந்துச்சு, 3 damage.", {"received_qty": 45.0, "damaged_qty": 3.0, "unit": "bag"}),
    ("20 box கிடைச்சது, 2 box broken.", {"received_qty": 20.0, "damaged_qty": 2.0, "unit": "box"}),
    ("100 kg வந்தாச்சு, எல்லாம் good.", {"received_qty": 100.0, "damaged_qty": 0.0, "unit": "kg"}),
    ("30 packet received, அதுல 4 கம்மி.", {"received_qty": 30.0, "missing_qty": 4.0, "unit": "packet"}),
    ("12 litre வந்துருக்கு, 1 litre leaking.", {"received_qty": 12.0, "damaged_qty": 1.0, "unit": "litre"}),
    ("25 piece எடுத்தது, 2 piece டேமேஜ்.", {"received_qty": 25.0, "damaged_qty": 2.0, "unit": "piece"}),
    ("40 மூட்டை received, 5 மூட்டை damage.", {"received_qty": 40.0, "damaged_qty": 5.0, "unit": "bag"}),
    ("15 carton வந்திருக்கு, 0 damage.", {"received_qty": 15.0, "damaged_qty": 0.0, "unit": "box"}),

    # --- 2. Pure Tamil Script (Standard & Colloquial Regional Forms) ---
    ("நாப்பத்தி அஞ்சு மூட்டை வந்தது ஐந்து சேதம்", {"received_qty": 45.0, "damaged_qty": 5.0, "unit": "bag"}),
    ("நாப்பத்தஞ்சு மூட்டை வந்திருக்கு", {"received_qty": 45.0, "damaged_qty": 0.0, "unit": "bag"}),
    ("இருபது மூட்டை முழுசா வந்தது", {"received_qty": 20.0, "damaged_qty": 0.0, "unit": "bag"}),
    ("முப்பத்தி ரெண்டு கிலோ கிடைச்சுது", {"received_qty": 32.0, "damaged_qty": 0.0, "unit": "kg"}),
    ("பத்து பெட்டி வந்தது, ரெண்டு உடைந்தது", {"received_qty": 10.0, "damaged_qty": 2.0, "unit": "box"}),
    ("நூறு பாக்கெட் வந்தாச்சு, பத்து பழுது", {"received_qty": 100.0, "damaged_qty": 10.0, "unit": "packet"}),
    ("ஐம்பது மூட்டை வந்துச்சு, நாலு சேதாரம்", {"received_qty": 50.0, "damaged_qty": 4.0, "unit": "bag"}),
    ("இருபத்தஞ்சு கிலோ வந்தது, மூணு உடைஞ்சு", {"received_qty": 25.0, "damaged_qty": 3.0, "unit": "kg"}),
    ("பதினைந்து லிட்டர் கிடைத்தது", {"received_qty": 15.0, "damaged_qty": 0.0, "unit": "litre"}),
    ("ஆறு டஜன் வந்தது", {"received_qty": 6.0, "damaged_qty": 0.0, "unit": "dozen"}),

    # --- 3. Romanized Tamil (Tanglish) ---
    ("naappathi anju mootai vanthuchu, anju sedham", {"received_qty": 45.0, "damaged_qty": 5.0, "unit": "bag"}),
    ("iruvadhu bag vanthirukku, rendu damage", {"received_qty": 20.0, "damaged_qty": 2.0, "unit": "bag"}),
    ("aimbadhu kilo kidaichadhu, ellam nalla irukku", {"received_qty": 50.0, "damaged_qty": 0.0, "unit": "kg"}),
    ("muppathi moonu petti vanthathu, naalu odanja", {"received_qty": 33.0, "damaged_qty": 4.0, "unit": "box"}),
    ("paththu packet vanthuchu, onnu missing", {"received_qty": 10.0, "missing_qty": 1.0, "unit": "packet"}),
    ("40 bag vanthuchu, 2 damage", {"received_qty": 40.0, "damaged_qty": 2.0, "unit": "bag"}),
    ("55 kilo irukku, 5 pazhudhu", {"received_qty": 55.0, "damaged_qty": 5.0, "unit": "kg"}),
    ("18 box vandhirukku, 3 missing", {"received_qty": 18.0, "missing_qty": 3.0, "unit": "box"}),

    # --- 4. Indian English ---
    ("50 bags received and 3 damaged", {"received_qty": 50.0, "damaged_qty": 3.0, "unit": "bag"}),
    ("forty five bags received, five damaged", {"received_qty": 45.0, "damaged_qty": 5.0, "unit": "bag"}),
    ("twenty four boxes arrived, two broken", {"received_qty": 24.0, "damaged_qty": 2.0, "unit": "box"}),
    ("100 kg received in good condition", {"received_qty": 100.0, "damaged_qty": 0.0, "unit": "kg"}),
    ("40 good, 5 damaged", {"received_qty": 45.0, "damaged_qty": 5.0}),
    ("75 packets delivered, 5 short", {"received_qty": 75.0, "missing_qty": 5.0, "unit": "packet"}),

    # --- 5. Glued ASR Tokens & Regional Spacing Errors ---
    ("50bag வந்திருக்கு 5damage", {"received_qty": 50.0, "damaged_qty": 5.0, "unit": "bag"}),
    ("30kg vanthuchu 2broken", {"received_qty": 30.0, "damaged_qty": 2.0, "unit": "kg"}),
    ("12box-ல 1damage", {"received_qty": 12.0, "damaged_qty": 1.0, "unit": "box"}),
    ("Invoiceல 102 இருக்கு, POல 100 தான்", {"invoiced_qty": 102.0, "po_qty": 100.0, "invoice_overbilled_qty": 2.0}),

    # --- 6. Confirmation Intents (Tamil, Tanglish, English) ---
    ("சரி", {"is_affirmative": True, "is_negative": False}),
    ("ஆமாம், கரெக்ட்", {"is_affirmative": True, "is_negative": False}),
    ("உறுதி செய்கிறேன்", {"is_affirmative": True, "is_negative": False}),
    ("sari mudikkalam", {"is_affirmative": True, "is_negative": False}),
    ("aama ok", {"is_affirmative": True, "is_negative": False}),
    ("Yes, confirm", {"is_affirmative": True, "is_negative": False}),

    # --- 7. Corrections, Negations & Negated Affirmatives ---
    ("சரி இல்லை", {"is_affirmative": False, "is_negative": True}),
    ("sari illa", {"is_affirmative": False, "is_negative": True}),
    ("not ok", {"is_affirmative": False, "is_negative": True}),
    ("இல்லை, 48 வந்தது", {"is_affirmative": False, "is_negative": True, "received_qty": 48.0}),
    ("No, 48 received", {"is_affirmative": False, "is_negative": True, "received_qty": 48.0}),
    ("thappu, maathunga 35 bags", {"is_affirmative": False, "is_negative": True, "received_qty": 35.0, "unit": "bag"}),
    ("தவறு, 22 மூட்டை", {"is_affirmative": False, "is_negative": True, "received_qty": 22.0, "unit": "bag"}),

    # --- 8. Ambiguity, Noise & Impossible Counts (Must Trigger Clarification) ---
    ("45 50 5", {"needs_clarification": True, "received_qty": None}),
    ("5 damaged", {"needs_clarification": True, "damaged_qty": 5.0, "received_qty": None}),
    ("10 received, 15 damaged", {"needs_clarification": True}),
    ("ஹலோ... சார்...", {"received_qty": None, "is_affirmative": False, "is_negative": False}),
]


def test_55_utterance_codemix_benchmark():
    assert len(BENCHMARK_CASES) >= 50
    passed = 0
    total_time_ms = 0.0

    for transcript, expected in BENCHMARK_CASES:
        t0 = time.perf_counter()
        actual = extract_spoken_quantities(transcript)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        total_time_ms += elapsed_ms

        # Raw transcript must always be preserved untouched for audit
        assert actual["raw_text"] == transcript

        for key, expected_val in expected.items():
            assert actual[key] == expected_val, (
                f"Failed on {transcript!r} for key {key!r}: "
                f"expected {expected_val!r}, got {actual[key]!r} (full={actual})"
            )
        passed += 1

    avg_ms = total_time_ms / len(BENCHMARK_CASES)
    accuracy = (passed / len(BENCHMARK_CASES)) * 100.0
    print(f"\n[BENCHMARK] Cases: {passed}/{len(BENCHMARK_CASES)} ({accuracy:.1f}% accuracy) | Avg latency: {avg_ms:.3f} ms/utterance")
    assert accuracy == 100.0


def test_uncertain_utterance_triggers_clarification_in_state_machine():
    session = ReceivingSession(session_id="sess_clarify", language="ta-IN")
    suppliers = [{"id": "s1", "name": "Sri Murugan Traders"}]
    active_pos = [{
        "id": "po1",
        "po_number": "PO-101",
        "supplier_id": "s1",
        "supplier_name": "Sri Murugan Traders",
        "items": [{"item_name": "Ponni Rice 25kg", "expected_qty": 50.0, "unit": "bag", "unit_price": 2000.0}],
    }]

    session.start_receiving()
    session.process_utterance("PO-101", suppliers, active_pos)
    session.process_utterance("சரி", suppliers, active_pos)
    assert session.state == SessionState.RECEIVING_ITEM

    # Ambiguous utterance ("5 damaged" without received total) must NOT guess
    r_ambig = session.process_utterance("5 damaged", suppliers, active_pos)
    assert r_ambig["state"] == SessionState.RECEIVING_ITEM.value
    assert r_ambig["action"] == "LISTEN"
    assert r_ambig.get("needs_clarification") is True

    # Impossible utterance ("10 received, 15 damaged") must NOT guess
    r_imp = session.process_utterance("10 received, 15 damaged", suppliers, active_pos)
    assert r_imp["state"] == SessionState.RECEIVING_ITEM.value
    assert r_imp.get("needs_clarification") is True

    # Switch language mid-session from Tamil to English without losing state
    session.language = "en-IN"
    r_ok = session.process_utterance("50 bag வந்திருக்கு, அதுல 5 damage.", suppliers, active_pos)
    assert r_ok["state"] == SessionState.CONFIRM_ITEM.value
    assert r_ok["pending_item"]["received_qty"] == 50.0
    assert r_ok["pending_item"]["damaged_qty"] == 5.0
    assert r_ok["pending_item"]["missing_qty"] == 0.0
