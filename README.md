# Supplier Delivery Truth Checker (சப்ளையர் சரக்கு சரிபார்ப்பு அமைப்பு)

A fully voice-controlled goods receiving and supplier accountability web application built specifically for small Indian businesses. 

Receiving warehouse staff can speak naturally in **Tamil (தமிழ்)**, **Indian English**, and **Tanglish (Tamil-English mixed speech)**. The system verifies goods against Purchase Orders, tracks missing and damaged goods separately, executes exact deterministic calculations for supplier deductions, and generates a formal Goods Received Note (GRN) and Supplier Discrepancy Debit Note report.

---

## 🌟 Core Architecture & Guarantees

1. **Voice-First Operation**:
   - Hands-free spoken workflow: Identifies suppliers, guides line-item inspection, clarifies quantities, asks confirmation, and creates GRN reports without typing.
   - **Primary Multilingual ASR (Optional)**: Sarvam AI **Saaras v4** (`model="saaras:v4"`, `mode="codemix"`, `language_code="unknown"`) via backend `POST /api/receiving/audio` with VAD-segmented `MediaRecorder` uploads and dynamic warehouse keyterms.
   - **Automatic Fallback ASR**: Browser Web Speech API (`ta-IN` / `en-IN`) + accessible text fallback when `SARVAM_API_KEY` is not set or offline.
   - Natural speech synthesis feedback via Web SpeechSynthesis with automatic mic pause during TTS playback.

2. **Deterministic Calculations & Zero AI Hallucination**:
   - All arithmetic, shortage calculation, damage deduction, item pricing, and Debit Note amounts are computed with deterministic Python code.
   - No LLM is involved in financial arithmetic.

3. **Empty Database by Default**:
   - SQLite database initializes completely empty.
   - Zero fictional or mock records seeded. All records originate from actual purchase orders and deliveries.

4. **Zero Mandatory API Keys**:
   - Runs 100% offline and standalone without requiring paid cloud API keys.

---

## 🚀 Quickstart & Setup

### Prerequisites
- Python 3.10+
- Modern Web Browser (Google Chrome or Microsoft Edge recommended for native Tamil & English Web Speech API support)
- Docker & Docker Compose (optional for containerized deployment)

### 1. Local Python Setup

Copy `.env.example` to `.env` if you want to enable optional Sarvam Saaras v4 code-mixed ASR (application starts and works without any API keys using the Web Speech fallback):

```bash
cd supplier-delivery-truth-checker
cp .env.example .env
# Optional: set SARVAM_API_KEY=<your-key> in .env or environment
```

```bash
cd supplier-delivery-truth-checker

# Create virtual environment
python -m venv venv

# Activate virtual environment
# Windows:
.\venv\Scripts\activate
# Linux/macOS:
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Run server
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

Open your browser at: `http://localhost:8000`

---

### 2. Docker Compose Deployment

```bash
cd supplier-delivery-truth-checker
docker compose up --build
```

Access the application at `http://localhost:8000`.

---

## 🧪 Automated Test Suite

Run the full automated test suite (including Tamil numeral parsing, Tanglish extraction, 3-way reconciliation, and end-to-end conversational workflow):

```bash
cd supplier-delivery-truth-checker
python -m pytest tests/ -vv -s --tb=short
```

### Test Coverage Summary:
- `tests/test_core.py`:
  - `test_tamil_number_parsing`: Verifies Tamil word numerals (ஒன்று, ஐந்து, பத்து, இருபது, நாப்பத்தி அஞ்சு, நூறு).
  - `test_spoken_quantities_extraction_tamil`: Tests natural Tamil utterance *"நாப்பத்தி அஞ்சு மூட்டை வந்தது ஐந்து சேதம்"*.
  - `test_spoken_quantities_extraction_english`: Tests English utterance *"50 bags received and 3 damaged"*.
  - `test_spoken_quantities_extraction_tanglish`: Tests code-mixed utterance *"40 bag vanthuchu, 2 damage"*.
  - `test_reconcile_clean_delivery`: Verifies zero discrepancy arithmetic.
  - `test_reconcile_with_shortage_and_damage`: Verifies exact line-item shortage and damage debit calculations.
  - `test_delivery_level_reconciliation`: Verifies multi-item reconciliation totals.
  - `test_supplier_name_matching`: Fuzzy and phonetic supplier lookup.
- `tests/test_e2e_workflow.py`:
  - `test_full_conversational_receiving_flow`: Simulates the complete 7-turn spoken dialogue from initial supplier call, line item inspection, confirmation, and GRN generation with audit logging.

---

## 🗣️ Supported Spoken Interactions

| Step | Example Spoken Input (Tamil) | Example Spoken Input (English / Tanglish) |
|---|---|---|
| **Identify Order** | *"ஸ்ரீ முருகன் டிரேடர்ஸ் வந்திருக்காங்க"* / *"PO-501"* | *"Sri Murugan Traders"* / *"Order PO-501"* |
| **Start Verification** | *"சரி தொடங்கலாம்"* / *"ஆமாம்"* | *"Yes, let's start"* / *"Confirm"* |
| **Inspect Item** | *"நாப்பத்தி அஞ்சு மூட்டை வந்தது, ஐந்து சேதம்"* | *"45 bags received, 5 damaged"* |
| **Confirm Item** | *"சரி"* / *"கரெக்ட்"* | *"Yes, correct"* |
| **Review & Generate GRN** | *"உறுதி செய்கிறேன்"* / *"அறிக்கை உருவாக்கு"* | *"Yes, confirm and generate GRN"* |
