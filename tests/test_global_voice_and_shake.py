"""Tests for Global Voice Control, GRN Download by Voice, and Shake-to-Activate."""
from pathlib import Path
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient

from backend.main import app, engine
from backend.database import Base
from backend.asr_service import ASRResult
from backend.global_voice_commands import parse_global_voice_command


@pytest.fixture(autouse=True)
def setup_clean_db():
    Base.metadata.create_all(bind=engine)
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


def test_global_navigation_and_settings_commands_english():
    cases = [
        ("Open home", "navigate", "home"),
        ("Go to dashboard", "navigate", "home"),
        ("Open receiving", "navigate", "receive"),
        ("Open delivery history", "navigate", "deliveries"),
        ("Show recent deliveries", "navigate", "deliveries"),
        ("Open impact page", "navigate", "impact"),
        ("Open settings", "navigate", "settings"),
        ("Go back", "go_back", None),
        ("Start receiving", "start_receiving", "receive"),
        ("Switch to dark mode", "set_theme", None),
        ("Switch to light mode", "set_theme", None),
        ("Use system theme", "set_theme", None),
        ("Change language to Tamil", "set_language", None),
        ("Change language to English", "set_language", None),
        ("Start listening", "start_listening", None),
        ("Stop listening", "stop_listening", None),
        ("Repeat that", "repeat", None),
        ("Cancel", "cancel", None),
    ]
    for phrase, expected_intent, expected_page in cases:
        res = parse_global_voice_command(phrase, current_page="home")
        assert res["intent"] == expected_intent, f"Failed for {phrase}: {res}"
        if expected_page:
            assert res.get("page") == expected_page


def test_global_commands_tamil_and_tanglish_variations():
    assert parse_global_voice_command("முகப்பு")["page"] == "home"
    assert parse_global_voice_command("டெலிவரி வரலாறு")["page"] == "deliveries"
    assert parse_global_voice_command("அமைப்புகள்")["page"] == "settings"
    assert parse_global_voice_command("தாக்கம்")["page"] == "impact"
    assert parse_global_voice_command("சரக்கு எடுக்கலாம்")["intent"] == "start_receiving"
    assert parse_global_voice_command("டார்க் மோடு")["theme"] == "dark"
    assert parse_global_voice_command("லைட் மோடு")["theme"] == "light"
    assert parse_global_voice_command("உதவி")["intent"] == "help"
    assert parse_global_voice_command("நிறுத்து")["intent"] == "stop_listening"
    assert parse_global_voice_command("மீண்டும் கூறு")["intent"] == "repeat"


def test_page_specific_help_commands():
    client = TestClient(app)
    for page in ("home", "receive", "deliveries", "impact", "settings"):
        r = client.post("/api/voice/command", json={"transcript": "Help", "current_page": page})
        assert r.status_code == 200
        cmd = r.json()["command"]
        assert cmd["intent"] == "help"
        assert cmd["page"] == page
        assert len(cmd["response_text"]) > 10


def test_voice_command_audio_endpoint_sarvam_mock():
    client = TestClient(app)
    with patch("backend.main.transcribe_audio_sarvam") as mock_asr:
        mock_asr.return_value = ASRResult(
            transcript="Open delivery history",
            engine="sarvam",
            model="saaras:v4",
            mode="codemix",
            detected_language="en-IN",
            latency_ms=25.0,
        )
        r = client.post(
            "/api/voice/command-audio",
            data={"current_page": "home", "language": "unknown"},
            files={"audio": ("utterance.wav", b"RIFFmockwav", "audio/wav")},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["transcript"] == "Open delivery history"
        assert body["command"]["intent"] == "navigate"
        assert body["command"]["page"] == "deliveries"


def test_grn_download_latest_specific_missing_and_ambiguous():
    client = TestClient(app)
    # Missing GRN when none match
    r_missing = parse_global_voice_command("Download the GRN report", grns=[])
    assert r_missing["intent"] == "download_grn"
    assert r_missing["status"] == "missing"

    # Seed two real GRNs in test_suite.db
    grn1_id, grn1_num = _seed_grn(client, "PO-701", "Kaveri Farms", "Rice")
    grn2_id, grn2_num = _seed_grn(client, "PO-702", "Cauvery Agro", "Wheat")

    # Download latest GRN
    r_latest = client.post(
        "/api/voice/command",
        json={"transcript": "Download the latest report", "current_page": "deliveries"},
    )
    assert r_latest.status_code == 200
    cmd_latest = r_latest.json()["command"]
    assert cmd_latest["intent"] == "download_grn"
    assert cmd_latest["status"] == "ok"
    assert cmd_latest["grn_id"] in (grn1_id, grn2_id)

    # Download specific GRN by GRN number
    r_spec = client.post(
        "/api/voice/command",
        json={"transcript": f"Download GRN {grn1_num}", "current_page": "deliveries"},
    )
    assert r_spec.status_code == 200
    assert r_spec.json()["command"]["grn_id"] == grn1_id
    assert r_spec.json()["command"]["grn_number"] == grn1_num

    # Download specific GRN by supplier name
    r_supp = client.post(
        "/api/voice/command",
        json={"transcript": "Download Kaveri Farms report", "current_page": "deliveries"},
    )
    assert r_supp.status_code == 200
    assert r_supp.json()["command"]["grn_id"] == grn1_id

    # Ambiguous generic request when multiple GRNs exist and no selected_grn_id
    r_ambig = client.post(
        "/api/voice/command",
        json={"transcript": "Download the GRN report", "current_page": "deliveries"},
    )
    assert r_ambig.status_code == 200
    assert r_ambig.json()["command"]["status"] == "ambiguous"
    assert len(r_ambig.json()["command"]["candidates"]) >= 2

    # Unrecognized GRN number -> missing
    r_unknown = client.post(
        "/api/voice/command",
        json={"transcript": "Download GRN-99999999-XXXX", "current_page": "deliveries"},
    )
    assert r_unknown.status_code == 200
    assert r_unknown.json()["command"]["status"] == "missing"

    # Existing report endpoint with download=1 sets attachment header
    dl = client.get(f"/api/grns/{grn1_id}/html?download=1")
    assert dl.status_code == 200
    assert f'filename="{grn1_num}.html"' in dl.headers.get("content-disposition", "")


def test_shake_activation_safeguards_and_ui_controls():
    app_js = (Path(__file__).resolve().parent.parent / "frontend" / "app.js").read_text(encoding="utf-8")
    index_html = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")

    # Disabled by default in Settings UI
    assert 'id="toggle-shake-activate"' in index_html
    assert 'id="btn-disable-shake"' in index_html
    assert 'id="motion-permission-status"' in index_html
    assert 'id="global-mic-btn"' in index_html

    # Safeguards in app.js
    assert "let shakeEnabled = false;" in app_js
    assert "document.hidden" in app_js
    assert "if (isRecognitionActive || isRecordingUtterance || isSystemSpeaking) return;" in app_js
    assert "SHAKE_COOLDOWN_MS = 4000;" in app_js
    assert "DeviceMotionEvent.requestPermission" in app_js
    assert "Unsupported motion sensor" in app_js
    assert "activateGlobalListening();" in app_js


def test_updated_onboarding_and_voice_ui_discoverability():
    app_js = (Path(__file__).resolve().parent.parent / "frontend" / "app.js").read_text(encoding="utf-8")
    index_html = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")

    # Welcome & Dashboard messaging
    assert "Your deliveries. Your voice. Verified." in index_html
    assert "Tap the microphone to control any page using voice" in index_html

    # 15-Second Live Soundcheck onboarding content
    assert 'id="onboarding-flow"' in index_html
    assert "Catch shortages before the truck leaves." in index_html
    assert 'id="onb-step-1"' in index_html
    assert 'id="onb-step-2"' in index_html
    assert 'id="onb-orb-btn"' in index_html
    assert 'id="btn-onb-simulate"' in index_html

    # Version-aware onboarding & What's New banner
    assert 'const ONBOARDING_VERSION = "2";' in app_js
    assert 'sdtc_onboarded_v2' in app_js
    assert 'id="whats-new-voice-card"' in index_html
    assert "New: Global Voice Control" in index_html

    # Global mic state hints & Settings Voice Controls
    assert "Listening for a command" in app_js
    assert "Understanding your request" in app_js
    assert 'id="btn-settings-voice-help"' in index_html
    assert "printSpecificGRN" in app_js

