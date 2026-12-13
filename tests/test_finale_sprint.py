"""Finale sprint regressions: 1-tap demo reset + mentor telemetry fields on voice turns."""
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.database import Base
from backend.main import app, engine
from backend.voice_orchestrator import COPILOT_SESSIONS, _map_nlu_path

client = TestClient(app)


@pytest.fixture(autouse=True)
def ensure_schema():
    # Earlier modules (e2e/forensic) drop tables at teardown; make sure this module
    # always starts with a live schema without disturbing later modules.
    Base.metadata.create_all(bind=engine)
    yield


def test_nlu_path_labels_collapse_to_two_tiers():
    assert _map_nlu_path("fast_deterministic") == "deterministic"
    assert _map_nlu_path("tier2_fast_nlu") == "deterministic"
    assert _map_nlu_path("groq_orchestrator") == "tier2_llm_fallback"


def test_demo_reset_endpoint_is_idempotent_and_restores_demo_ledger():
    first = client.post("/api/demo/reset")
    assert first.status_code == 200
    first_body = first.json()
    assert first_body["status"] == "ok"
    assert first_body["seeded"] is True
    assert first_body["suppliers"] >= 2
    assert first_body["grns"] >= 6
    assert first_body["invoices"] >= 1
    assert first_body["open_claims"] == 2

    # Second call converges on the exact same demo state (idempotent).
    second = client.post("/api/demo/reset")
    assert second.status_code == 200
    second_body = second.json()
    assert second_body["suppliers"] == first_body["suppliers"]
    assert second_body["grns"] == first_body["grns"]
    assert second_body["invoices"] == first_body["invoices"]
    assert second_body["open_claims"] == first_body["open_claims"]

    suppliers = client.get("/api/suppliers").json()
    kumar = next(s for s in suppliers if s["name"] == "Kumar Electricals")
    murugan = next(s for s in suppliers if s["name"] == "Sri Murugan Traders")
    assert kumar and murugan

    invoices = client.get("/api/invoices").json()
    assert any(inv["invoice_number"] == "INV-KE-408" for inv in invoices)

    grns = client.get("/api/grns").json()
    open_total = sum(g["total_discrepancy_value"] for g in grns if g["dispute_status"] == "OPEN")
    assert open_total == 18400.0
    kumar_grns = [g for g in grns if g["supplier_name"] == "Kumar Electricals"]
    assert any(g["dispute_status"] == "OPEN" and g["total_discrepancy_value"] == 6400.0 for g in kumar_grns)

    kumar_summary = client.get(f"/api/suppliers/{kumar['id']}/summary").json()
    assert kumar_summary["open_claims_count"] >= 1
    assert kumar_summary["total_disputed_value"] > 0


def test_demo_reset_clears_in_memory_copilot_sessions():
    sid = f"finale-reset-{uuid.uuid4().hex[:6]}"
    COPILOT_SESSIONS[sid] = {"pending_draft": {"item": "LED Bulb"}, "draft_generation": 3}

    res = client.post("/api/demo/reset")
    assert res.status_code == 200
    assert sid not in COPILOT_SESSIONS


def test_copilot_turn_exposes_mentor_trace_fields():
    sid = f"finale-trace-{uuid.uuid4().hex[:6]}"
    res = client.post(
        "/api/copilot/turn",
        json={"session_id": sid, "transcript": "8 boxes arrived, 12 each, 2 damaged"},
    )
    assert res.status_code == 200
    body = res.json()

    assert body["nlu_path"] in ("deterministic", "tier2_llm_fallback")
    assert body["lang_mode"] == "en"
    assert isinstance(body["draft_generation"], int)
    assert body["draft_generation"] >= 0
    assert body["financial_math"] == "python_deterministic"
    assert body["turn_id"]


def test_copilot_turn_trace_fields_reflect_live_draft_generation():
    sid = f"finale-trace-draft-{uuid.uuid4().hex[:6]}"
    injected = client.post(
        "/api/copilot/inject-invoice",
        json={
            "session_id": sid,
            "scanned": {
                "supplier_name": "Kumar Electricals",
                "item_name": "LED Bulb 9W",
                "invoiced_qty": 120,
                "unit": "piece",
                "unit_price": 120,
            },
        },
    )
    assert injected.status_code == 200
    assert COPILOT_SESSIONS[sid]["draft_generation"] == 1

    res = client.post("/api/copilot/turn", json={"session_id": sid, "transcript": "hello"})
    assert res.status_code == 200
    body = res.json()
    assert body["draft_generation"] == COPILOT_SESSIONS[sid].get("draft_generation", 0)
    assert body["draft_generation"] >= 1
    assert body["nlu_path"] in ("deterministic", "tier2_llm_fallback")
    assert body["lang_mode"] in ("en", "tanglish")
