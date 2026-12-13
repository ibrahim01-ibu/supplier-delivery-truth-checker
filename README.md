# Supplier Delivery Truth Checker (SDTC)

**Voice-first forensic goods receiving and supplier credit-note guard for Indian B2B distributors.**

- **Live Deployment:** https://supplier-delivery-truth-checker.onrender.com
- **Health Endpoint:** https://supplier-delivery-truth-checker.onrender.com/health
- **Status:** Production deployed on Render + Neon Postgres | 118/118 automated `pytest` tests passing

---

## 1. The Problem & User Reality

High-SKU Indian B2B distributors (electricals, hardware, pharma, FMCG) receive 15 to 30 inward supplier deliveries daily at noisy loading docks.

- **The 3-Minute Dock Bottleneck:** A clerk's hands are full of cartons while the tempo driver waits to leave. Nobody walks to a front-office PC to type line items into TallyPrime or Marg ERP. Discrepancies get scribbled on paper slips or dropped into WhatsApp chats and buried within 48 hours.
- **MSMED Act, 2006 (Section 2(b) & Section 15):** When buying from registered Micro or Small suppliers, failing to raise a written objection within **15 days** deems the goods accepted and locks the mandatory payment clock.
- **CGST Act, 2017 (Section 34(1)):** Only the **supplier** can issue a GST Credit Note for shortages or returns. When dock shortages and damaged returns are never logged, no Credit Note is issued and the buyer absorbs the missing stock's principal plus GST.
- **Illustrative Margin Impact:** For a distributor doing ₹5.0 Cr annual turnover at a 5% net margin (₹25.0L annual profit), just 1% unrecovered shortages and forgotten credit notes equals ₹5.0L—wiping out **20% of annual net profit**.

---

## 2. Proposed Solution & Why It Fits the User

SDTC replaces 3 to 5 minutes of skipped desktop data entry with a **15-second voice-first dock workflow**—requiring zero ERP setup, zero pre-loaded SKU catalog, zero bank/UPI access, and zero app installation for suppliers.

- **Modality Discipline:** Voice handles human intent, supplier counts, and mid-turn corrections while hands hold cartons. The camera handles printed alphanumeric batch/expiry codes (`BX9042-K7`) and forensic photo proof—avoiding error-prone spelling aloud.
- **Non-Invasive Adoption:** Sits in front of existing accounting software rather than replacing it, exporting native **TallyPrime Debit Note XML**.

### Hero 1 — Dockside Receiving & Legal Objection
1. **Scan or Speak:** Scan the supplier's paper bill or speak supplier and counts in English, Tamil, or Tanglish (with mid-turn corrections such as *"Wait no, make that 3 damaged"*).
2. **Capture Forensic Proof:** Snap a carton photo (SHA-256 hashed at capture and stored in Neon Postgres `BYTEA`) and confirm by voice.
3. **Zero-App Supplier Acknowledgment:** Share the `/verify/{grn_id}` link on WhatsApp. The supplier opens it in their mobile browser with zero login or install and taps **Acknowledge**.

### Hero 2 — Return Batch OCR & Pre-Payment Credit Note Guard
1. **Log Returns with Batch OCR:** Speak damaged or expired returns and scan printed batch/expiry stamps via Vision OCR.
2. **Voice Net Payable Guard:** Before transferring UPI or NEFT, the owner asks *"Pay Kumar Electricals 50,000."* Deterministic Python deducts all open credit notes for that exact `supplier_id` and speaks the Net Payable aloud.
3. **ERP Export & Settlement:** Export a one-click **TallyPrime Debit Note XML** and track internal settlement separately from supplier acknowledgment.

---

## 3. Core Features (Live in Production)

- **Multilingual Voice Pipeline:** Supports Indian English, Tamil, and Tanglish with strict per-turn language locking (`lang_mode`) across text responses and Edge TTS (`en-IN` / `ta-IN`).
- **Mid-Turn Edits & Off-Script Recovery:** Supports quantity, damage, and unit-price corrections without restarting the draft, and rejects out-of-scope chatter without wiping active inspection state.
- **Noisy-Hall Push-to-Talk (PTT) Guard:** Toggleable mode in Settings and the voice dock that hard-disables ambient VAD auto-triggering in 75–85 dB environments while preserving hands-free barge-in when off.
- **Deterministic Anomaly Gates:** Blocks impossible entries (such as damaged count exceeding received count or received exceeding 1.5x invoiced quantity) before database writes.
- **Forensic Custody & Attestation Split:** Evidence photos are SHA-256 hashed and persisted as Postgres `BYTEA`. Internal buyer `SETTLED` status is decoupled from `supplier_ack_status`; attempting to settle a `CONTESTED` claim returns HTTP `409`.
- **Developer Telemetry Drawer (`Trace`):** Hidden by default (toggled via Settings or triple-tapping the header) showing live `ASR Tier`, `NLU Path`, `Financial Math`, `Lang Mode`, `DraftGen`, `Turn ID`, `Latency`, and `DB`.
- **1-Tap Demo Reset:** `POST /api/demo/reset` cleanly restores demo suppliers, sample invoice `INV-KE-408`, and starting credit-note state across both SQLite and Postgres.

---

## 4. How the System Works Efficiently

**Core Architectural Principle:** Probabilistic AI only interprets speech and reads printed labels. Deterministic Python owns 100% of financial arithmetic, validation, and database state.

```text
[Mobile Browser: 16 kHz Audio DSP | PTT / <50ms Local Barge-In | Camera Proof]
                                      |
                                      v
[3-Tier ASR Failover: WisprFlow -> Sarvam Saaras -> Browser Web Speech API]
                                      |
                                      v
[Hybrid 2-Tier NLU: Deterministic Fast-Path + Indian Phonetic Repair + 1.5s Bounded Groq Fallback]
                                      |
                                      v
[Deterministic Python Financial Firewall: Anomaly Gates | draft_generation Concurrency | Zero LLM Math]
                                      |
                       +--------------+--------------+
                       v                             v
         [Neon Postgres (BYTEA Proof)]     [TallyPrime Debit Note XML]
```

### Engineering Safeguards Beyond APIs
- **Optimistic Concurrency (`draft_generation`):** Async Vision OCR results are bound to a draft revision token. If an operator cancels or scans a new bill while OCR is in flight, stale results are discarded instead of corrupting the active GRN.
- **Idempotency (`turn_id`):** Deduplicates retried requests during unstable mobile connectivity to prevent duplicate GRN writes.
- **Measured Performance:** Cloud end-to-end turn latency is ~1.8–2.25s (p50) with `<50ms` client-side barge-in.

---

## 5. Tech Stack

- **Backend:** Python 3.10+, FastAPI, Uvicorn, Pydantic v2, SQLAlchemy 2.x
- **Database:** Managed Neon PostgreSQL (production, `BYTEA` evidence persistence) with SQLite fallback for local runs
- **Frontend:** Vanilla HTML5, CSS3, JavaScript (Web Audio API, MediaRecorder, Web Share API)
- **Voice & Vision Services:** WisprFlow, Sarvam AI, Groq (1.5s-bounded Tier-2 NLU fallback and Vision OCR), Edge TTS, browser Web Speech fallback
- **Testing:** `pytest` (118 passed, 0 failed)

---

## 6. Local Setup & Verification

```bash
git clone https://github.com/ibrahim01-ibu/supplier-delivery-truth-checker.git
cd supplier-delivery-truth-checker

python -m venv venv
# Windows:
.\venv\Scripts\activate
# Linux / macOS:
source venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

Run the full automated test suite:

```bash
python -m pytest tests/ -q --tb=short
```

---

## 7. Milestones & Roadmap

### Completed (Live on `main`)
- **M1 — Core Voice Receiving (Hero 1):** Bilingual English/Tamil/Tanglish voice receiving, Indian phonetic supplier matching, mid-turn edits, anomaly gates, and SHA-256 photo proof.
- **M2 — Credit Note Guard (Hero 2):** Return logging, Camera Batch Label OCR, `supplier_id`-scoped Voice Net Payable Guard, TallyPrime Debit Note XML export, and HTTP `409` contested-claim protection.
- **M3 — Production Hardening:** Neon Postgres `BYTEA` persistence, 3-tier ASR failover, `draft_generation` concurrency, `turn_id` idempotency, Noisy-Hall Push-to-Talk guard, live Telemetry Drawer, and 118 automated tests.

### Next (Phase 2)
- **Low-Latency Streaming:** Move from sequential HTTP cloud ASR/TTS to WebSocket streaming ASR + pre-cached prompt audio (targeting `<900ms` p50).
- **Offline Godown Resilience:** IndexedDB store-and-forward queue for zero-signal basements.
- **Multi-Tenant Security:** Tenant-scoped Postgres RLS and clerk-vs-owner RBAC (clerks log receipts; only owners approve payouts).
- **Field Pilot:** 30-day pilot with regional electrical and hardware distributors (Coimbatore, Salem, Madurai) using a "free until first ₹10k recovered, then ₹999/mo" GTM model.
