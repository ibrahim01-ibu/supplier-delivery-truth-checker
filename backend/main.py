"""Main FastAPI Application for Supplier Delivery Truth Checker.
- Starts completely empty (no seeded data).
- Voice receiving session management and state machine API.
- Purchase orders and supplier record management.
- Deterministic 3-way reconciliation and GRN/Debit Note generation.
"""
import uuid
import os
import json
import struct
import time
from typing import List, Optional, Dict, Any
from datetime import datetime
from fastapi import FastAPI, Depends, HTTPException, Request, Form, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.database import (
    init_db, Supplier, PurchaseOrder, POItem, SupplierInvoice, InvoiceItem,
    GoodsReceivedNote, GRNItem, VoiceAuditLog
)
from backend.receiving_state_machine import ReceivingSession, SessionState
from backend.reconciliation import reconcile_delivery, round_currency
from backend.grn_report import generate_grn_html
from backend.voice_parser import extract_spoken_quantities
from backend.global_voice_commands import parse_global_voice_command
from backend.semantic_intent_engine import get_semantic_classifier
get_semantic_classifier()  # Pre-warm cached semantic prototype vectors at startup
from backend.voice_form_workflows import (
    ACTIVE_FORM_WORKFLOWS,
    SupplierCreationWorkflow,
    PurchaseOrderWorkflow,
    InvoiceCreationWorkflow,
)
from backend.asr_service import (
    is_sarvam_configured, transcribe_audio_sarvam, build_dynamic_keyterms,
    get_sarvam_language_code, DEFAULT_MODEL, DEFAULT_MODE, MAX_AUDIO_BYTES
)

# Initialize Database (supports isolated DATABASE_URL for tests while preserving production DB)
engine, SessionLocal = init_db(os.getenv("DATABASE_URL", "sqlite:///truth_checker.db"))

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

MAX_MULTIPART_OVERHEAD = 64 * 1024  # 64 KB multipart headers/form fields
MAX_REQUEST_BODY_BYTES = MAX_AUDIO_BYTES + MAX_MULTIPART_OVERHEAD


class _BodyTooLargeError(Exception):
    pass


class RequestBodyLimitMiddleware:
    """Outermost ASGI middleware enforcing total HTTP request body size before multipart parsing/spooling."""

    def __init__(self, app, max_body_bytes: int = MAX_REQUEST_BODY_BYTES):
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        raw_cl = headers.get(b"content-length")
        if raw_cl is not None:
            try:
                if int(raw_cl.decode("latin1")) > self.max_body_bytes:
                    await self._send_413(send)
                    return
            except ValueError:
                pass

        bytes_received = 0
        response_started = False

        async def limited_receive():
            nonlocal bytes_received
            message = await receive()
            if message.get("type") == "http.request":
                bytes_received += len(message.get("body") or b"")
                if bytes_received > self.max_body_bytes:
                    raise _BodyTooLargeError()
            return message

        async def tracked_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLargeError:
            if not response_started:
                await self._send_413(send)

    async def _send_413(self, send):
        body = json.dumps({
            "detail": f"Request body exceeds maximum allowed size of {MAX_AUDIO_BYTES // (1024 * 1024)} MB"
        }).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("latin1")),
            ],
        })
        await send({"type": "http.response.body", "body": body})


app = FastAPI(title="Supplier Delivery Truth Checker", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Register outermost so oversized/chunked bodies are rejected before CORS or multipart parsing
app.add_middleware(RequestBodyLimitMiddleware, max_body_bytes=MAX_REQUEST_BODY_BYTES)

# In-memory active voice receiving sessions: session_id -> ReceivingSession
ACTIVE_SESSIONS: Dict[str, ReceivingSession] = {}
# Deduplication cache for sequenced audio/utterance retries: (session_id, sequence_id) -> cached response
PROCESSED_SEQUENCES: Dict[str, Dict[str, Any]] = {}
# Cached final response for COMPLETED sessions so late/empty audio never overwrites completion
COMPLETED_SESSION_RESPONSES: Dict[str, Dict[str, Any]] = {}

# ----------------- Pydantic Schemas -----------------
class SupplierCreate(BaseModel):
    name: str
    contact_phone: Optional[str] = None
    gstin: Optional[str] = None

class POItemCreate(BaseModel):
    item_name: str
    expected_qty: float
    unit: str
    unit_price: float

class PurchaseOrderCreate(BaseModel):
    po_number: str
    supplier_name: str
    items: List[POItemCreate]

class InvoiceItemCreate(BaseModel):
    item_name: str
    invoiced_qty: float
    unit: str
    unit_price: float

class SupplierInvoiceCreate(BaseModel):
    invoice_number: str
    po_number: str
    supplier_name: str
    items: List[InvoiceItemCreate]

class UtteranceRequest(BaseModel):
    session_id: str
    transcript: str
    language: Optional[str] = "en-IN"  # en-IN, ta-IN
    asr_engine: Optional[str] = "web_speech"
    sequence_id: Optional[str] = None

class StartSessionRequest(BaseModel):
    language: Optional[str] = "en-IN"

# ----------------- Core Routes -----------------

@app.get("/api/health")
def health_check():
    return {
        "status": "healthy",
        "service": "Supplier Delivery Truth Checker",
        "timestamp": datetime.utcnow().isoformat(),
        "database_empty_by_default": True
    }

@app.get("/api/suppliers")
def list_suppliers(db: Session = Depends(get_db)):
    suppliers = db.query(Supplier).all()
    return [{"id": s.id, "name": s.name, "contact_phone": s.contact_phone, "gstin": s.gstin} for s in suppliers]

@app.post("/api/suppliers")
def create_supplier(data: SupplierCreate, db: Session = Depends(get_db)):
    clean_name = data.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Supplier name is required")
    existing = db.query(Supplier).filter(Supplier.name == clean_name).first()
    if existing:
        return {"id": existing.id, "name": existing.name, "message": "Supplier already exists"}
    
    supp = Supplier(id=str(uuid.uuid4()), name=clean_name, contact_phone=data.contact_phone, gstin=data.gstin)
    db.add(supp)
    db.commit()
    db.refresh(supp)
    return {"id": supp.id, "name": supp.name, "message": "Supplier created successfully"}

@app.get("/api/purchase-orders")
def list_purchase_orders(db: Session = Depends(get_db)):
    pos = db.query(PurchaseOrder).all()
    results = []
    for p in pos:
        results.append({
            "id": p.id,
            "po_number": p.po_number,
            "supplier_id": p.supplier_id,
            "supplier_name": p.supplier.name if p.supplier else "Unknown",
            "total_expected_amount": p.total_expected_amount,
            "status": p.status,
            "items": [
                {
                    "id": item.id,
                    "item_name": item.item_name,
                    "expected_qty": item.expected_qty,
                    "unit": item.unit,
                    "unit_price": item.unit_price,
                    "total_price": item.total_price
                } for item in p.items
            ]
        })
    return results

@app.post("/api/purchase-orders")
def create_purchase_order(data: PurchaseOrderCreate, db: Session = Depends(get_db)):
    clean_po = data.po_number.strip().upper()
    existing = db.query(PurchaseOrder).filter(PurchaseOrder.po_number == clean_po).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Purchase Order {clean_po} already exists")

    # Resolve or create supplier
    clean_supp_name = data.supplier_name.strip()
    supp = db.query(Supplier).filter(Supplier.name == clean_supp_name).first()
    if not supp:
        supp = Supplier(id=str(uuid.uuid4()), name=clean_supp_name)
        db.add(supp)
        db.commit()
        db.refresh(supp)

    total_amt = 0.0
    po_id = str(uuid.uuid4())
    po_items_objs = []
    for item in data.items:
        line_total = round_currency(item.expected_qty * item.unit_price)
        total_amt += line_total
        po_items_objs.append(POItem(
            id=str(uuid.uuid4()),
            po_id=po_id,
            item_name=item.item_name.strip(),
            expected_qty=float(item.expected_qty),
            unit=item.unit.strip(),
            unit_price=float(item.unit_price),
            total_price=line_total
        ))

    po = PurchaseOrder(
        id=po_id,
        po_number=clean_po,
        supplier_id=supp.id,
        total_expected_amount=round_currency(total_amt),
        status="PENDING",
        items=po_items_objs
    )
    db.add(po)
    db.commit()
    db.refresh(po)
    return {"id": po.id, "po_number": po.po_number, "total_expected_amount": po.total_expected_amount}

@app.get("/api/invoices")
def list_invoices(db: Session = Depends(get_db)):
    invs = db.query(SupplierInvoice).all()
    results = []
    for inv in invs:
        results.append({
            "id": inv.id,
            "invoice_number": inv.invoice_number,
            "po_number": inv.purchase_order.po_number if inv.purchase_order else "N/A",
            "supplier_name": inv.supplier.name if inv.supplier else "N/A",
            "billed_amount": inv.billed_amount,
            "items": [
                {
                    "item_name": it.item_name,
                    "invoiced_qty": it.invoiced_qty,
                    "unit": it.unit,
                    "unit_price": it.unit_price,
                    "total_price": it.total_price
                } for it in inv.items
            ]
        })
    return results

@app.post("/api/invoices")
def create_supplier_invoice(data: SupplierInvoiceCreate, db: Session = Depends(get_db)):
    clean_inv = data.invoice_number.strip().upper()
    existing = db.query(SupplierInvoice).filter(SupplierInvoice.invoice_number == clean_inv).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Invoice {clean_inv} already exists")

    po = db.query(PurchaseOrder).filter(PurchaseOrder.po_number == data.po_number.strip().upper()).first()
    if not po:
        raise HTTPException(status_code=400, detail=f"Purchase Order {data.po_number} not found")

    supp = db.query(Supplier).filter(Supplier.name == data.supplier_name.strip()).first()
    if not supp:
        supp = po.supplier

    total_billed = 0.0
    inv_id = str(uuid.uuid4())
    items_objs = []
    for it in data.items:
        line_total = round_currency(it.invoiced_qty * it.unit_price)
        total_billed += line_total
        items_objs.append(InvoiceItem(
            id=str(uuid.uuid4()),
            invoice_id=inv_id,
            item_name=it.item_name.strip(),
            invoiced_qty=float(it.invoiced_qty),
            unit=it.unit.strip(),
            unit_price=float(it.unit_price),
            total_price=line_total
        ))

    inv = SupplierInvoice(
        id=inv_id,
        invoice_number=clean_inv,
        po_id=po.id,
        supplier_id=supp.id,
        billed_amount=round_currency(total_billed),
        items=items_objs
    )
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return {"id": inv.id, "invoice_number": inv.invoice_number, "billed_amount": inv.billed_amount}

# ----------------- Conversational Receiving API -----------------

@app.get("/api/asr/status")
def get_asr_status():
    configured = is_sarvam_configured()
    return {
        "primary_engine": "sarvam" if configured else "web_speech",
        "sarvam_configured": configured,
        "model": DEFAULT_MODEL,
        "mode": DEFAULT_MODE,
        "language_code": get_sarvam_language_code(),
        "fallback_engine": "web_speech",
    }

def _get_or_create_session(session_id: str, language: Optional[str]) -> ReceivingSession:
    session = ACTIVE_SESSIONS.get(session_id)
    if not session:
        session = ReceivingSession(session_id=session_id, language=language or "en-IN")
        ACTIVE_SESSIONS[session_id] = session
        session.start_receiving()
    if language and language != "unknown":
        session.language = language
    return session

def _load_receiving_context(db: Session):
    suppliers = db.query(Supplier).all()
    known_suppliers = [{"id": s.id, "name": s.name} for s in suppliers]

    pos = db.query(PurchaseOrder).filter(PurchaseOrder.status.in_(["PENDING", "PARTIALLY_RECEIVED"])).all()
    active_pos = []
    for p in pos:
        inv = db.query(SupplierInvoice).filter(SupplierInvoice.po_id == p.id).first()
        inv_map = {}
        if inv:
            for it in inv.items:
                inv_map[it.item_name.lower().strip()] = (it.invoiced_qty, it.unit_price)

        items_list = []
        for item in p.items:
            norm_name = item.item_name.lower().strip()
            inv_qty, inv_price = inv_map.get(norm_name, (item.expected_qty, item.unit_price))
            items_list.append({
                "item_name": item.item_name,
                "expected_qty": item.expected_qty,
                "unit": item.unit,
                "unit_price": item.unit_price,
                "invoiced_qty": inv_qty,
                "invoiced_unit_price": inv_price
            })

        active_pos.append({
            "id": p.id,
            "po_number": p.po_number,
            "supplier_id": p.supplier_id,
            "supplier_name": p.supplier.name,
            "invoice_number": inv.invoice_number if inv else None,
            "invoice_id": inv.id if inv else None,
            "items": items_list
        })
    return known_suppliers, active_pos

def _execute_receiving_turn(
    db: Session,
    session: ReceivingSession,
    transcript: str,
    language: Optional[str],
    asr_engine: str,
    asr_model: Optional[str],
    asr_confidence: Optional[float],
    latency_ms: float,
    known_suppliers: List[Dict[str, str]],
    active_pos: List[Dict[str, Any]],
) -> Dict[str, Any]:
    if session.state == SessionState.COMPLETED:
        return COMPLETED_SESSION_RESPONSES.get(session.session_id, {
            "state": SessionState.COMPLETED.value,
            "prompt": "GRN confirmed and saved. Supplier Discrepancy Debit Note generated.",
            "session": session.to_dict(),
            "action": "COMPLETED",
        })

    t_parse0 = time.perf_counter()
    parsed = extract_spoken_quantities(transcript)
    outer_parse_ms = round((time.perf_counter() - t_parse0) * 1000.0, 3)

    t_resp0 = time.perf_counter()
    audit_log = VoiceAuditLog(
        id=str(uuid.uuid4()),
        session_id=session.session_id,
        speaker="USER",
        transcript=transcript,
        normalized_transcript=parsed.get("normalized_text"),
        language=language,
        asr_engine=asr_engine,
        asr_model=asr_model,
        asr_confidence=asr_confidence,
        intent=parsed.get("intent"),
        raw_entities=json.dumps({
            "received_qty": parsed.get("received_qty"),
            "damaged_qty": parsed.get("damaged_qty"),
            "missing_qty": parsed.get("missing_qty"),
            "po_qty": parsed.get("po_qty"),
            "invoiced_qty": parsed.get("invoiced_qty"),
            "invoice_overbilled_qty": parsed.get("invoice_overbilled_qty"),
            "unit": parsed.get("unit"),
            "is_affirmative": parsed.get("is_affirmative"),
            "is_negative": parsed.get("is_negative"),
            "is_correction": parsed.get("is_correction"),
        }, ensure_ascii=False),
        clarification_reason=parsed.get("clarification_reason"),
        latency_ms=latency_ms,
    )
    db.add(audit_log)

    response = session.process_utterance(transcript, known_suppliers, active_pos, parsed_analysis=parsed)
    response["transcript"] = transcript
    response["normalized_text"] = parsed.get("normalized_text")
    response["asr_engine"] = asr_engine
    response["asr_model"] = asr_model
    response["detected_language"] = language
    response["latency_ms"] = latency_ms

    sys_log = VoiceAuditLog(
        id=str(uuid.uuid4()),
        session_id=session.session_id,
        speaker="SYSTEM",
        transcript=response["prompt"],
        language=session.language,
        intent=response.get("state"),
    )
    db.add(sys_log)

    if response["state"] == SessionState.COMPLETED.value:
        summary = session.reconciliation_summary
        if summary and session.po_id:
            grn_num = f"GRN-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"
            grn_items = []
            for item in summary.items:
                grn_items.append(GRNItem(
                    id=str(uuid.uuid4()),
                    item_name=item.item_name,
                    po_qty=item.po_qty,
                    invoiced_qty=item.invoiced_qty,
                    received_qty=item.received_qty,
                    damaged_qty=item.damaged_qty,
                    missing_qty=item.missing_qty,
                    accepted_qty=item.accepted_qty,
                    unit=item.unit,
                    unit_price=item.invoiced_unit_price,
                    discrepancy_type=item.discrepancy_type.value,
                    discrepancy_cost=item.total_discrepancy_cost,
                    remarks=item.remarks
                ))

            grn = GoodsReceivedNote(
                id=str(uuid.uuid4()),
                grn_number=grn_num,
                po_id=session.po_id,
                supplier_id=session.supplier_id,
                status=summary.status,
                total_accepted_value=summary.total_accepted_value,
                total_discrepancy_value=summary.total_discrepancy_value,
                receiver_name="Voice Receiving Operator",
                items=grn_items
            )
            db.add(grn)

            po_record = db.query(PurchaseOrder).filter(PurchaseOrder.id == session.po_id).first()
            if po_record:
                po_record.status = "COMPLETED" if summary.is_clean_delivery else "DISCREPANCY"

            response["grn_number"] = grn_num
            response["grn_id"] = grn.id
        COMPLETED_SESSION_RESPONSES[session.session_id] = response

    db.commit()

    response_generation_ms = round((time.perf_counter() - t_resp0) * 1000.0, 3)
    sm_timings = getattr(session, "last_turn_timings", {}) or {}
    response["timings"] = {
        "transcript_parsing_ms": round(outer_parse_ms + sm_timings.get("transcript_parsing_ms", 0.0), 3),
        "supplier_po_matching_ms": sm_timings.get("supplier_po_matching_ms", 0.0),
        "reconciliation_ms": sm_timings.get("reconciliation_ms", 0.0),
        "response_generation_ms": response_generation_ms,
        "tts_generation_ms": 0.0,
        "tts_mode": "client_web_speech",
    }

    return response

@app.post("/api/receiving/start")
def start_receiving_session(data: StartSessionRequest):
    session_id = f"sess_{uuid.uuid4().hex[:8]}"
    session = ReceivingSession(session_id=session_id, language=data.language or "en-IN")
    ACTIVE_SESSIONS[session_id] = session
    resp = session.start_receiving()
    return resp

async def _read_audio_with_limit(request: Request, audio: UploadFile, max_bytes: int = MAX_AUDIO_BYTES) -> bytes:
    """Enforces max audio upload size via Content-Length pre-check and chunked reading."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            # Allow up to 64 KB for multipart headers/form fields alongside audio
            if int(content_length) > max_bytes + 65536:
                raise HTTPException(
                    status_code=413,
                    detail=f"Audio upload exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB",
                )
        except ValueError:
            pass

    chunk_size = 256 * 1024
    chunks: List[bytes] = []
    total_read = 0
    while True:
        chunk = await audio.read(chunk_size)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Audio upload exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB",
            )
        chunks.append(chunk)
    return b"".join(chunks)

def _validate_wav_metadata(audio_bytes: bytes) -> Dict[str, Any]:
    """Read-only inspection of WAV RIFF/WAVE header metadata without modifying audio."""
    byte_len = len(audio_bytes)
    if byte_len < 44:
        return {"valid_wav": False, "bytes": byte_len, "reason": "header_too_short"}
    riff = audio_bytes[:4]
    wave = audio_bytes[8:12]
    if riff != b"RIFF" or wave != b"WAVE":
        return {"valid_wav": False, "bytes": byte_len, "reason": "missing_riff_wave"}
    try:
        audio_fmt, channels, sample_rate, _, _, bits_per_sample = struct.unpack("<HHIIHH", audio_bytes[20:36])
        return {
            "valid_wav": audio_fmt == 1 and channels == 1 and sample_rate == 16000 and bits_per_sample == 16,
            "bytes": byte_len,
            "audio_format": audio_fmt,
            "channels": channels,
            "sample_rate": sample_rate,
            "bits_per_sample": bits_per_sample,
        }
    except struct.error:
        return {"valid_wav": False, "bytes": byte_len, "reason": "malformed_fmt_chunk"}


@app.post("/api/receiving/audio")
async def process_audio_utterance(
    request: Request,
    db: Session = Depends(get_db),
):
    t_req_start = time.perf_counter()
    async with request.form(max_files=1, max_fields=4, max_part_size=MAX_AUDIO_BYTES) as form:
        audio = form.get("audio")
        session_id = form.get("session_id")
        sequence_id = form.get("sequence_id")
        language = form.get("language") or "unknown"

        if not audio or not hasattr(audio, "read"):
            raise HTTPException(status_code=422, detail="Missing audio file")
        if not isinstance(session_id, str) or not session_id.strip():
            raise HTTPException(status_code=422, detail="Missing session_id")
        if not isinstance(sequence_id, str) or not sequence_id.strip():
            raise HTTPException(status_code=422, detail="Missing sequence_id")
        if not isinstance(language, str):
            language = "unknown"

        dedup_key = f"{session_id}:{sequence_id}"
        if dedup_key in PROCESSED_SEQUENCES:
            return PROCESSED_SEQUENCES[dedup_key]

        audio_bytes = await _read_audio_with_limit(request, audio, MAX_AUDIO_BYTES)
        audio_filename = audio.filename or "utterance.webm"
        audio_content_type = audio.content_type or "audio/webm"
    audio_received_ms = round((time.perf_counter() - t_req_start) * 1000.0, 3)

    t_wav0 = time.perf_counter()
    wav_meta = _validate_wav_metadata(audio_bytes)
    wav_validation_ms = round((time.perf_counter() - t_wav0) * 1000.0, 3)

    session = _get_or_create_session(session_id, language)
    if session.state == SessionState.COMPLETED:
        cached_done = COMPLETED_SESSION_RESPONSES.get(session_id, {
            "state": SessionState.COMPLETED.value,
            "prompt": "GRN confirmed and saved. Supplier Discrepancy Debit Note generated.",
            "session": session.to_dict(),
            "action": "COMPLETED",
        })
        PROCESSED_SEQUENCES[dedup_key] = cached_done
        return cached_done

    t_ctx0 = time.perf_counter()
    known_suppliers, active_pos = _load_receiving_context(db)
    context_load_ms = round((time.perf_counter() - t_ctx0) * 1000.0, 3)

    current_item = None
    if session.order_items and 0 <= session.current_item_index < len(session.order_items):
        current_item = session.order_items[session.current_item_index]

    keyterms = build_dynamic_keyterms(known_suppliers, active_pos, current_item=current_item)

    lang_hint = None if (not language or language == "unknown") else language
    sarvam_start_offset_ms = round((time.perf_counter() - t_req_start) * 1000.0, 3)
    t_sarvam0 = time.perf_counter()
    asr_res = transcribe_audio_sarvam(
        audio_bytes=audio_bytes,
        filename=audio_filename,
        content_type=audio_content_type,
        keyterms=keyterms,
        language_code=lang_hint,
    )
    sarvam_wall_ms = round((time.perf_counter() - t_sarvam0) * 1000.0, 3)
    sarvam_end_offset_ms = round((time.perf_counter() - t_req_start) * 1000.0, 3)
    sarvam_api_ms = asr_res.latency_ms if asr_res.latency_ms > 0 else sarvam_wall_ms

    if asr_res.error:
        err_log = VoiceAuditLog(
            id=str(uuid.uuid4()),
            session_id=session_id,
            speaker="USER",
            transcript="",
            language=language,
            asr_engine=asr_res.engine,
            asr_model=asr_res.model,
            latency_ms=asr_res.latency_ms,
            error_message=asr_res.error,
        )
        db.add(err_log)
        db.commit()
        raise HTTPException(
            status_code=503,
            detail={"message": asr_res.error, "fallback": "web_speech"},
        )

    if not asr_res.transcript:
        if session.state == SessionState.COMPLETED:
            return COMPLETED_SESSION_RESPONSES.get(session_id, {
                "state": SessionState.COMPLETED.value,
                "prompt": "GRN confirmed and saved. Supplier Discrepancy Debit Note generated.",
                "session": session.to_dict(),
                "action": "COMPLETED",
            })
        total_backend_ms = round((time.perf_counter() - t_req_start) * 1000.0, 3)
        return {
            "state": session.state.value,
            "prompt": "தயவுசெய்து மீண்டும் கூறவும்." if session.language.startswith("ta") else "No speech detected. Please speak again.",
            "session": session.to_dict(),
            "action": "LISTEN",
            "transcript": "",
            "empty_asr": True,
            "asr_engine": asr_res.engine,
            "asr_model": asr_res.model,
            "latency_ms": asr_res.latency_ms,
            "needs_clarification": True,
            "timings": {
                "audio_received_ms": audio_received_ms,
                "wav_validation_ms": wav_validation_ms,
                "context_load_ms": context_load_ms,
                "sarvam_api_ms": sarvam_api_ms,
                "sarvam_start_offset_ms": sarvam_start_offset_ms,
                "sarvam_end_offset_ms": sarvam_end_offset_ms,
                "transcript_parsing_ms": 0.0,
                "supplier_po_matching_ms": 0.0,
                "reconciliation_ms": 0.0,
                "response_generation_ms": 0.0,
                "tts_generation_ms": 0.0,
                "tts_mode": "client_web_speech",
                "total_backend_ms": total_backend_ms,
                "wav_meta": wav_meta,
            },
        }

    response = _execute_receiving_turn(
        db=db,
        session=session,
        transcript=asr_res.transcript,
        language=asr_res.detected_language or language,
        asr_engine=asr_res.engine,
        asr_model=asr_res.model,
        asr_confidence=asr_res.confidence,
        latency_ms=asr_res.latency_ms,
        known_suppliers=known_suppliers,
        active_pos=active_pos,
    )
    total_backend_ms = round((time.perf_counter() - t_req_start) * 1000.0, 3)
    turn_timings = response.get("timings", {})
    response["timings"] = {
        "audio_received_ms": audio_received_ms,
        "wav_validation_ms": wav_validation_ms,
        "context_load_ms": context_load_ms,
        "sarvam_api_ms": sarvam_api_ms,
        "sarvam_start_offset_ms": sarvam_start_offset_ms,
        "sarvam_end_offset_ms": sarvam_end_offset_ms,
        "transcript_parsing_ms": turn_timings.get("transcript_parsing_ms", 0.0),
        "supplier_po_matching_ms": round(context_load_ms + turn_timings.get("supplier_po_matching_ms", 0.0), 3),
        "reconciliation_ms": turn_timings.get("reconciliation_ms", 0.0),
        "response_generation_ms": turn_timings.get("response_generation_ms", 0.0),
        "tts_generation_ms": 0.0,
        "tts_mode": "client_web_speech",
        "total_backend_ms": total_backend_ms,
        "wav_meta": wav_meta,
    }
    PROCESSED_SEQUENCES[dedup_key] = response
    return response

@app.post("/api/receiving/utterance")
def process_utterance(data: UtteranceRequest, db: Session = Depends(get_db)):
    if data.sequence_id:
        dedup_key = f"{data.session_id}:{data.sequence_id}"
        if dedup_key in PROCESSED_SEQUENCES:
            return PROCESSED_SEQUENCES[dedup_key]

    t0 = time.perf_counter()
    session = _get_or_create_session(data.session_id, data.language)
    known_suppliers, active_pos = _load_receiving_context(db)
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    response = _execute_receiving_turn(
        db=db,
        session=session,
        transcript=data.transcript,
        language=data.language,
        asr_engine=data.asr_engine or "web_speech",
        asr_model="browser" if (data.asr_engine or "web_speech") == "web_speech" else "manual",
        asr_confidence=None,
        latency_ms=latency_ms,
        known_suppliers=known_suppliers,
        active_pos=active_pos,
    )
    if data.sequence_id:
        PROCESSED_SEQUENCES[f"{data.session_id}:{data.sequence_id}"] = response
    return response

# ----------------- GRN & Reports API -----------------

@app.get("/api/grns")
def list_grns(db: Session = Depends(get_db)):
    grns = db.query(GoodsReceivedNote).order_by(GoodsReceivedNote.received_date.desc()).all()
    results = []
    for g in grns:
        results.append({
            "id": g.id,
            "grn_number": g.grn_number,
            "po_number": g.purchase_order.po_number if g.purchase_order else "N/A",
            "supplier_name": g.supplier.name if g.supplier else "N/A",
            "status": g.status,
            "total_accepted_value": g.total_accepted_value,
            "total_discrepancy_value": g.total_discrepancy_value,
            "received_date": g.received_date.strftime("%d-%b-%Y %I:%M %p") if g.received_date else ""
        })
    return results

@app.get("/api/grns/{grn_id}/html", response_class=HTMLResponse)
def get_grn_report_html(grn_id: str, download: bool = False, db: Session = Depends(get_db)):
    grn = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_id).first()
    if not grn:
        raise HTTPException(status_code=404, detail="GRN not found")

    line_items_data = []
    for it in grn.items:
        line_items_data.append({
            "item_name": it.item_name,
            "unit": it.unit,
            "po_qty": it.po_qty,
            "invoiced_qty": it.invoiced_qty,
            "received_qty": it.received_qty,
            "damaged_qty": it.damaged_qty,
            "unit_price": it.unit_price,
            "invoiced_unit_price": it.unit_price
        })

    summary = reconcile_delivery(
        po_number=grn.purchase_order.po_number if grn.purchase_order else "PO-N/A",
        supplier_name=grn.supplier.name if grn.supplier else "Unknown Supplier",
        line_items=line_items_data,
        invoice_number=None
    )

    html_content = generate_grn_html(
        grn_number=grn.grn_number,
        summary=summary,
        receiver_name=grn.receiver_name or "Voice Operator",
        received_date=grn.received_date.strftime("%d-%b-%Y %I:%M %p") if grn.received_date else None
    )
    if download:
        return HTMLResponse(
            content=html_content,
            headers={"Content-Disposition": f'attachment; filename="{grn.grn_number}.html"'},
        )
    return html_content


# ----------------- Global Voice Command API -----------------

class GlobalVoiceCommandRequest(BaseModel):
    transcript: str
    current_page: str = "home"
    selected_grn_id: Optional[str] = None
    language: str = "en-IN"
    context_id: str = "global"


class VoiceFeedbackRequest(BaseModel):
    original_transcript: str
    corrected_intent: str
    confirmed: bool = False


def _grn_summaries_for_voice(db: Session) -> List[Dict[str, Any]]:
    grns = db.query(GoodsReceivedNote).order_by(GoodsReceivedNote.received_date.desc()).all()
    return [
        {
            "id": g.id,
            "grn_number": g.grn_number,
            "po_number": g.purchase_order.po_number if g.purchase_order else "N/A",
            "supplier_name": g.supplier.name if g.supplier else "N/A",
            "status": g.status,
            "received_date": g.received_date.strftime("%d-%b-%Y %I:%M %p") if g.received_date else "",
        }
        for g in grns
    ]


@app.post("/api/voice/command")
def handle_global_voice_command(data: GlobalVoiceCommandRequest, db: Session = Depends(get_db)):
    t0 = time.perf_counter()
    grns = _grn_summaries_for_voice(db)
    cmd = parse_global_voice_command(
        transcript=data.transcript,
        current_page=data.current_page,
        grns=grns,
        selected_grn_id=data.selected_grn_id,
        language=data.language,
        context_key=data.context_id or "global",
    )
    it = cmd.get("intent_timings", {})
    return {
        "transcript": data.transcript,
        "command": cmd,
        "timings": {
            "normalization_ms": it.get("normalization_ms", 0.0),
            "classification_ms": it.get("classification_ms", 0.0),
            "execution_ms": it.get("execution_ms", 0.0),
            "total_backend_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        },
    }


@app.post("/api/voice/feedback")
def record_voice_intent_feedback(data: VoiceFeedbackRequest):
    """Safely record a user-confirmed intent correction for adaptive learning."""
    return get_semantic_classifier().record_confirmed_correction(
        original_transcript=data.original_transcript,
        corrected_intent=data.corrected_intent,
        confirmed=data.confirmed,
    )


@app.post("/api/voice/command-audio")
async def handle_global_voice_command_audio(request: Request, db: Session = Depends(get_db)):
    t_req_start = time.perf_counter()
    async with request.form(max_files=1, max_fields=4, max_part_size=MAX_AUDIO_BYTES) as form:
        audio = form.get("audio")
        current_page = form.get("current_page") or "home"
        selected_grn_id = form.get("selected_grn_id") or None
        language = form.get("language") or "unknown"

        if not audio or not hasattr(audio, "read"):
            raise HTTPException(status_code=422, detail="Missing audio file")
        if not isinstance(current_page, str):
            current_page = "home"
        if not isinstance(selected_grn_id, str) or not selected_grn_id.strip():
            selected_grn_id = None
        if not isinstance(language, str):
            language = "unknown"

        audio_bytes = await _read_audio_with_limit(request, audio, MAX_AUDIO_BYTES)
        audio_filename = audio.filename or "utterance.wav"
        audio_content_type = audio.content_type or "audio/wav"

    wav_meta = _validate_wav_metadata(audio_bytes)
    lang_hint = None if (not language or language == "unknown") else language
    asr_res = transcribe_audio_sarvam(
        audio_bytes=audio_bytes,
        filename=audio_filename,
        content_type=audio_content_type,
        keyterms="home, receive, deliveries, impact, settings, download, GRN, report, dark mode, light mode, Tamil, English, help",
        language_code=lang_hint,
    )

    if asr_res.error:
        raise HTTPException(
            status_code=503,
            detail={"message": asr_res.error, "fallback": "web_speech"},
        )

    if not asr_res.transcript:
        return {
            "transcript": "",
            "empty_asr": True,
            "asr_engine": asr_res.engine,
            "asr_model": asr_res.model,
            "latency_ms": asr_res.latency_ms,
            "command": {"intent": "empty", "status": "clarify", "response_text": ""},
            "timings": {
                "sarvam_api_ms": asr_res.latency_ms,
                "total_backend_ms": round((time.perf_counter() - t_req_start) * 1000.0, 3),
                "wav_meta": wav_meta,
            },
        }

    grns = _grn_summaries_for_voice(db)
    cmd = parse_global_voice_command(
        transcript=asr_res.transcript,
        current_page=current_page,
        grns=grns,
        selected_grn_id=selected_grn_id,
        language=asr_res.detected_language or language,
    )
    it = cmd.get("intent_timings", {})
    return {
        "transcript": asr_res.transcript,
        "empty_asr": False,
        "asr_engine": asr_res.engine,
        "asr_model": asr_res.model,
        "detected_language": asr_res.detected_language or language,
        "latency_ms": asr_res.latency_ms,
        "command": cmd,
        "timings": {
            "sarvam_api_ms": asr_res.latency_ms,
            "normalization_ms": it.get("normalization_ms", 0.0),
            "classification_ms": it.get("classification_ms", 0.0),
            "execution_ms": it.get("execution_ms", 0.0),
            "total_backend_ms": round((time.perf_counter() - t_req_start) * 1000.0, 3),
            "wav_meta": wav_meta,
        },
    }


# ----------------- Voice-Controlled Form Workflows (Supplier, PO, Invoice) -----------------

class VoiceWorkflowStartRequest(BaseModel):
    workflow_type: str  # "supplier" | "po" | "invoice"
    language: str = "en-IN"


class VoiceWorkflowUtteranceRequest(BaseModel):
    workflow_session_id: str
    transcript: str
    language: str = "en-IN"
    sequence_id: Optional[str] = None


def _create_form_workflow(workflow_type: str, session_id: str, language: str):
    wt = (workflow_type or "").strip().lower()
    if wt == "supplier":
        return SupplierCreationWorkflow(session_id=session_id, language=language)
    if wt == "po":
        return PurchaseOrderWorkflow(session_id=session_id, language=language)
    if wt == "invoice":
        return InvoiceCreationWorkflow(session_id=session_id, language=language)
    raise HTTPException(status_code=400, detail=f"Unknown workflow_type: {workflow_type}")


@app.post("/api/voice/workflow/start")
def start_voice_form_workflow(data: VoiceWorkflowStartRequest):
    sess_id = f"wf_{uuid.uuid4().hex[:8]}"
    wf = _create_form_workflow(data.workflow_type, sess_id, data.language)
    ACTIVE_FORM_WORKFLOWS[sess_id] = wf
    return wf.start()


@app.post("/api/voice/workflow/utterance")
def process_voice_form_utterance(data: VoiceWorkflowUtteranceRequest, db: Session = Depends(get_db)):
    wf = ACTIVE_FORM_WORKFLOWS.get(data.workflow_session_id)
    if not wf:
        raise HTTPException(status_code=404, detail="Voice workflow session not found")
    if data.sequence_id:
        dedup_key = f"{data.workflow_session_id}:{data.sequence_id}"
        if dedup_key in PROCESSED_SEQUENCES:
            return PROCESSED_SEQUENCES[dedup_key]
        res = wf.process_utterance(data.transcript, db)
        res["transcript"] = data.transcript
        PROCESSED_SEQUENCES[dedup_key] = res
        return res
    res = wf.process_utterance(data.transcript, db)
    res["transcript"] = data.transcript
    return res


@app.post("/api/voice/workflow/audio")
async def process_voice_form_audio(request: Request, db: Session = Depends(get_db)):
    t_req_start = time.perf_counter()
    async with request.form(max_files=1, max_fields=4, max_part_size=MAX_AUDIO_BYTES) as form:
        audio = form.get("audio")
        wf_id = form.get("workflow_session_id")
        sequence_id = form.get("sequence_id") or ""
        language = form.get("language") or "unknown"

        if not audio or not hasattr(audio, "read"):
            raise HTTPException(status_code=422, detail="Missing audio file")
        if not isinstance(wf_id, str) or wf_id not in ACTIVE_FORM_WORKFLOWS:
            raise HTTPException(status_code=404, detail="Voice workflow session not found")
        if not isinstance(language, str):
            language = "unknown"

        dedup_key = f"{wf_id}:{sequence_id}" if sequence_id else None
        if dedup_key and dedup_key in PROCESSED_SEQUENCES:
            return PROCESSED_SEQUENCES[dedup_key]

        audio_bytes = await _read_audio_with_limit(request, audio, MAX_AUDIO_BYTES)
        audio_filename = audio.filename or "utterance.wav"
        audio_content_type = audio.content_type or "audio/wav"

    wav_meta = _validate_wav_metadata(audio_bytes)
    lang_hint = None if (not language or language == "unknown") else language
    wf = ACTIVE_FORM_WORKFLOWS[wf_id]
    known_suppliers, active_pos = _load_receiving_context(db)
    keyterms = build_dynamic_keyterms(known_suppliers, active_pos)

    asr_res = transcribe_audio_sarvam(
        audio_bytes=audio_bytes,
        filename=audio_filename,
        content_type=audio_content_type,
        keyterms=keyterms,
        language_code=lang_hint,
    )

    if asr_res.error:
        raise HTTPException(status_code=503, detail={"message": asr_res.error, "fallback": "web_speech"})

    if not asr_res.transcript:
        return {
            "workflow_session_id": wf_id,
            "workflow_type": wf.workflow_type,
            "state": wf.state,
            "prompt": "",
            "transcript": "",
            "empty_asr": True,
            "asr_engine": asr_res.engine,
            "asr_model": asr_res.model,
            "latency_ms": asr_res.latency_ms,
            "form_data": wf.to_form_data(),
            "timings": {
                "sarvam_api_ms": asr_res.latency_ms,
                "total_backend_ms": round((time.perf_counter() - t_req_start) * 1000.0, 3),
                "wav_meta": wav_meta,
            },
        }

    res = wf.process_utterance(asr_res.transcript, db)
    res["transcript"] = asr_res.transcript
    res["empty_asr"] = False
    res["asr_engine"] = asr_res.engine
    res["asr_model"] = asr_res.model
    res["detected_language"] = asr_res.detected_language or language
    res["latency_ms"] = asr_res.latency_ms
    res["timings"] = {
        "sarvam_api_ms": asr_res.latency_ms,
        "total_backend_ms": round((time.perf_counter() - t_req_start) * 1000.0, 3),
        "wav_meta": wav_meta,
    }
    if dedup_key:
        PROCESSED_SEQUENCES[dedup_key] = res
    return res

# ----------------- Static Frontend Mount -----------------
static_dir = os.path.join(os.path.dirname(__file__), "..", "frontend")
if os.path.exists(static_dir):
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")
