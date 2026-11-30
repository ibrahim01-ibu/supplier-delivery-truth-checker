"""Tests for the Low-Latency Tamil/Tamlish Semantic Voice Intent Engine."""
import pytest
from fastapi.testclient import TestClient

from backend.main import app, engine
from backend.database import Base
from backend.global_voice_commands import parse_global_voice_command
from backend.semantic_intent_engine import (
    CONVERSATION_CONTEXT,
    SemanticIntentClassifier,
    interpret_semantic_intent,
    normalize_bilingual_command,
)


@pytest.fixture(autouse=True)
def setup_clean_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    CONVERSATION_CONTEXT.clear()
    yield


def _seed_grn(client: TestClient, po_num: str, supplier: str, item_name: str = "Tomato"):
    client.post("/api/suppliers", json={"name": supplier})
    client.post(
        "/api/purchase-orders",
        json={
            "po_number": po_num,
            "supplier_name": supplier,
            "items": [{"item_name": item_name, "expected_qty": 10, "unit": "kg", "unit_price": 50.0}],
        },
    )
    sess = client.post("/api/receiving/start", json={"language": "en-IN"}).json()["session_id"]
    client.post("/api/receiving/utterance", json={"session_id": sess, "transcript": po_num, "language": "en-IN"})
    client.post("/api/receiving/utterance", json={"session_id": sess, "transcript": "Yes", "language": "en-IN"})
    client.post("/api/receiving/utterance", json={"session_id": sess, "transcript": "10 received", "language": "en-IN"})
    client.post("/api/receiving/utterance", json={"session_id": sess, "transcript": "Confirm", "language": "en-IN"})
    done = client.post("/api/receiving/utterance", json={"session_id": sess, "transcript": "Confirm", "language": "en-IN"}).json()
    return done["grn_id"], done["grn_number"]


def test_required_tamil_tamlish_paraphrases():
    grns = [{"id": "g1", "grn_number": "GRN-20261130-0001", "po_number": "PO-101", "supplier_name": "Fresh Farms", "received_date": "30-Nov-2026 10:00 AM"}]
    cases = [
        ("Latest GRN kaatu", "OPEN_LATEST_GRN", "open_grn"),
        ("Kadaisi GRN ah open pannu", "OPEN_LATEST_GRN", "open_grn"),
        ("GRN page ku po", "OPEN_LATEST_GRN", "open_grn"),
        ("Delivery history thora", "OPEN_DELIVERY_HISTORY", "navigate"),
        ("Namma delivery details ellam kaatu", "OPEN_DELIVERY_HISTORY", "navigate"),
        ("Last delivery report download pannu", "DOWNLOAD_LATEST_REPORT", "download_grn"),
        ("Kadaisi report eduthu kudu", "DOWNLOAD_LATEST_REPORT", "download_grn"),
        ("Delivery report ah download pannidu", "DOWNLOAD_LATEST_REPORT", "download_grn"),
    ]
    for phrase, expected_sem, expected_action in cases:
        res = parse_global_voice_command(phrase, current_page="home", grns=grns, context_key="test_req")
        assert res["semantic_intent"] == expected_sem, f"Failed semantic_intent for {phrase!r}: {res}"
        assert res["intent"] == expected_action, f"Failed action for {phrase!r}: {res}"
        assert res["status"] == "ok", f"Expected status=ok for {phrase!r}: {res}"


def test_held_out_unseen_paraphrases_and_asr_spelling_variants():
    held_out = [
        ("Kadasi grn ah kattu", "OPEN_LATEST_GRN"),
        ("Namma past deliveries list thira", "OPEN_DELIVERY_HISTORY"),
        ("Andha kadaisi report ah eduthu kodu", "DOWNLOAD_LATEST_REPORT"),
        ("Settings page ku po", "OPEN_SETTINGS"),
        ("Home screen ku po", "OPEN_DASHBOARD"),
        ("Puthu supplier add panidu", "OPEN_SUPPLIERS"),
        ("Puthu purchase order create pannunga", "OPEN_PURCHASE_ORDERS"),
        ("Supplier invoice entry open panidu", "OPEN_INVOICES"),
        ("Sarakku receiving start pannunga", "START_NEW_RECEIVING"),
    ]
    for phrase, expected_sem in held_out:
        sem = interpret_semantic_intent(phrase, context_key="held_out")
        assert sem["semantic_intent"] == expected_sem, f"Held-out failed for {phrase!r}: {sem}"
        assert sem["policy_decision"] == "high_execute", f"Expected high_execute for {phrase!r}: {sem}"


def test_normalizer_preserves_po_numbers_while_mapping_directional_ku_po():
    assert "po 105" in normalize_bilingual_command("PO 105")
    assert "go" in normalize_bilingual_command("GRN page ku po")


def test_unrecognized_and_ambiguous_commands_never_execute_arbitrarily():
    res_unknown = parse_global_voice_command("What is the cricket score in Chennai today")
    assert res_unknown["status"] == "clarify"
    assert res_unknown["intent"] in ("unknown", "clarify")

    grns = [
        {"id": "g2", "grn_number": "GRN-2", "po_number": "PO-2", "supplier_name": "Alpha", "received_date": "30-Nov-2026"},
        {"id": "g1", "grn_number": "GRN-1", "po_number": "PO-1", "supplier_name": "Beta", "received_date": "29-Nov-2026"},
    ]
    # Generic report download with multiple GRNs asks clarification rather than guessing
    res_ambig = parse_global_voice_command("Report ah eduthu kudu", grns=grns, context_key="ambig_ctx")
    assert res_ambig["semantic_intent"] == "DOWNLOAD_LATEST_REPORT"
    assert res_ambig["status"] == "ambiguous"


def test_conversational_context_followup_commands():
    client = TestClient(app)
    g1_id, g1_num = _seed_grn(client, "PO-801", "Alpha Farms")
    g2_id, g2_num = _seed_grn(client, "PO-802", "Beta Farms")

    # Step 1: open latest GRN (g2, newest)
    r1 = client.post("/api/voice/command", json={"transcript": "Latest GRN kaatu", "context_id": "ctx_follow"})
    assert r1.status_code == 200
    assert r1.json()["command"]["intent"] == "open_grn"
    opened_id = r1.json()["command"]["grn_id"]

    # Step 2: follow-up anaphoric download ("athai download pannu")
    r2 = client.post("/api/voice/command", json={"transcript": "athai download pannu", "context_id": "ctx_follow"})
    assert r2.status_code == 200
    assert r2.json()["command"]["intent"] == "download_grn"
    assert r2.json()["command"]["grn_id"] == opened_id

    # Step 3: follow-up ordinal ("next one kaatu") -> moves to the other GRN
    r3 = client.post("/api/voice/command", json={"transcript": "next one kaatu", "context_id": "ctx_follow"})
    assert r3.status_code == 200
    assert r3.json()["command"]["intent"] == "open_grn"
    assert r3.json()["command"]["grn_id"] in (g1_id, g2_id)
    assert r3.json()["command"]["grn_id"] != opened_id


def test_adaptive_learning_requires_confirmation_and_prevents_duplicates(tmp_path):
    learned_file = tmp_path / "learned.json"
    clf = SemanticIntentClassifier(learned_path=learned_file)

    # Unconfirmed prediction must never be stored
    r_unconf = clf.record_confirmed_correction("bill book kaami", "OPEN_INVOICES", confirmed=False)
    assert r_unconf["stored"] is False

    # Unallowlisted intent rejected
    r_bad = clf.record_confirmed_correction("bill book kaami", "DROP_DATABASE", confirmed=True)
    assert r_bad["stored"] is False

    # Confirmed correction is stored and immediately improves classification
    r_ok = clf.record_confirmed_correction("bill book kaami", "OPEN_INVOICES", confirmed=True)
    assert r_ok["stored"] is True

    # Duplicate rejected
    r_dup = clf.record_confirmed_correction("bill book kaami", "OPEN_INVOICES", confirmed=True)
    assert r_dup["stored"] is False
    assert r_dup["reason"] == "duplicate_example"

    cls_res = clf.classify(normalize_bilingual_command("bill book kaami"))
    assert cls_res["intent"] == "OPEN_INVOICES"
    assert cls_res["confidence"] >= 0.9


def test_semantic_intent_latency_under_5ms():
    queries = [
        "Latest GRN kaatu",
        "Kadaisi GRN ah open pannu",
        "Delivery history thora",
        "Kadaisi report eduthu kudu",
        "Settings page ku po",
    ] * 4
    latencies = []
    for q in queries:
        res = interpret_semantic_intent(q, context_key="lat_bench")
        latencies.append(res["timings"]["normalization_ms"] + res["timings"]["classification_ms"])
    avg_ms = sum(latencies) / len(latencies)
    max_ms = max(latencies)
    assert avg_ms < 5.0, f"Average classification latency too high: {avg_ms:.3f}ms"
    assert max_ms < 15.0, f"Max classification latency too high: {max_ms:.3f}ms"


def test_negation_and_mixed_polarity_safety():
    grns = [
        {"id": "g1", "grn_number": "GRN-1", "po_number": "PO-1", "supplier_name": "Alpha", "received_date": "30-Nov-2026"},
    ]
    for utt in [
        "Don't open latest GRN",
        "Delivery history thora vendam",
        "Never open settings",
        "Report download pannadha",
        "கடைசி GRN திறக்க வேண்டாம்",
        "Stop, don't open deliveries",
        "Cancel, do not save report",
    ]:
        res = parse_global_voice_command(utt, grns=grns, context_key="neg_test")
        assert res["status"] != "ok", f"Negated utterance executed unexpectedly: {utt} -> {res}"
        assert res["intent"] in ("rejected", "clarify", "unknown"), f"Unexpected intent for {utt}: {res}"

    # Negated clause followed by distinct positive command resolves to the positive command
    mixed = parse_global_voice_command("Don't open settings, open home", grns=grns, context_key="neg_mixed")
    assert mixed["status"] == "ok"
    assert mixed["semantic_intent"] == "OPEN_DASHBOARD"


def test_questions_vs_polite_requests_and_conflicts():
    grns = [
        {"id": "g1", "grn_number": "GRN-1", "po_number": "PO-1", "supplier_name": "Alpha", "received_date": "30-Nov-2026"},
    ]
    for q in [
        "Where is delivery history?",
        "Will it open settings if I speak?",
        "GRN open panna mudiyuma?",
        "How do I use voice here?",
    ]:
        res = parse_global_voice_command(q, grns=grns, context_key="q_test")
        assert res["status"] != "ok", f"Question executed unexpectedly: {q} -> {res}"

    polite = parse_global_voice_command("Could you please open settings for me?", grns=grns, context_key="polite_test")
    assert polite["status"] == "ok"
    assert polite["semantic_intent"] == "OPEN_SETTINGS"

    conflict = parse_global_voice_command("History open pannu, latest GRN download pannu", grns=grns, context_key="conflict_test")
    assert conflict["status"] == "clarify"
    assert conflict["conflict_status"] == "conflict_detected"


def test_out_of_domain_and_tamil_nfc_suffix_normalization():
    for ood in [
        "Play some Tamil songs",
        "Lock the back door",
        "What is the weather in Chennai?",
    ]:
        res = parse_global_voice_command(ood, context_key="ood_test")
        assert res["status"] != "ok", f"Out-of-domain utterance executed: {ood} -> {res}"

    norm = normalize_bilingual_command("கடைசி grn அறிக்கையை திற")
    assert "latest" in norm
    assert "report" in norm
    assert "open" in norm
