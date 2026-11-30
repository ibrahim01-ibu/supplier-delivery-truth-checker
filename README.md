# Supplier Delivery Truth Checker (SDTC)

**Supplier Delivery Truth Checker (சப்ளையர் சரக்கு சரிபார்ப்பு அமைப்பு)** is a voice-operable goods receiving, purchase-order verification, and supplier discrepancy accountability web application built for small Indian businesses.

---

## 1. Overview

Receiving and warehouse staff can operate the application in **Tamil (தமிழ்)**, **Indian English**, and **Tamlish (Romanized/code-mixed Tamil-English)** using either voice commands or standard typing/clicking. The system verifies physical deliveries against Purchase Orders (POs) and Supplier Invoices, tracks shortages, damages, and overbilling separately using deterministic Python arithmetic, and generates formal Goods Received Notes (GRNs) and Discrepancy Debit Note reports.

---

## 2. Problem Statement

Small and mid-sized warehouses frequently face:
- Manual, paper-based delivery checks that miss quantity shortages, damaged goods, or invoice overbilling.
- Language barriers in voice interfaces that assume fluent English and fail on natural Tamil or Tamil-English code-mixed speech.
- Risk of unintended actions when voice systems misinterpret negations (*"don't open..."*), questions (*"where is..."*), or background speech.

---

## 3. Proposed Solution

SDTC combines:
- A **dual-path multilingual voice pipeline** (optional Sarvam AI Saaras v4 `codemix` ASR with automatic browser Web Speech API and manual UI fallbacks).
- A **low-latency bilingual semantic intent engine** paired with a **deterministic safety & speech-act layer** that blocks negated, questioning, conflicting, and out-of-domain utterances before any action executes.
- A **conversational state machine** for goods receiving, plus voice-guided workflows for adding Suppliers, Purchase Orders, and Supplier Invoices with explicit confirmation before database writes.
- **Deterministic 3-way reconciliation** (PO vs. Invoice vs. Physical Receipt) with zero LLM involvement in financial calculations.

---

## 4. Core Features

- **Voice-Operated Goods Receiving**: Guided turn-by-turn inspection, Tamil/English/Tamlish numeral and quantity parsing, contextual corrections, shortage/damage tracking, and confirmation before saving GRNs.
- **Voice-Operated Master Data & Forms**: Conversational workflows to create Suppliers, Purchase Orders (multi-item), and Supplier Invoices, with manual form controls always available.
- **Global Voice Navigation & Controls**: Natural-language navigation (`Home`, `Receive`, `Delivery History`, `Settings`, `Impact`, `Latest GRN`, `Download/Print Report`, `Theme`, `Language`, `Help`) plus optional shake-to-listen activation on supported mobile devices.
- **Safety-First Intent Gating**: Clause segmentation, English/Tamil/Tamlish negation detection, question vs. polite-request disambiguation, multi-clause conflict detection, and out-of-domain rejection.
- **3-Way Reconciliation & GRN Reporting**: Deterministic calculation of ordered, invoiced, received, damaged, missing, and overbilled quantities, plus printable/downloadable HTML GRN & Debit Note reports.
- **Zero Mandatory API Keys**: Runs locally without cloud keys using browser Web Speech API and text/click inputs.

---

## 5. Technical Architecture

```
Microphone (Mobile / Desktop Browser)
   │  VAD + MediaRecorder (.wav)        [Fallback: Web Speech API / Text Input]
   ▼
FastAPI Backend (backend/main.py)
   ├── /api/asr/status, /api/receiving/audio, /api/voice/command-audio, /api/voice/workflow/audio
   │      └── backend/asr_service.py (Optional Sarvam Saaras v4 codemix)
   ├── Global Voice Routing (backend/global_voice_commands.py)
   │      ├── backend/voice_safety_layer.py (clause split, negation, speech-act, domain grounding)
   │      └── backend/semantic_intent_engine.py (NFC normalizer + TF-IDF/char n-gram classifier + slots/context)
   ├── Receiving State Machine (backend/receiving_state_machine.py + backend/voice_parser.py)
   ├── Form Voice Workflows (backend/voice_form_workflows.py + backend/voice_form_entities.py)
   ├── Reconciliation & GRN Reports (backend/reconciliation.py + backend/grn_report.py)
   └── SQLite Persistence (backend/database.py → local truth_checker.db)
```

---

## 6. Technology Stack

- **Backend**: Python 3.10+, FastAPI, Uvicorn, Pydantic v2, SQLAlchemy 2.x, SQLite (`truth_checker.db`)
- **Frontend**: Vanilla HTML5, CSS3, JavaScript (`frontend/index.html`, `frontend/style.css`, `frontend/app.js`), Web Audio API VAD, MediaRecorder, Web Speech API (recognition + SpeechSynthesis)
- **ASR (Optional)**: Sarvam AI Saaras v4 (`saaras:v4`, `mode="codemix"`) via `httpx`
- **Testing & Containerization**: `pytest`, FastAPI `TestClient`, Docker & Docker Compose

---

## 7. Voice-Processing Workflow

1. **Audio Capture**: Browser VAD detects speech segments and records WAV audio (or falls back to Web Speech API if Sarvam is unconfigured/unavailable).
2. **Transcription**: `backend/asr_service.py` sends audio with domain keyterms to Sarvam Saaras v4 when `SARVAM_API_KEY` is configured.
3. **Safety & Intent Understanding**:
   - `voice_safety_layer.py` segments clauses, checks negation markers, classifies speech acts, and verifies SDTC domain grounding.
   - `semantic_intent_engine.py` normalizes Tamil Unicode (NFC), Tamlish, and ASR spelling variants, then classifies via cached TF-IDF + character n-gram cosine similarity.
4. **Action Routing & TTS**: `global_voice_commands.py` or `receiving_state_machine.py` / `voice_form_workflows.py` executes allowlisted actions or returns a clarification/rejection prompt spoken back to the user.

---

## 8. Tamil / Tamlish & Code-Mixed Language Support

- Supports Tamil script (e.g., `"கடைசி grn ஐ காட்டுங்க"`, `"டெலிவரி வரலாறு காட்டு"`), Romanized Tamil/Tamlish (e.g., `"Kadaisi GRN ah open pannu"`, `"Delivery history thora"`), and Indian English.
- Parses Tamil spoken numerals (e.g., `ஒன்று`, `ஐந்து`, `நாப்பத்தி அஞ்சு`, `நூறு`) and mixed quantity phrases (`"40 bag vanthuchu, 2 damage"`) in `backend/voice_parser.py`.
- Preserves record identifiers such as `PO-105` while normalizing directional particles like `ku po`.

---

## 9. Semantic Intent & Safety Architecture

Every global voice utterance passes through `evaluate_safety_policy()` before any allowlisted action can run:
- **Negations** (`"Don't open latest GRN"`, `"Delivery history thora vendam"`, `"திறக்க வேண்டாம்"`): Rejected with `NO_EXECUTION`.
- **Non-executable Questions** (`"Where is delivery history?"`, `"GRN open panna mudiyuma?"`): Return clarification without executing actions; polite requests (`"Could you please open settings for me?"`) are permitted when unambiguous.
- **Conflicting / Multi-Clause Commands** (`"History open pannu, latest GRN download pannu"`): Trigger clarification listing candidate actions.
- **Out-of-Domain Speech** (`"Play some Tamil songs"`, `"Lock the back door"`): Rejected safely.

### Evaluation & Test Results
- **Reproducible Automated Test Suite (`tests/`)**: `60 passed, 0 failed` via `pytest tests/ -v --tb=short` (includes Tamil/Tanglish numeral parsing, 55-utterance code-mixed benchmark in `tests/test_codemix_benchmark.py`, 3-way reconciliation, safety gating, and end-to-end API workflows).
- **Internal Pre-Release Adversarial Evaluations** *(run locally during development; external evaluation scripts are not bundled in this repository)*:
  - 308-utterance held-out evaluation: `304/308 (98.7%)` overall (`146/150` held-out paraphrases, `0` false executions across `36` negations, `24` non-executable questions, `30` conflict/ambiguous cases, and `36` out-of-domain utterances).
  - 220-utterance adversarial regression evaluation: `213/220 (96.8%)` overall (`0` false executions across safety categories).

---

## 10. Supplier, PO, Invoice, Receiving & GRN Workflows

- **Suppliers**: Create and search suppliers (`backend/voice_form_workflows.py`, `/api/suppliers`).
- **Purchase Orders**: Create multi-item POs with quantity/unit/price voice corrections and duplicate-PO prevention (`/api/purchase-orders`).
- **Supplier Invoices**: Register invoices linked to existing POs with supplier/PO validation (`/api/invoices`).
- **Goods Receiving & GRN**: Interactive line-by-line receiving (`/api/receiving/start`, `/api/receiving/audio`, `/api/receiving/utterance`) producing persisted GRNs (`/api/grns`, `/api/grns/{grn_id}/html`).

---

## 11. Reconciliation Logic

Implemented deterministically in `backend/reconciliation.py`:
- Tracks **Ordered Qty (PO)**, **Invoiced Qty**, **Received Good Qty**, **Damaged Qty**, and **Missing/Shortage Qty** independently.
- Computes **Invoice Overbilling** (`invoiced_qty - ordered_qty` when positive), **Shortage Deduction**, and **Damage Deduction** separately, along with total payable vs. discrepancy debit amounts.

---

## 12. Installation & Environment Configuration

### Prerequisites
- Python 3.10+
- Modern browser (Chrome or Edge recommended)
- Docker & Docker Compose (optional)

### Environment Variables
Copy `.env.example` to `.env` (optional; the app runs without `SARVAM_API_KEY`):

```bash
cp .env.example .env
```

`.env.example` variables:
- `SARVAM_API_KEY=` (optional; leave blank for Web Speech / manual mode)
- `SARVAM_LANGUAGE_CODE=unknown`
- `SARVAM_ASR_TIMEOUT=15.0`
- `PORT=8000`

---

## 13. Local Execution

```bash
python -m venv venv
# Windows:
.\venv\Scripts\activate
# Linux/macOS:
source venv/bin/activate

pip install -r requirements.txt
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

Open `http://localhost:8000`.

---

## 14. Docker Deployment (Zero-Configuration Quickstart)

### Prerequisites
- Docker Desktop (or Docker Engine + Docker Compose v2)
- No `.env` file, no `SARVAM_API_KEY`, and no pre-existing `truth_checker.db` are required.

### Start the Application (One Command)
```bash
docker compose up --build
```
Or run in detached mode:
```bash
docker compose up -d --build
```

Access the application in your browser at: **`http://localhost:8000`**

### Database Persistence
- Docker Compose mounts a named Docker volume (`sdtc_data`) at `/app/data` and sets `DATABASE_URL=sqlite:////app/data/truth_checker.db`.
- On first startup, the backend automatically creates `/app/data/truth_checker.db` and initializes an empty schema.
- Local non-Docker Python runs (`uvicorn backend.main:app ...`) continue to use `./truth_checker.db` by default, keeping local development data separate.

### Optional Sarvam AI Configuration
- Without `SARVAM_API_KEY`, `/api/asr/status` reports `sarvam_configured: false` and the UI automatically falls back to browser Web Speech API and manual text/click controls.
- To enable Sarvam Saaras v4 code-mixed ASR, copy `.env.example` to `.env` and set `SARVAM_API_KEY`, then restart the container.

### Stop, Restart & Preserve Data
- **Stop (preserves database volume)**: `docker compose stop` or `docker compose down`
- **Restart**: `docker compose up -d`
- **Warning**: Do **not** run `docker compose down -v` unless you intentionally want to wipe the `sdtc_data` database volume.

### Troubleshooting
- **Browser Web Speech fallback limitations**: Native `SpeechRecognition` is best supported in Google Chrome and Microsoft Edge over `http://localhost:8000` (secure context). Firefox, Safari, or offline/restricted environments may not support browser `SpeechRecognition`; manual typing and clicking remain fully functional on all screens.
- **Mobile Bluetooth audio**: If a Bluetooth headset/SCO link returns silent frames in Chrome, disconnect Bluetooth or switch to the phone's built-in microphone.
- **Health check**: Verify `http://localhost:8000/api/health` returns `{"status": "healthy", ...}` and `http://localhost:8000/api/asr/status` returns `200 OK`.

---

## 15. Test Execution

```bash
python -m pytest tests/ -v --tb=short
```

---

## 16. API Endpoint Overview

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Health check |
| `GET`, `POST` | `/api/suppliers` | List or create suppliers |
| `GET`, `POST` | `/api/purchase-orders` | List or create purchase orders |
| `GET`, `POST` | `/api/invoices` | List or register supplier invoices |
| `GET` | `/api/asr/status` | Check Sarvam ASR availability (never exposes secrets) |
| `POST` | `/api/receiving/start` | Start a receiving session |
| `POST` | `/api/receiving/audio` | Transcribe & process receiving audio |
| `POST` | `/api/receiving/utterance` | Process receiving text utterance |
| `GET` | `/api/grns` | List generated GRNs |
| `GET` | `/api/grns/{grn_id}/html` | Render printable/downloadable GRN HTML |
| `POST` | `/api/voice/command` | Classify & route global voice text command |
| `POST` | `/api/voice/command-audio` | Transcribe & route global voice audio |
| `POST` | `/api/voice/feedback` | Record user-confirmed intent feedback |
| `POST` | `/api/voice/workflow/start` | Start voice workflow for Supplier / PO / Invoice |
| `POST` | `/api/voice/workflow/utterance` | Process form workflow text turn |
| `POST` | `/api/voice/workflow/audio` | Transcribe & process form workflow audio |

---

## 17. Security Considerations

- `.env` and `truth_checker.db` are excluded from version control via `.gitignore`.
- `/api/asr/status` reports configuration status without returning `SARVAM_API_KEY`.
- Audio upload endpoints enforce size and multipart part-count limits (`MAX_AUDIO_BYTES`, `max_files=1`).
- Voice commands only execute allowlisted intents after passing deterministic safety checks; form/GRN writes require explicit user confirmation.

---

## 18. Current Limitations

- **ASR Dependency on Hardware/Network**: Sarvam Saaras v4 requires `SARVAM_API_KEY` and internet access; mobile Bluetooth SCO headsets that deliver empty audio frames can cause silent captures until routed through the device microphone.
- **Classification Scope**: Semantic intent classification is scoped to the predefined SDTC allowlist; complex multi-clause requests require user clarification rather than automatic multi-step execution.
- **Single-Node SQLite**: Uses local SQLite (`truth_checker.db`) suited for single-site or local evaluation use, not multi-tenant cloud clustering.
- **Licensing**: No `LICENSE` file is currently included in this repository; an explicit open-source or proprietary license selection by the repository owner is still required.

---

## 19. Future Development Opportunities

- Add an explicit `LICENSE` file chosen by the repository owner.
- Expand real-speaker Tamil/Tamlish warehouse audio benchmarks (`benchmarks/run_audio_benchmark.py`).
- Add role-based authentication and PostgreSQL support for multi-warehouse deployments.
- Support optional accounting/ERP export adapters (CSV/JSON) once target schemas are defined.
