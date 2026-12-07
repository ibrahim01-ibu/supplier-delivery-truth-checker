"""Tests for Phase 1 Groq Intelligence Layer (NLU + Invoice Vision OCR + fallback)."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.llm_extractor import (
    NLU_MODEL,
    VISION_MODEL,
    extract_invoice_from_image,
    parse_natural_utterance,
)
from backend.main import app


@pytest.mark.anyio
async def test_parse_natural_utterance_messy_tanglish_mock(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    mock_payload = {
        "intent": "record_delivery",
        "confidence": 0.96,
        "supplier": {"name": None, "phone": None, "city": None},
        "delivery_item": {
            "item_name": "Switches",
            "container_count": 8,
            "units_per_container": 12,
            "loose_units": 2,
            "direct_received_qty": None,
            "damaged_units": 2,
            "unit_label": "petti",
        },
        "invoice": {"supplier_name": None, "invoice_number": None, "items": []},
    }
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"choices": [{"message": {"content": json.dumps(mock_payload)}}]}

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False

    with patch("backend.llm_extractor.httpx.AsyncClient", return_value=mock_client):
        res = await parse_natural_utterance("Machan 8 petti vandhirukku, oru petti 12 piece, 2 loose, 2 damaged")

    assert res is not None
    assert res["intent"] == "record_delivery"
    assert res["delivery_item"]["container_count"] == 8
    assert res["delivery_item"]["units_per_container"] == 12
    assert res["delivery_item"]["loose_units"] == 2
    assert res["delivery_item"]["damaged_units"] == 2
    sent_json = mock_client.post.call_args.kwargs["json"]
    assert sent_json["model"] == NLU_MODEL
    assert sent_json["temperature"] == 0.0
    assert sent_json["response_format"] == {"type": "json_object"}


@pytest.mark.anyio
async def test_groq_timeout_and_missing_key_fallback(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    assert await parse_natural_utterance("45 bags received") is None
    assert await extract_invoice_from_image("AAAA", "image/jpeg") is None

    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    mock_client = AsyncMock()
    mock_client.post.side_effect = httpx.TimeoutException("timeout")
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False

    with patch("backend.llm_extractor.httpx.AsyncClient", return_value=mock_client):
        assert await parse_natural_utterance("45 bags received") is None


def test_invoice_scan_endpoint_mocked_ocr(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    ocr_json = {
        "supplier_name": "Kumar Electricals",
        "invoice_number": "INV-909",
        "invoice_date": "2026-12-06",
        "items": [{"name": "LED Bulb 9W", "billed_qty": 96.0, "unit": "piece", "unit_price": 85.0}],
    }
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"choices": [{"message": {"content": json.dumps(ocr_json)}}]}

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False

    client = TestClient(app)
    with patch("backend.llm_extractor.httpx.AsyncClient", return_value=mock_client):
        r = client.post(
            "/api/invoices/scan",
            files={"file": ("bill.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")},
        )
    assert r.status_code == 200
    data = r.json()
    assert data["supplier_name"] == "Kumar Electricals"
    assert data["invoice_number"] == "INV-909"
    assert data["items"][0]["billed_qty"] == 96.0
    sent_json = mock_client.post.call_args.kwargs["json"]
    assert sent_json["model"] == VISION_MODEL
    # Never auto-saves scanned invoice to DB
    inv_list = client.get("/api/invoices").json()
    assert all(inv["invoice_number"] != "INV-909" for inv in inv_list)


def test_fast_path_voice_intent_sub_5ms_and_bypasses_llm(monkeypatch):
    import time
    from backend.voice_parser import fast_path_voice_intent

    t0 = time.perf_counter()
    assert fast_path_voice_intent("sari")["intent"] == "confirm"
    assert fast_path_voice_intent("Aama")["intent"] == "confirm"
    assert fast_path_voice_intent("vendam")["intent"] == "cancel"
    assert fast_path_voice_intent("aduthathu")["intent"] == "next"
    assert fast_path_voice_intent("photo edu")["intent"] == "take_photo"
    assert fast_path_voice_intent("bill scan")["intent"] == "scan_invoice"
    assert fast_path_voice_intent("whatsapp anuppu")["intent"] == "send_whatsapp"
    # Quantity utterances must NEVER match fast-path
    assert fast_path_voice_intent("8 petti ok") is None
    assert fast_path_voice_intent("50 bags confirm") is None
    # Negated, question, and multi-action utterances must NEVER match fast-path
    assert fast_path_voice_intent("don't scan invoice") is None
    assert fast_path_voice_intent("can I scan invoice?") is None
    assert fast_path_voice_intent("take photo then scan invoice") is None
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 5.0

    # Even with GROQ_API_KEY configured, fast-path commands must NOT call Groq LLM
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    client = TestClient(app)
    with patch("backend.main.parse_natural_utterance", side_effect=AssertionError("LLM must not be called for fast-path")):
        r_cmd = client.post("/api/voice/command", json={"transcript": "sari", "current_page": "receive"})
        assert r_cmd.status_code == 200
        body = r_cmd.json()
        assert body["latency_path"] == "fast_deterministic"
        assert body["timing_ms"]["path"] == "fast_deterministic"
        assert body["timing_ms"]["nlu_ms"] < 5.0

        r_act = client.post("/api/receiving/utterance", json={"session_id": "fp-sess-1", "transcript": "photo edu", "language": "ta-IN"})
        assert r_act.status_code == 200
        act_body = r_act.json()
        assert act_body["ui_action"] == "take_photo"
        assert act_body["latency_path"] == "fast_deterministic"
        assert act_body["timing_ms"]["path"] == "fast_deterministic"
