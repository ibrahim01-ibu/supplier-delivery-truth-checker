"""Forensic SHA-256 evidence integrity, statutory MSMED Act Sec 2(b) notice,
and public two-player /verify/{grn_id} verification router.
"""
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload

from backend.database import GoodsReceivedNote, get_db

IST = timezone(timedelta(hours=5, minutes=30))
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

verify_router = APIRouter()


class SupplierRespondRequest(BaseModel):
    status: str
    remarks: Optional[str] = None


def format_ist_timestamp(dt: Optional[datetime] = None) -> str:
    """Format a UTC or aware datetime as a deterministic IST timestamp string."""
    if dt is None:
        aware = datetime.now(IST)
    elif dt.tzinfo is None:
        aware = dt.replace(tzinfo=timezone.utc).astimezone(IST)
    else:
        aware = dt.astimezone(IST)
    return aware.strftime("%d-%b-%Y %I:%M:%S %p IST")


def compute_evidence_sha256(
    grn_id: str,
    invoice_number: str,
    received_qty: float,
    damaged_qty: float,
    disputed_value: float,
    evidence_image_bytes: bytes,
    ist_timestamp: str,
) -> str:
    """Compute deterministic SHA-256 over GRN math, evidence image bytes, and IST timestamp."""
    h = hashlib.sha256()
    prefix = (
        f"{grn_id or ''}|{invoice_number or ''}|"
        f"{float(received_qty or 0.0):.4f}|{float(damaged_qty or 0.0):.4f}|"
        f"{float(disputed_value or 0.0):.2f}|"
    ).encode("utf-8")
    h.update(prefix)
    h.update(evidence_image_bytes or b"")
    h.update(f"|{ist_timestamp or ''}".encode("utf-8"))
    return h.hexdigest()


@verify_router.get("/verify/{grn_id}", response_class=HTMLResponse)
def get_verify_grn_page(grn_id: str, request: Request, db: Session = Depends(get_db)):
    """Public mobile-first read-only verification page for supplier acknowledgment."""
    grn = (
        db.query(GoodsReceivedNote)
        .options(
            joinedload(GoodsReceivedNote.supplier),
            joinedload(GoodsReceivedNote.invoice),
            joinedload(GoodsReceivedNote.purchase_order),
            joinedload(GoodsReceivedNote.items),
            joinedload(GoodsReceivedNote.evidence_photos),
        )
        .filter(GoodsReceivedNote.id == grn_id)
        .first()
    )
    if not grn:
        raise HTTPException(status_code=404, detail="GRN not found")

    invoice_number = (
        grn.invoice.invoice_number
        if grn.invoice
        else (grn.purchase_order.po_number if grn.purchase_order else "N/A")
    )
    evidence_image_src = grn.evidence_data_url
    if not evidence_image_src and grn.evidence_photos:
        evidence_image_src = f"/api/evidence/{grn.evidence_photos[-1].id}"

    ist_ts = format_ist_timestamp(grn.received_date)
    ack_at_display = format_ist_timestamp(grn.supplier_ack_at) if grn.supplier_ack_at else "Pending"
    claim_type = (grn.claim_type or "SHORTAGE").strip().upper()
    is_return_claim = claim_type in ("EXPIRED_RETURN", "DAMAGED_RETURN")

    return templates.TemplateResponse(
        request=request,
        name="verify_grn.html",
        context={
            "grn_id": grn.id,
            "grn_number": grn.grn_number,
            "supplier_name": grn.supplier.name if grn.supplier else "N/A",
            "invoice_number": invoice_number,
            "receiver_name": grn.receiver_name or "Receiving Officer",
            "ist_timestamp": ist_ts,
            "supplier_ack_status": grn.supplier_ack_status or "PENDING",
            "supplier_ack_at_display": ack_at_display,
            "total_accepted_value": float(grn.total_accepted_value or 0.0),
            "total_discrepancy_value": float(grn.total_discrepancy_value or 0.0),
            "items": grn.items or [],
            "evidence_sha256": grn.evidence_sha256,
            "evidence_image_src": evidence_image_src,
            "claim_type": claim_type,
            "is_return_claim": is_return_claim,
            "batch_code": grn.batch_code,
            "expiry_date": grn.expiry_date,
        },
    )


@verify_router.post("/api/verify/{grn_id}/respond")
def respond_to_verify_grn(
    grn_id: str,
    payload: SupplierRespondRequest,
    db: Session = Depends(get_db),
):
    """Record live supplier response (ACKNOWLEDGED or CONTESTED) for a GRN."""
    status_val = (payload.status or "").strip().upper()
    if status_val not in ("ACKNOWLEDGED", "CONTESTED"):
        raise HTTPException(status_code=400, detail="status must be ACKNOWLEDGED or CONTESTED")

    grn = db.query(GoodsReceivedNote).filter(GoodsReceivedNote.id == grn_id).first()
    if not grn:
        raise HTTPException(status_code=404, detail="GRN not found")

    now_utc = datetime.utcnow()
    grn.supplier_ack_status = status_val
    grn.supplier_ack_at = now_utc
    if payload.remarks:
        clean_remark = payload.remarks.strip()
        if clean_remark:
            grn.notes = f"{grn.notes}\n[Supplier {status_val}]: {clean_remark}".strip() if grn.notes else f"[Supplier {status_val}]: {clean_remark}"

    db.commit()
    db.refresh(grn)

    return {
        "grn_id": grn.id,
        "grn_number": grn.grn_number,
        "supplier_ack_status": grn.supplier_ack_status,
        "supplier_ack_at": grn.supplier_ack_at.isoformat() if grn.supplier_ack_at else None,
        "supplier_ack_at_ist": format_ist_timestamp(grn.supplier_ack_at) if grn.supplier_ack_at else None,
    }
