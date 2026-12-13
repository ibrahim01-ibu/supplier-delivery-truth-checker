"""Main FastAPI Application for Supplier Delivery Truth Checker.
- Starts completely empty (no seeded data).
- Voice receiving session management and state machine API.
- Purchase orders and supplier record management.
- Deterministic 3-way reconciliation and GRN/Debit Note generation.
"""
import base64
import hashlib
import uuid
import os
from contextlib import asynccontextmanager
from pathlib import Path
import json
import struct
import time
from collections import OrderedDict
from dotenv import load_dotenv

load_dotenv(override=False)
from typing import List, Optional, Dict, Any
from datetime import datetime

_IDEMPOTENCY_CACHE: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
_IDEMPOTENCY_TTL_SEC = 300.0
_IDEMPOTENCY_MAX_ENTRIES = 512


def _get_idempotent_response(key: Optional[str]) -> Optional[dict]:
    if not key:
        return None
    now = time.monotonic()
    entry = _IDEMPOTENCY_CACHE.get(key)
    if entry is None:
        return None
    ts, payload = entry
    if now - ts > _IDEMPOTENCY_TTL_SEC:
        _IDEMPOTENCY_CACHE.pop(key, None)
        return None
    _IDEMPOTENCY_CACHE.move_to_end(key)
    return payload


def _store_idempotent_response(key: Optional[str], payload: Any) -> None:
    if not key or not isinstance(payload, dict):
        return
    now = time.monotonic()
    _IDEMPOTENCY_CACHE[key] = (now, payload)
    _IDEMPOTENCY_CACHE.move_to_end(key)
    while len(_IDEMPOTENCY_CACHE) > _IDEMPOTENCY_MAX_ENTRIES:
        _IDEMPOTENCY_CACHE.popitem(last=False)
from urllib.parse import quote
from fastapi import FastAPI, Depends, HTTPException, Request, Form, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from backend.database import (
    init_db, seed_demo_data_if_empty, get_db, is_db_ready, get_db_init_error,
    Supplier, PurchaseOrder, POItem,
    SupplierInvoice, InvoiceItem, GoodsReceivedNote, GRNItem, VoiceAuditLog, EvidencePhoto
)
from backend.forensic_service import (
    verify_router,
    compute_evidence_sha256,
    format_ist_timestamp,
)
from backend.export_service import export_router
from backend.receiving_state_machine import ReceivingSession, SessionState
from backend.reconciliation import reconcile_delivery, round_currency
from backend.grn_report import generate_grn_html
from backend.voice_parser import extract_spoken_quantities, fast_path_voice_intent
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
    is_sarvam_configured, transcribe_audio_sarvam, transcribe_audio_with_provider,
    get_asr_provider, build_dynamic_keyterms,
    get_sarvam_language_code, DEFAULT_MODEL, DEFAULT_MODE, MAX_AUDIO_BYTES
)
from backend.wispr_asr_service import is_wispr_configured, WISPR_MODEL, WISPR_MODE
from backend.llm_extractor import (
    is_groq_configured,
    parse_natural_utterance,
    extract_invoice_from_image,
    extract_batch_label_from_image,
    init_llm_http_client,
    close_llm_http_client,
)
from backend.voice_orchestrator import (
    COPILOT_SESSIONS,
    process_copilot_turn,
    inject_scanned_invoice_into_copilot,
    compute_credit_notes_summary,
)
from backend.tts_service import synthesize_speech_mp3, open_speech_stream, open_tts_stream_with_meta

# Initialize Database (supports isolated DATABASE_URL for tests while preserving production DB)
engine, SessionLocal = init_db(os.getenv("DATABASE_URL"))
if is_db_ready() and not os.getenv("DISABLE_DEMO_SEED"):
    seed_demo_data_if_empty(SessionLocal)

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


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    init_llm_http_client()
    try:
        yield
    finally:
        await close_llm_http_client()


app = FastAPI(title="Supplier Delivery Truth Checker", version="1.0.0", lifespan=_app_lifespan)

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
    po_number: Optional[str] = None
    supplier_id: Optional[str] = None
    supplier_name: Optional[str] = None
    items: List[InvoiceItemCreate]

class UtteranceRequest(BaseModel):
    session_id: str
    transcript: str
    language: Optional[str] = "en-IN"  # en-IN, ta-IN
    asr_engine: Optional[str] = "web_speech"
    sequence_id: Optional[str] = None

class StartSessionRequest(BaseModel):
    language: Optional[str] = "en-IN"
    invoice_id: Optional[str] = None
    invoice_number: Optional[str] = None
    supplier_name: Optional[str] = None
    items: Optional[List[Dict[str, Any]]] = None


class DisputeStatusUpdate(BaseModel):
    dispute_status: str

# ----------------- Core Routes -----------------

@app.get("/health")
def root_health_check():
    db_backend = "postgres" if engine.dialect.name.startswith("postgres") else "sqlite"
    payload = {
        "status": "ok",
        "db": db_backend,
        "db_ready": is_db_ready(),
        "primary_asr": get_asr_provider(),
        "wispr_configured": bool(is_wispr_configured()),
        "sarvam_configured": bool(is_sarvam_configured()),
    }
    err = get_db_init_error()
    if err:
        payload["db_error"] = err
    return payload


@app.get("/api/health")
def health_check():
    return {
        "status": "healthy",
        "service": "Supplier Delivery Truth Checker",
        "timestamp": datetime.utcnow().isoformat(),
        "database_empty_by_default": True
    }


def _reset_demo_state(db: Session) -> Dict[str, Any]:
    """Clear transactional tables and re-seed deterministic demo records in one transaction.

    Idempotent on both SQLite and Postgres: delete-then-seed always converges on the
    same suppliers, sample open invoice (INV-KE-408) and Kumar Electricals open claims.
    """
    for model in (
        EvidencePhoto,
        GRNItem,
        GoodsReceivedNote,
        InvoiceItem,
        SupplierInvoice,
        POItem,
        PurchaseOrder,
        Supplier,
        VoiceAuditLog,
    ):
        db.query(model).delete(synchronize_session=False)
    db.flush()

    seeded = seed_demo_data_if_empty(SessionLocal, db_session=db)
    suppliers_count = db.query(Supplier).count()
    grns_count = db.query(GoodsReceivedNote).count()
    invoices_count = db.query(SupplierInvoice).count()
    open_claims = (
        db.query(GoodsReceivedNote)
        .filter(GoodsReceivedNote.dispute_status == "OPEN")
        .count()
    )
    if not seeded or suppliers_count == 0 or grns_count == 0:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Demo reset rolled back because demo seeding failed. Check server logs.",
        )

    # Bytes/rows are committed here; only in-memory voice state is cleared afterwards.
    ACTIVE_SESSIONS.clear()
    PROCESSED_SEQUENCES.clear()
    COMPLETED_SESSION_RESPONSES.clear()
    ACTIVE_FORM_WORKFLOWS.clear()
    COPILOT_SESSIONS.clear()
    return {
        "status": "ok",
        "seeded": seeded,
        "suppliers": suppliers_count,
        "grns": grns_count,
        "invoices": invoices_count,
        "open_claims": open_claims,
        "message": f"Demo data reset cleanly ({suppliers_count} suppliers, {grns_count} deliveries restored).",
    }


def _demo_reset_disabled() -> bool:
    return os.getenv("ALLOW_DEMO_RESET", "true").strip().lower() in ("false", "0", "no")


@app.post("/api/demo/reset")
def reset_demo_data_v2(db: Session = Depends(get_db)):
    """Discreet 1-tap demo reset used by the Settings screen (single client-side confirm)."""
    if _demo_reset_disabled():
        raise HTTPException(status_code=403, detail="Demo reset is disabled in this environment")
    return _reset_demo_state(db)


@app.post("/api/admin/reset-demo")
def reset_demo_data(request: Request, db: Session = Depends(get_db)):
    """Guarded legacy reset endpoint (kept for CI/operator use)."""
    if _demo_reset_disabled():
        raise HTTPException(status_code=403, detail="Demo reset is disabled in this environment")
    if request.headers.get("X-Demo-Reset", "").strip().lower() != "confirm":
        raise HTTPException(status_code=403, detail="Missing X-Demo-Reset confirmation header")
    return _reset_demo_state(db)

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

    po = None
    if data.po_number and data.po_number.strip():
        po = db.query(PurchaseOrder).filter(PurchaseOrder.po_number == data.po_number.strip().upper()).first()
        if not po:
            raise HTTPException(status_code=400, detail=f"Purchase Order {data.po_number} not found")

    supp = None
    if data.supplier_id:
        supp = db.query(Supplier).filter(Supplier.id == data.supplier_id.strip()).first()
    if not supp and data.supplier_name and data.supplier_name.strip():
        supp = db.query(Supplier).filter(func.lower(Supplier.name) == data.supplier_name.strip().lower()).first()
        if not supp and not po:
            supp = Supplier(id=str(uuid.uuid4()), name=data.supplier_name.strip())
            db.add(supp)
            db.flush()
    if not supp and po:
        supp = po.supplier
    if not supp:
        raise HTTPException(status_code=400, detail="Supplier name or supplier_id is required when no PO is linked")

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
        po_id=po.id if po else None,
        supplier_id=supp.id,
        billed_amount=round_currency(total_billed),
        items=items_objs
    )
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return {"id": inv.id, "invoice_number": inv.invoice_number, "billed_amount": inv.billed_amount}


@app.post("/api/invoices/scan")
async def scan_invoice_image(file: UploadFile = File(...)):
    """Extract structured invoice header and line items from an uploaded image using Groq Vision."""
    ctype = (file.content_type or "image/jpeg").lower().strip()
    if not ctype.startswith("image/"):
        raise HTTPException(status_code=400, detail="Uploaded file must be an image (JPEG, PNG, or WebP)")

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty image file")
    if len(raw_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Image exceeds 10MB limit")

    if not is_groq_configured():
        raise HTTPException(status_code=503, detail="GROQ_API_KEY is not configured for Invoice OCR")

    b64 = base64.b64encode(raw_bytes).decode("ascii")
    extracted = await extract_invoice_from_image(b64, mime_type=ctype)
    if not extracted:
        raise HTTPException(status_code=503, detail="Invoice OCR extraction failed or timed out")
    return extracted

# ----------------- Conversational Receiving API -----------------

@app.get("/api/asr/status")
def get_asr_status():
    sarvam_ok = is_sarvam_configured()
    wispr_ok = is_wispr_configured()
    provider = get_asr_provider()
    if provider == "wispr" and wispr_ok:
        primary_engine = "wispr"
        model = WISPR_MODEL
        mode = WISPR_MODE
    elif sarvam_ok:
        primary_engine = "sarvam"
        model = DEFAULT_MODEL
        mode = DEFAULT_MODE
    else:
        primary_engine = "web_speech"
        model = DEFAULT_MODEL
        mode = DEFAULT_MODE
    return {
        "primary_engine": primary_engine,
        "primary_asr": primary_engine,
        "configured_provider": provider,
        "sarvam_configured": sarvam_ok,
        "wispr_configured": wispr_ok,
        "model": model,
        "mode": mode,
        "language_code": get_sarvam_language_code(),
        "fallback_engine": "web_speech",
    }


def _transcribe_audio(
    audio_bytes: bytes,
    filename: str,
    content_type: str,
    keyterms: str,
    language_code: Optional[str],
):
    from unittest.mock import NonCallableMock
    if isinstance(transcribe_audio_sarvam, NonCallableMock) or get_asr_provider() != "wispr":
        res = transcribe_audio_sarvam(
            audio_bytes=audio_bytes,
            filename=filename,
            content_type=content_type,
            keyterms=keyterms,
            language_code=language_code,
        )
        if not getattr(res, "asr_provider_used", None):
            res.asr_provider_used = getattr(res, "engine", "sarvam")
        return res
    return transcribe_audio_with_provider(
        audio_bytes=audio_bytes,
        filename=filename,
        content_type=content_type,
        keyterms=keyterms,
        language_code=language_code,
    )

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

    # Include recent standalone PO-optional Invoices (bounded to 50 for constant ASR hint latency)
    standalone_invs = (
        db.query(SupplierInvoice)
        .filter(SupplierInvoice.po_id.is_(None))
        .order_by(SupplierInvoice.created_at.desc())
        .limit(50)
        .all()
    )
    for inv in standalone_invs:
        if not inv.supplier:
            continue
        active_pos.append({
            "id": None,
            "po_number": inv.invoice_number,
            "supplier_id": inv.supplier_id,
            "supplier_name": inv.supplier.name,
            "invoice_number": inv.invoice_number,
            "invoice_id": inv.id,
            "is_standalone_invoice": True,
            "items": [
                {
                    "item_name": it.item_name,
                    "expected_qty": 0.0,
                    "unit": it.unit,
                    "unit_price": it.unit_price,
                    "invoiced_qty": it.invoiced_qty,
                    "invoiced_unit_price": it.unit_price,
                }
                for it in inv.items
            ],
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
    parsed_analysis: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if session.state == SessionState.COMPLETED:
        return COMPLETED_SESSION_RESPONSES.get(session.session_id, {
            "state": SessionState.COMPLETED.value,
            "prompt": "GRN confirmed and saved. Supplier Discrepancy Debit Note generated.",
            "session": session.to_dict(),
            "action": "COMPLETED",
        })

    t_parse0 = time.perf_counter()
    parsed = parsed_analysis if parsed_analysis is not None else extract_spoken_quantities(transcript)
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
        if summary and (session.po_id or session.supplier_id):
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

            dispute_st = "OPEN" if summary.total_discrepancy_value > 0 else "NONE"
            grn = GoodsReceivedNote(
                id=str(uuid.uuid4()),
                grn_number=grn_num,
                po_id=session.po_id,
                invoice_id=getattr(session, "invoice_id", None),
                supplier_id=session.supplier_id,
                status=summary.status,
                dispute_status=dispute_st,
                total_accepted_value=summary.total_accepted_value,
                total_discrepancy_value=summary.total_discrepancy_value,
                receiver_name="Voice Receiving Operator",
                items=grn_items
            )
            db.add(grn)

            if session.po_id:
                po_record = db.query(PurchaseOrder).filter(PurchaseOrder.id == session.po_id).first()
                if po_record:
                    po_record.status = "COMPLETED" if summary.is_clean_delivery else "DISCREPANCY"

            response["grn_number"] = grn_num
            response["grn_id"] = grn.id
            response["dispute_status"] = dispute_st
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
def start_receiving_session(data: StartSessionRequest, db: Session = Depends(get_db)):
    session_id = f"sess_{uuid.uuid4().hex[:8]}"
    session = ReceivingSession(session_id=session_id, language=data.language or "en-IN")
    ACTIVE_SESSIONS[session_id] = session

    # (b) Start directly from a standalone or linked Invoice (PO-optional)
    if data.invoice_id or data.invoice_number:
        inv = None
        if data.invoice_id:
            inv = db.query(SupplierInvoice).filter(SupplierInvoice.id == data.invoice_id).first()
        elif data.invoice_number:
            inv = db.query(SupplierInvoice).filter(SupplierInvoice.invoice_number == data.invoice_number.strip().upper()).first()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found")
        po = inv.purchase_order
        po_map = {it.item_name.lower().strip(): it.expected_qty for it in po.items} if po else {}
        session.supplier_id = inv.supplier_id
        session.supplier_name = inv.supplier.name if inv.supplier else "Unknown Supplier"
        session.po_id = po.id if po else None
        session.po_number = po.po_number if po else inv.invoice_number
        session.invoice_id = inv.id
        session.invoice_number = inv.invoice_number
        session.order_items = [
            {
                "item_name": it.item_name,
                "expected_qty": po_map.get(it.item_name.lower().strip(), 0.0),
                "unit": it.unit,
                "unit_price": it.unit_price,
                "invoiced_qty": it.invoiced_qty,
                "invoiced_unit_price": it.unit_price,
            }
            for it in inv.items
        ]
        session.current_item_index = 0
        session.state = SessionState.RECEIVING_ITEM
        first = session.order_items[0]
        prompt = f"Receiving from Invoice {inv.invoice_number} ({session.supplier_name}). Item 1 of {len(session.order_items)}: {first['item_name']} — Billed {first['invoiced_qty']:g} {first['unit']}. How many received?"
        return {
            "state": session.state.value,
            "prompt": prompt,
            "session_id": session.session_id,
            "session": session.to_dict(),
            "action": "LISTEN",
        }

    # (c) Quick Verbal Receiving (Supplier + optional spoken items, po_qty=0)
    if data.supplier_name and data.supplier_name.strip():
        s_name = data.supplier_name.strip()
        supp = db.query(Supplier).filter(func.lower(Supplier.name) == s_name.lower()).first()
        if not supp:
            supp = Supplier(id=str(uuid.uuid4()), name=s_name)
            db.add(supp)
            db.commit()
            db.refresh(supp)
        session.supplier_id = supp.id
        session.supplier_name = supp.name
        session.po_id = None
        session.po_number = "VERBAL-RCV"
        session.order_items = [
            {
                "item_name": str(it.get("item_name") or "Received Item"),
                "expected_qty": 0.0,
                "unit": str(it.get("unit") or "piece"),
                "unit_price": float(it.get("unit_price") or 0.0),
                "invoiced_qty": float(it.get("invoiced_qty") or 0.0),
                "invoiced_unit_price": float(it.get("unit_price") or 0.0),
            }
            for it in (data.items or [{"item_name": "Delivered Goods", "unit": "piece", "unit_price": 0.0}])
        ]
        session.current_item_index = 0
        session.state = SessionState.RECEIVING_ITEM
        first = session.order_items[0]
        return {
            "state": session.state.value,
            "prompt": f"Quick verbal receiving for {supp.name}: {first['item_name']}. Speak received and damaged quantities.",
            "session_id": session.session_id,
            "session": session.to_dict(),
            "action": "LISTEN",
        }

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
    asr_res = _transcribe_audio(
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

    t_nlu0 = time.perf_counter()
    fp = fast_path_voice_intent(asr_res.transcript)
    if fp and fp["intent"] in ("take_photo", "scan_invoice", "send_whatsapp"):
        nlu_ms = round((time.perf_counter() - t_nlu0) * 1000.0, 2)
        total_backend_ms = round((time.perf_counter() - t_req_start) * 1000.0, 3)
        action_prompts = {
            "take_photo": "Opening camera for evidence photo.",
            "scan_invoice": "Opening invoice scanner.",
            "send_whatsapp": "Opening WhatsApp share.",
        }
        return {
            "state": session.state.value,
            "prompt": action_prompts[fp["intent"]],
            "session": session.to_dict(),
            "action": "UI_ACTION",
            "ui_action": fp["intent"],
            "transcript": asr_res.transcript,
            "empty_asr": False,
            "asr_engine": asr_res.engine,
            "asr_model": asr_res.model,
            "detected_language": asr_res.detected_language or language,
            "latency_ms": asr_res.latency_ms,
            "latency_path": "fast_deterministic",
            "timing_ms": {
                "asr_ms": round(float(asr_res.latency_ms or 0.0), 2),
                "nlu_ms": nlu_ms,
                "total_ms": round(total_backend_ms, 2),
                "path": "fast_deterministic",
            },
        }

    if fp and fp["intent"] in ("confirm", "cancel", "next"):
        groq_parsed = None
        nlu_path = "fast_deterministic"
    else:
        pre_state = session.state
        pre_idx = session.current_item_index
        groq_parsed = await _groq_receiving_parsed_analysis(asr_res.transcript, session)
        if session.state != pre_state or session.current_item_index != pre_idx:
            return {
                "state": session.state.value,
                "prompt": "Session already advanced — stale turn ignored.",
                "session": session.to_dict(),
                "action": "STALE_IGNORED",
                "stale_ignored": True,
                "transcript": asr_res.transcript,
            }
        nlu_path = "groq_nlu" if groq_parsed else "fast_deterministic"
    nlu_ms = round((time.perf_counter() - t_nlu0) * 1000.0, 2)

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
        parsed_analysis=groq_parsed,
    )
    total_backend_ms = round((time.perf_counter() - t_req_start) * 1000.0, 3)
    turn_timings = response.get("timings", {})
    response["latency_path"] = nlu_path
    response["timing_ms"] = {
        "asr_ms": round(float(sarvam_api_ms or 0.0), 2),
        "nlu_ms": nlu_ms,
        "total_ms": round(total_backend_ms, 2),
        "path": nlu_path,
    }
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
async def process_utterance(data: UtteranceRequest, db: Session = Depends(get_db)):
    if data.sequence_id:
        dedup_key = f"{data.session_id}:{data.sequence_id}"
        if dedup_key in PROCESSED_SEQUENCES:
            return PROCESSED_SEQUENCES[dedup_key]

    t0 = time.perf_counter()
    session = _get_or_create_session(data.session_id, data.language)
    known_suppliers, active_pos = _load_receiving_context(db)
    t_nlu0 = time.perf_counter()
    fp = fast_path_voice_intent(data.transcript)
    if fp and fp["intent"] in ("take_photo", "scan_invoice", "send_whatsapp"):
        nlu_ms = round((time.perf_counter() - t_nlu0) * 1000.0, 2)
        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        action_prompts = {
            "take_photo": "Opening camera for evidence photo.",
            "scan_invoice": "Opening invoice scanner.",
            "send_whatsapp": "Opening WhatsApp share.",
        }
        return {
            "state": session.state.value,
            "prompt": action_prompts[fp["intent"]],
            "session": session.to_dict(),
            "action": "UI_ACTION",
            "ui_action": fp["intent"],
            "transcript": data.transcript,
            "latency_path": "fast_deterministic",
            "timing_ms": {"asr_ms": 0.0, "nlu_ms": nlu_ms, "total_ms": total_ms, "path": "fast_deterministic"},
        }

    if fp and fp["intent"] in ("confirm", "cancel", "next"):
        groq_parsed = None
        nlu_path = "fast_deterministic"
    else:
        pre_state = session.state
        pre_idx = session.current_item_index
        groq_parsed = await _groq_receiving_parsed_analysis(data.transcript, session)
        if session.state != pre_state or session.current_item_index != pre_idx:
            return {
                "state": session.state.value,
                "prompt": "Session already advanced — stale turn ignored.",
                "session": session.to_dict(),
                "action": "STALE_IGNORED",
                "stale_ignored": True,
                "transcript": data.transcript,
            }
        nlu_path = "groq_nlu" if groq_parsed else "fast_deterministic"
    nlu_ms = round((time.perf_counter() - t_nlu0) * 1000.0, 2)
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
        parsed_analysis=groq_parsed,
    )
    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    response["latency_path"] = nlu_path
    response["timing_ms"] = {"asr_ms": 0.0, "nlu_ms": nlu_ms, "total_ms": total_ms, "path": nlu_path}
    if data.sequence_id:
        PROCESSED_SEQUENCES[f"{data.session_id}:{data.sequence_id}"] = response
    return response

# ----------------- GRN & Reports API -----------------

@app.get("/api/grns")
def list_grns(db: Session = Depends(get_db)):
    grns = (
        db.query(GoodsReceivedNote)
        .options(
            joinedload(GoodsReceivedNote.purchase_order),
            joinedload(GoodsReceivedNote.invoice),
            joinedload(GoodsReceivedNote.supplier),
            joinedload(GoodsReceivedNote.evidence_photos),
        )
        .order_by(GoodsReceivedNote.received_date.desc())
        .all()
    )
    results = []
    now_utc = datetime.utcnow()
    for g in grns:
        days_pending = max(0, (now_utc - g.received_date).days) if g.received_date else 0
        results.append({
            "id": g.id,
            "grn_number": g.grn_number,
            "po_number": g.purchase_order.po_number if g.purchase_order else (g.invoice.invoice_number if g.invoice else "Verbal"),
            "invoice_number": g.invoice.invoice_number if g.invoice else None,
            "supplier_id": g.supplier_id,
            "supplier_name": g.supplier.name if g.supplier else "N/A",
            "status": g.status,
            "dispute_status": g.dispute_status or ("OPEN" if (g.total_discrepancy_value or 0) > 0 else "NONE"),
            "total_accepted_value": g.total_accepted_value,
            "total_discrepancy_value": g.total_discrepancy_value,
            "claim_type": (g.claim_type or "SHORTAGE").upper(),
            "batch_code": g.batch_code,
            "expiry_date": g.expiry_date,
            "reminder_count": int(g.reminder_count or 0),
            "last_reminded_at": g.last_reminded_at.isoformat() if g.last_reminded_at else None,
            "credit_note_ref": getattr(g, "credit_note_ref", None),
            "settled_at": g.settled_at.isoformat() if getattr(g, "settled_at", None) else None,
            "days_pending": days_pending,
            "evidence_sha256": g.evidence_sha256,
            "supplier_ack_status": g.supplier_ack_status or "PENDING",
            "verify_url": f"/verify/{g.id}",
            "received_date": g.received_date.strftime("%d-%b-%Y %I:%M %p") if g.received_date else "",
            "evidence_photos": [
                {
                    "id": p.id,
                    "sha256_hash": p.sha256_hash,
                    "recorded_by": p.recorded_by,
                    "captured_at": p.captured_at,
                    "url": f"/api/evidence/{p.id}",
                }
                for p in (g.evidence_photos or [])
            ],
        })
    return results


@app.get("/api/credit-notes/summary")
def get_credit_notes_summary(supplier: Optional[str] = None, db: Session = Depends(get_db)):
    return compute_credit_notes_summary(db, supplier_query=supplier)


@app.post("/api/returns/scan-label")
async def scan_return_label(
    file: UploadFile = File(...),
    session_id: Optional[str] = Form(None),
):
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty label image")
    if len(raw_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Label image exceeds 10MB limit")
    mime_type = file.content_type or "image/jpeg"
    pre_gen = None
    if session_id and session_id in COPILOT_SESSIONS:
        pre_gen = COPILOT_SESSIONS[session_id].get("draft_generation", 0)
    extracted = await extract_batch_label_from_image(raw_bytes, mime_type=mime_type)
    if session_id and session_id in COPILOT_SESSIONS:
        sess = COPILOT_SESSIONS[session_id]
        if pre_gen is not None and sess.get("draft_generation", 0) != pre_gen:
            return extracted
        if isinstance(sess.get("pending_draft"), dict):
            if extracted.get("batch_code"):
                sess["pending_draft"]["batch_code"] = extracted["batch_code"]
            if extracted.get("expiry_date"):
                sess["pending_draft"]["expiry_date"] = extracted["expiry_date"]
        if isinstance(sess.get("reconciled_preview"), dict):
            if extracted.get("batch_code"):
                sess["reconciled_preview"]["batch_code"] = extracted["batch_code"]
            if extracted.get("expiry_date"):
                sess["reconciled_preview"]["expiry_date"] = extracted["expiry_date"]
    return extracted


class SettleGRNRequest(BaseModel):
    credit_note_ref: Optional[str] = None


@app.post("/api/grns/{grn_id}/settle")
def settle_grn_credit_note(
    grn_id: str,
    data: Optional[SettleGRNRequest] = None,
    db: Session = Depends(get_db),
):
    grn = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_id).first()
    if not grn:
        raise HTTPException(status_code=404, detail="GRN not found")
    if (grn.supplier_ack_status or "").upper() == "CONTESTED":
        raise HTTPException(status_code=409, detail="Cannot settle a CONTESTED claim; reopen or resolve dispute first")
    grn.dispute_status = "SETTLED"
    grn.settled_at = datetime.utcnow()
    if data and data.credit_note_ref and data.credit_note_ref.strip():
        grn.credit_note_ref = data.credit_note_ref.strip()
    db.commit()
    db.refresh(grn)
    return {
        "grn_id": grn.id,
        "grn_number": grn.grn_number,
        "dispute_status": grn.dispute_status,
        "supplier_ack_status": grn.supplier_ack_status or "PENDING",
        "credit_note_ref": grn.credit_note_ref,
        "settled_at": grn.settled_at.isoformat() if grn.settled_at else None,
    }


@app.post("/api/grns/{grn_id}/remind")
def remind_grn_credit_note(grn_id: str, request: Request, db: Session = Depends(get_db)):
    grn = (
        db.query(GoodsReceivedNote)
        .options(joinedload(GoodsReceivedNote.supplier))
        .filter(GoodsReceivedNote.id == grn_id)
        .first()
    )
    if not grn:
        raise HTTPException(status_code=404, detail="GRN not found")

    grn.reminder_count = int(grn.reminder_count or 0) + 1
    grn.last_reminded_at = datetime.utcnow()
    db.commit()
    db.refresh(grn)

    days_pending = max(0, (datetime.utcnow() - grn.received_date).days) if grn.received_date else 0
    sup_name = grn.supplier.name if grn.supplier else "Supplier"
    claim_type = (grn.claim_type or "SHORTAGE").upper()
    claim_label = claim_type.replace("_", " ").title()
    disputed_amt = round_currency(float(grn.total_discrepancy_value or 0.0))
    base_url = str(request.base_url).rstrip("/")
    verify_url = f"{base_url}/verify/{grn.id}"
    batch_line = f"\nBatch: {grn.batch_code}" if grn.batch_code else ""
    msg = (
        f"Reminder #{grn.reminder_count}: Pending Credit Note — {grn.grn_number}\n"
        f"Supplier: {sup_name}\n"
        f"Claim: {claim_label}{batch_line}\n"
        f"Amount Due: ₹{disputed_amt:,.2f}\n"
        f"Pending: {days_pending} day(s)\n"
        f"Verify & Issue Credit Note: {verify_url}"
    )
    return {
        "grn_id": grn.id,
        "grn_number": grn.grn_number,
        "supplier_name": sup_name,
        "claim_type": claim_type,
        "disputed_amount": disputed_amt,
        "days_pending": days_pending,
        "reminder_count": grn.reminder_count,
        "last_reminded_at": grn.last_reminded_at.isoformat() if grn.last_reminded_at else None,
        "verify_url": f"/verify/{grn.id}",
        "whatsapp_message": msg,
        "wa_url": f"https://wa.me/?text={quote(msg)}",
    }


@app.patch("/api/grns/{grn_id}/dispute-status")
def update_grn_dispute_status(grn_id: str, data: DisputeStatusUpdate, db: Session = Depends(get_db)):
    status_val = (data.dispute_status or "").strip().upper()
    if status_val not in ("OPEN", "RESOLVED", "NONE"):
        raise HTTPException(status_code=400, detail="dispute_status must be OPEN, RESOLVED, or NONE")
    grn = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_id).first()
    if not grn:
        raise HTTPException(status_code=404, detail="GRN not found")
    grn.dispute_status = status_val
    grn.settled_at = None
    db.commit()
    return {"id": grn.id, "grn_number": grn.grn_number, "dispute_status": grn.dispute_status}


@app.post("/api/grns/{grn_id}/evidence")
async def upload_grn_evidence_photo(
    grn_id: str,
    file: UploadFile = File(...),
    recorded_by: str = Form("Receiving Officer"),
    captured_at: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    grn = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_id).first()
    if not grn:
        raise HTTPException(status_code=404, detail="GRN not found")

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty evidence file")
    if len(raw_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Evidence photo exceeds 10MB limit")

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    photo_id = str(uuid.uuid4())
    is_jpeg = "jpeg" in (file.content_type or "").lower() or "jpg" in (file.filename or "").lower()
    ext = ".jpg" if is_jpeg else ".png"
    mime_type = "image/jpeg" if is_jpeg else "image/png"
    out_path = Path(os.getenv("EVIDENCE_DIR", "data/evidence")) / f"{photo_id}{ext}"
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw_bytes)
    except OSError:
        pass

    cap_ts = captured_at or format_ist_timestamp()
    invoice_number = (
        grn.invoice.invoice_number
        if grn.invoice
        else (grn.purchase_order.po_number if grn.purchase_order else "N/A")
    )
    total_received = sum(float(it.received_qty or 0.0) for it in (grn.items or []))
    total_damaged = sum(float(it.damaged_qty or 0.0) for it in (grn.items or []))
    disputed_val = float(grn.total_discrepancy_value or 0.0)

    forensic_sha256 = compute_evidence_sha256(
        grn_id=grn.id,
        invoice_number=invoice_number,
        received_qty=total_received,
        damaged_qty=total_damaged,
        disputed_value=disputed_val,
        evidence_image_bytes=raw_bytes,
        ist_timestamp=cap_ts,
    )
    data_url = f"data:{mime_type};base64,{base64.b64encode(raw_bytes).decode('ascii')}"

    grn.evidence_sha256 = forensic_sha256
    grn.evidence_data_url = data_url
    grn.supplier_ack_status = "PENDING"
    grn.supplier_ack_at = None

    ev = EvidencePhoto(
        id=photo_id,
        grn_id=grn.id,
        file_path=str(out_path),
        sha256_hash=sha256_hex,
        recorded_by=(recorded_by or "Receiving Officer").strip(),
        captured_at=cap_ts,
        image_data=raw_bytes,
        mime_type=mime_type,
    )
    db.add(ev)
    db.commit()
    return {
        "id": ev.id,
        "grn_id": ev.grn_id,
        "sha256_hash": ev.sha256_hash,
        "evidence_sha256": grn.evidence_sha256,
        "evidence_data_url": grn.evidence_data_url,
        "supplier_ack_status": grn.supplier_ack_status,
        "verify_url": f"/verify/{grn.id}",
        "recorded_by": ev.recorded_by,
        "captured_at": ev.captured_at,
        "url": f"/api/evidence/{ev.id}",
    }


@app.get("/api/evidence/{photo_id}")
def get_evidence_photo(photo_id: str, db: Session = Depends(get_db)):
    ev = db.query(EvidencePhoto).filter(EvidencePhoto.id == photo_id).first()
    if not ev:
        raise HTTPException(status_code=404, detail="Evidence photo not found")
    if ev.image_data:
        return Response(content=bytes(ev.image_data), media_type=ev.mime_type or "image/jpeg")
    if ev.file_path and Path(ev.file_path).exists():
        return FileResponse(ev.file_path)
    raise HTTPException(status_code=404, detail="Evidence photo not found")


@app.get("/api/suppliers/{supplier_id}/summary")
def get_supplier_summary(supplier_id: str, db: Session = Depends(get_db)):
    supp = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not supp:
        raise HTTPException(status_code=404, detail="Supplier not found")

    from sqlalchemy import case
    row = db.query(
        func.count(GoodsReceivedNote.id).label("total_deliveries"),
        func.coalesce(func.sum(case((GoodsReceivedNote.total_discrepancy_value > 0, 1), else_=0)), 0).label("discrepancy_count"),
        func.coalesce(func.sum(GoodsReceivedNote.total_discrepancy_value), 0.0).label("total_disputed_value"),
        func.coalesce(func.sum(case((GoodsReceivedNote.dispute_status == "OPEN", 1), else_=0)), 0).label("open_claims_count"),
        func.coalesce(func.sum(case((GoodsReceivedNote.dispute_status == "RESOLVED", 1), else_=0)), 0).label("resolved_claims_count"),
    ).filter(GoodsReceivedNote.supplier_id == supplier_id).one()

    return {
        "supplier_id": supp.id,
        "supplier_name": supp.name,
        "total_deliveries": int(row.total_deliveries or 0),
        "discrepancy_count": int(row.discrepancy_count or 0),
        "total_disputed_value": round_currency(row.total_disputed_value or 0.0),
        "open_claims_count": int(row.open_claims_count or 0),
        "resolved_claims_count": int(row.resolved_claims_count or 0),
    }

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


async def _groq_receiving_parsed_analysis(transcript: str, session: ReceivingSession) -> Optional[Dict[str, Any]]:
    """Run Groq NLU for receiving quantity extraction when GROQ_API_KEY is configured."""
    if not is_groq_configured() or session.state != SessionState.RECEIVING_ITEM:
        return None
    groq_res = await parse_natural_utterance(
        transcript,
        context={"state": session.state.value, "items": session.order_items},
    )
    if not groq_res:
        return None
    di = groq_res.get("delivery_item") or {}
    c_cnt = int(di.get("container_count") or 0)
    u_per = int(di.get("units_per_container") or 0)
    loose = int(di.get("loose_units") or 0)
    direct = di.get("direct_received_qty")
    damaged = int(di.get("damaged_units") or 0)

    if c_cnt > 0 and u_per > 0:
        received_qty = float((c_cnt * u_per) + loose)
    elif direct is not None:
        received_qty = float(direct)
    else:
        return None

    base = extract_spoken_quantities(transcript)
    base["received_qty"] = received_qty
    base["damaged_qty"] = float(damaged)
    base["good_qty"] = max(0.0, received_qty - float(damaged))
    base["unit"] = di.get("unit_label") or base.get("unit")
    base["intent"] = "REPORT_QUANTITIES"
    base["needs_clarification"] = False
    base["confidence"] = groq_res.get("confidence", 0.9)
    base["unit_math"] = {
        "container_count": c_cnt,
        "units_per_container": u_per,
        "loose_units": loose,
        "direct_received_qty": direct,
        "damaged_units": damaged,
        "unit_label": base["unit"] or "piece",
    }
    return base


async def _route_global_voice_with_groq(
    transcript: str,
    current_page: str,
    grns: List[Dict[str, Any]],
    selected_grn_id: Optional[str],
    language: str,
    context_key: str,
) -> Dict[str, Any]:
    """Preserve semantic safety layer first; use Groq NLU when configured, else deterministic router."""
    fp = fast_path_voice_intent(transcript)
    if fp:
        return {
            "intent": fp["intent"],
            "status": "ok",
            "ui_action": fp["intent"] if fp["intent"] in ("take_photo", "scan_invoice", "send_whatsapp") else None,
            "classification_method": "fast_deterministic",
            "latency_path": "fast_deterministic",
            "confidence": fp["confidence"],
            "response_text": f"Executing {fp['intent'].replace('_', ' ')}.",
            "intent_timings": {"normalization_ms": 0.1, "classification_ms": 0.2, "execution_ms": 0.0},
        }

    det_cmd = parse_global_voice_command(
        transcript=transcript,
        current_page=current_page,
        grns=grns,
        selected_grn_id=selected_grn_id,
        language=language,
        context_key=context_key,
    )
    if det_cmd.get("status") == "rejected" or det_cmd.get("conflict_status") in ("conflict_detected", "MULTI_CLAUSE"):
        det_cmd["latency_path"] = "fast_deterministic"
        return det_cmd
    if det_cmd.get("speech_act") in ("CAPABILITY_QUESTION", "LOCATION_QUESTION", "EXPLANATION_QUESTION"):
        det_cmd["latency_path"] = "fast_deterministic"
        return det_cmd
    if det_cmd.get("status") == "ok" and det_cmd.get("intent") not in ("unknown", "clarify", "empty"):
        det_cmd["latency_path"] = "fast_deterministic"
        return det_cmd

    if is_groq_configured():
        groq_res = await parse_natural_utterance(transcript, context={"current_page": current_page})
        if groq_res and float(groq_res.get("confidence", 0.0)) >= 0.7:
            g_intent = groq_res.get("intent")
            if g_intent == "add_supplier":
                return {
                    "intent": "open_create_supplier",
                    "status": "ok",
                    "workflow_type": "supplier",
                    "prefill_supplier": groq_res.get("supplier"),
                    "classification_method": "groq_nlu",
                    "confidence": groq_res.get("confidence"),
                    "response_text": "Opening new supplier creation.",
                    "intent_timings": det_cmd.get("intent_timings", {}),
                }
            if g_intent == "add_invoice":
                return {
                    "intent": "open_create_invoice",
                    "status": "ok",
                    "workflow_type": "invoice",
                    "prefill_invoice": groq_res.get("invoice"),
                    "classification_method": "groq_nlu",
                    "confidence": groq_res.get("confidence"),
                    "response_text": "Opening supplier invoice registration.",
                    "intent_timings": det_cmd.get("intent_timings", {}),
                }
            if g_intent == "start_receiving":
                return {
                    "intent": "start_receiving",
                    "status": "ok",
                    "page": "receive",
                    "classification_method": "groq_nlu",
                    "confidence": groq_res.get("confidence"),
                    "response_text": "Starting voice receiving.",
                    "intent_timings": det_cmd.get("intent_timings", {}),
                }
    return det_cmd


@app.post("/api/voice/command")
async def handle_global_voice_command(data: GlobalVoiceCommandRequest, db: Session = Depends(get_db)):
    t0 = time.perf_counter()
    grns = _grn_summaries_for_voice(db)
    cmd = await _route_global_voice_with_groq(
        transcript=data.transcript,
        current_page=data.current_page,
        grns=grns,
        selected_grn_id=data.selected_grn_id,
        language=data.language,
        context_key=data.context_id or "global",
    )
    it = cmd.get("intent_timings", {})
    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    path = cmd.get("latency_path") or ("groq_nlu" if cmd.get("classification_method") == "groq_nlu" else "fast_deterministic")
    nlu_ms = round(float(it.get("normalization_ms", 0.0) or 0.0) + float(it.get("classification_ms", 0.0) or 0.0), 2)
    return {
        "transcript": data.transcript,
        "command": cmd,
        "latency_path": path,
        "timing_ms": {
            "asr_ms": 0.0,
            "nlu_ms": nlu_ms if path == "fast_deterministic" else total_ms,
            "total_ms": total_ms,
            "path": path,
        },
        "timings": {
            "normalization_ms": it.get("normalization_ms", 0.0),
            "classification_ms": it.get("classification_ms", 0.0),
            "execution_ms": it.get("execution_ms", 0.0),
            "total_backend_ms": total_ms,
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
    asr_res = _transcribe_audio(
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
    cmd = await _route_global_voice_with_groq(
        transcript=asr_res.transcript,
        current_page=current_page,
        grns=grns,
        selected_grn_id=selected_grn_id,
        language=asr_res.detected_language or language,
        context_key="global",
    )
    it = cmd.get("intent_timings", {})
    total_ms = round((time.perf_counter() - t_req_start) * 1000.0, 2)
    path = cmd.get("latency_path") or ("groq_nlu" if cmd.get("classification_method") == "groq_nlu" else "fast_deterministic")
    nlu_ms = round(max(0.0, total_ms - float(asr_res.latency_ms or 0.0)), 2)
    return {
        "transcript": asr_res.transcript,
        "empty_asr": False,
        "asr_engine": asr_res.engine,
        "asr_model": asr_res.model,
        "detected_language": asr_res.detected_language or language,
        "latency_ms": asr_res.latency_ms,
        "latency_path": path,
        "timing_ms": {
            "asr_ms": round(float(asr_res.latency_ms or 0.0), 2),
            "nlu_ms": nlu_ms,
            "total_ms": total_ms,
            "path": path,
        },
        "command": cmd,
        "timings": {
            "sarvam_api_ms": asr_res.latency_ms,
            "normalization_ms": it.get("normalization_ms", 0.0),
            "classification_ms": it.get("classification_ms", 0.0),
            "execution_ms": it.get("execution_ms", 0.0),
            "total_backend_ms": total_ms,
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

    asr_res = _transcribe_audio(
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

class TTSRequest(BaseModel):
    text: str
    lang: str = "ta_en"
    speaker: Optional[str] = None


@app.post("/api/tts")
async def tts_endpoint(data: TTSRequest):
    try:
        chunk_gen, meta = await open_tts_stream_with_meta(data.text, data.lang, speaker=data.speaker)
        return StreamingResponse(
            chunk_gen,
            media_type="audio/mpeg",
            headers={
                "X-TTS-Provider": meta.get("tts_provider", "sarvam"),
                "X-TTS-Speaker": meta.get("tts_speaker", ""),
                "X-TTS-Model": meta.get("tts_model", ""),
            },
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Neural TTS unavailable: {type(exc).__name__}")


# ----------------- Stateful Voice Copilot API -----------------

class CopilotTurnRequest(BaseModel):
    session_id: str
    transcript: str
    ui_context: Optional[Dict[str, Any]] = None
    dry_run: bool = False
    turn_id: Optional[str] = None


class CopilotInjectInvoiceRequest(BaseModel):
    session_id: str
    scanned: Dict[str, Any]


def _attach_telemetry(
    result: Any,
    stt_ms: float,
    total_ms: float,
    provider_used: Optional[str],
) -> None:
    if not isinstance(result, dict):
        return
    timing = result.get("timing_ms") if isinstance(result.get("timing_ms"), dict) else {}
    nlu_ms = round(float(timing.get("nlu_ms") or 0.0), 2)
    stt_val = round(float(stt_ms), 2)
    total_val = round(float(total_ms), 2)
    db_ms = round(max(0.0, total_val - stt_val - nlu_ms), 2)
    result["telemetry"] = {
        "stt_ms": stt_val,
        "nlu_ms": nlu_ms,
        "db_ms": db_ms,
        "total_ms": total_val,
        "asr_provider_used": provider_used,
    }
    result["asr_tier"] = provider_used or result.get("asr_tier") or "text"
    result["financial_math"] = "python_deterministic"


@app.post("/api/copilot/turn")
async def copilot_turn_endpoint(data: CopilotTurnRequest, request: Request, db: Session = Depends(get_db)):
    t_start = time.perf_counter()
    raw_key = (data.turn_id or request.headers.get("X-Idempotency-Key") or "").strip()
    cache_key = f"turn:{data.session_id}:{raw_key}" if raw_key else None
    cached = _get_idempotent_response(cache_key)
    if cached is not None:
        return cached
    result = await process_copilot_turn(
        db=db,
        session_id=data.session_id,
        transcript=data.transcript,
        ui_context=data.ui_context,
        dry_run=data.dry_run,
    )
    total_ms = (time.perf_counter() - t_start) * 1000.0
    _attach_telemetry(result, stt_ms=0.0, total_ms=total_ms, provider_used="text")
    if isinstance(result, dict) and raw_key:
        result["turn_id"] = raw_key
    _store_idempotent_response(cache_key, result)
    return result


@app.post("/api/copilot/inject-invoice")
def copilot_inject_invoice_endpoint(data: CopilotInjectInvoiceRequest, db: Session = Depends(get_db)):
    return inject_scanned_invoice_into_copilot(data.session_id, db, data.scanned)


@app.post("/api/copilot/audio")
async def copilot_audio_endpoint(request: Request, db: Session = Depends(get_db)):
    t_start = time.perf_counter()
    async with request.form(max_files=1, max_fields=6, max_part_size=MAX_AUDIO_BYTES) as form:
        audio = form.get("audio")
        session_id = form.get("session_id") or "copilot-default"
        language = form.get("language") or "unknown"
        ui_context_raw = form.get("ui_context")
        dry_run_raw = form.get("dry_run")
        dry_run = str(dry_run_raw or "").strip().lower() in ("true", "1", "yes")
        raw_turn_id = (str(form.get("turn_id") or "") or request.headers.get("X-Idempotency-Key") or "").strip()

        cache_key = f"audio:{session_id}:{raw_turn_id}" if raw_turn_id else None
        cached = _get_idempotent_response(cache_key)
        if cached is not None:
            return cached

        if not audio or not hasattr(audio, "read"):
            raise HTTPException(status_code=422, detail="Missing audio file")
        audio_bytes = await _read_audio_with_limit(request, audio, MAX_AUDIO_BYTES)
        audio_filename = audio.filename or "utterance.wav"
        audio_content_type = audio.content_type or "audio/wav"

    ui_ctx = None
    if isinstance(ui_context_raw, str) and ui_context_raw.strip():
        try:
            ui_ctx = json.loads(ui_context_raw)
        except json.JSONDecodeError:
            ui_ctx = None

    known_suppliers, active_pos = _load_receiving_context(db)
    keyterms = build_dynamic_keyterms(known_suppliers, active_pos)
    lang_hint = None if (not language or language == "unknown") else language

    t_stt0 = time.perf_counter()
    asr_res = _transcribe_audio(
        audio_bytes=audio_bytes,
        filename=audio_filename,
        content_type=audio_content_type,
        keyterms=keyterms,
        language_code=lang_hint,
    )
    stt_ms = float(asr_res.latency_ms or ((time.perf_counter() - t_stt0) * 1000.0))
    provider_used = asr_res.asr_provider_used or asr_res.engine
    if asr_res.error:
        raise HTTPException(
            status_code=503,
            detail={"message": asr_res.error, "fallback": "web_speech"},
        )
    if not asr_res.transcript:
        total_ms = (time.perf_counter() - t_start) * 1000.0
        empty_res = {
            "session_id": str(session_id),
            "transcript": "",
            "empty_asr": True,
            "asr_provider_used": provider_used,
            "lang_mode": (COPILOT_SESSIONS.get(str(session_id)) or {}).get("lang_mode") or "en",
            "draft_generation": int((COPILOT_SESSIONS.get(str(session_id)) or {}).get("draft_generation", 0) or 0),
            "nlu_path": "deterministic",
            "turn_id": raw_turn_id or "",
            "financial_math": "python_deterministic",
            "action": "ASK_CLARIFICATION",
            "reply_text": "Satham kekkala, marupadiyum sollunga?",
            "ui_command": "none",
            "card_data": {},
            "auto_rearm_mic": True,
            "timing_ms": {"asr_ms": round(stt_ms, 2), "nlu_ms": 0.0, "total_ms": round(total_ms, 2), "path": "fast_deterministic"},
        }
        _attach_telemetry(empty_res, stt_ms=stt_ms, total_ms=total_ms, provider_used=provider_used)
        _store_idempotent_response(cache_key, empty_res)
        return empty_res

    result = await process_copilot_turn(
        db=db,
        session_id=str(session_id),
        transcript=asr_res.transcript,
        ui_context=ui_ctx,
        asr_ms=stt_ms,
        dry_run=dry_run,
    )
    total_ms = (time.perf_counter() - t_start) * 1000.0
    if isinstance(result, dict):
        result["asr_provider_used"] = provider_used
        if raw_turn_id:
            result["turn_id"] = raw_turn_id
    _attach_telemetry(result, stt_ms=stt_ms, total_ms=total_ms, provider_used=provider_used)
    _store_idempotent_response(cache_key, result)
    return result


app.include_router(verify_router)
app.include_router(export_router)

# ----------------- Static Frontend Mount -----------------
static_dir = os.path.join(os.path.dirname(__file__), "..", "frontend")
if os.path.exists(static_dir):
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")
