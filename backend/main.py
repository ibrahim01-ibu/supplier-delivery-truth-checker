"""Main FastAPI Application for Supplier Delivery Truth Checker.
- Starts completely empty (no seeded data).
- Voice receiving session management and state machine API.
- Purchase orders and supplier record management.
- Deterministic 3-way reconciliation and GRN/Debit Note generation.
"""
import uuid
import os
import json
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
from backend.asr_service import (
    is_sarvam_configured, transcribe_audio_sarvam, build_dynamic_keyterms,
    get_sarvam_language_code, DEFAULT_MODEL, DEFAULT_MODE
)

# Initialize Database
engine, SessionLocal = init_db("sqlite:///truth_checker.db")

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

app = FastAPI(title="Supplier Delivery Truth Checker", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory active voice receiving sessions: session_id -> ReceivingSession
ACTIVE_SESSIONS: Dict[str, ReceivingSession] = {}
# Deduplication cache for sequenced audio/utterance retries: (session_id, sequence_id) -> cached response
PROCESSED_SEQUENCES: Dict[str, Dict[str, Any]] = {}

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
    parsed = extract_spoken_quantities(transcript)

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
    db.commit()

    response = session.process_utterance(transcript, known_suppliers, active_pos)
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
    db.commit()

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

            db.commit()
            response["grn_number"] = grn_num
            response["grn_id"] = grn.id

    return response

@app.post("/api/receiving/start")
def start_receiving_session(data: StartSessionRequest):
    session_id = f"sess_{uuid.uuid4().hex[:8]}"
    session = ReceivingSession(session_id=session_id, language=data.language or "en-IN")
    ACTIVE_SESSIONS[session_id] = session
    resp = session.start_receiving()
    return resp

@app.post("/api/receiving/audio")
async def process_audio_utterance(
    audio: UploadFile = File(...),
    session_id: str = Form(...),
    sequence_id: str = Form(...),
    language: Optional[str] = Form("unknown"),
    db: Session = Depends(get_db),
):
    dedup_key = f"{session_id}:{sequence_id}"
    if dedup_key in PROCESSED_SEQUENCES:
        return PROCESSED_SEQUENCES[dedup_key]

    session = _get_or_create_session(session_id, language)
    known_suppliers, active_pos = _load_receiving_context(db)

    current_item = None
    if session.order_items and 0 <= session.current_item_index < len(session.order_items):
        current_item = session.order_items[session.current_item_index]

    keyterms = build_dynamic_keyterms(known_suppliers, active_pos, current_item=current_item)
    audio_bytes = await audio.read()

    lang_hint = None if (not language or language == "unknown") else language
    asr_res = transcribe_audio_sarvam(
        audio_bytes=audio_bytes,
        filename=audio.filename or "utterance.webm",
        content_type=audio.content_type or "audio/webm",
        keyterms=keyterms,
        language_code=lang_hint,
    )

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
        return {
            "state": session.state.value,
            "prompt": "தயவுசெய்து மீண்டும் கூறவும்." if session.language.startswith("ta") else "No speech detected. Please speak again.",
            "session": session.to_dict(),
            "action": "LISTEN",
            "transcript": "",
            "asr_engine": asr_res.engine,
            "asr_model": asr_res.model,
            "latency_ms": asr_res.latency_ms,
            "needs_clarification": True,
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
def get_grn_report_html(grn_id: str, db: Session = Depends(get_db)):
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

    return generate_grn_html(
        grn_number=grn.grn_number,
        summary=summary,
        receiver_name=grn.receiver_name or "Voice Operator",
        received_date=grn.received_date.strftime("%d-%b-%Y %I:%M %p") if grn.received_date else None
    )

# ----------------- Static Frontend Mount -----------------
static_dir = os.path.join(os.path.dirname(__file__), "..", "frontend")
if os.path.exists(static_dir):
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")
