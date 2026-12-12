"""1-Click ERP & AP Bridge Export Service.
Generates TallyPrime XML vouchers, Zoho Books / RazorpayX 3-way-match JSON,
and accountant-ready reconciliation CSVs for verified GRNs.
"""
import csv
import io
from datetime import timezone, timedelta
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from backend.database import GoodsReceivedNote

IST = timezone(timedelta(hours=5, minutes=30))

export_router = APIRouter()


def _get_db():
    """Lazily bind to main.SessionLocal so tests and production share the same DB."""
    from backend.main import SessionLocal

    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _to_ist_iso(dt) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).isoformat()


def _resolve_evidence_sha256(grn: GoodsReceivedNote) -> Optional[str]:
    sha = getattr(grn, "evidence_sha256", None)
    if sha:
        return sha
    photos = getattr(grn, "evidence_photos", None) or []
    if photos:
        return photos[-1].sha256_hash
    return None


def _build_zoho_payload(grn: GoodsReceivedNote, verify_url: str) -> Dict[str, Any]:
    supplier = grn.supplier
    po = grn.purchase_order
    invoice = grn.invoice
    disputed_val = round(float(grn.total_discrepancy_value or 0.0), 2)
    accepted_val = round(float(grn.total_accepted_value or 0.0), 2)
    evidence_sha256 = _resolve_evidence_sha256(grn)
    sec_2b_logged_at = _to_ist_iso(grn.received_date) if disputed_val > 0 else None

    line_items: List[Dict[str, Any]] = []
    for it in grn.items or []:
        line_items.append({
            "item_name": it.item_name,
            "unit": it.unit,
            "po_qty": float(it.po_qty or 0.0),
            "invoiced_qty": float(it.invoiced_qty or 0.0),
            "received_qty": float(it.received_qty or 0.0),
            "damaged_qty": float(it.damaged_qty or 0.0),
            "missing_qty": float(it.missing_qty or 0.0),
            "accepted_qty": float(it.accepted_qty or 0.0),
            "unit_price": round(float(it.unit_price or 0.0), 2),
            "discrepancy_type": it.discrepancy_type or "NONE",
            "discrepancy_cost": round(float(it.discrepancy_cost or 0.0), 2),
            "remarks": it.remarks or "",
        })

    return {
        "schema_version": "sdtc.ap.3way.v1",
        "grn_id": grn.id,
        "grn_number": grn.grn_number,
        "po_number": po.po_number if po else None,
        "invoice_number": invoice.invoice_number if invoice else None,
        "supplier": {
            "id": grn.supplier_id,
            "name": supplier.name if supplier else "N/A",
            "gstin": supplier.gstin if supplier else None,
            "contact_phone": supplier.contact_phone if supplier else None,
        },
        "received_date": _to_ist_iso(grn.received_date),
        "status": grn.status,
        "dispute_status": grn.dispute_status or "NONE",
        "supplier_ack_status": getattr(grn, "supplier_ack_status", None) or "PENDING",
        "total_accepted_value": accepted_val,
        "disputed_value": disputed_val,
        "evidence_sha256": evidence_sha256,
        "verify_url": verify_url,
        "sec_2b_objection_logged_at": sec_2b_logged_at,
        "line_items": line_items,
    }


def _build_tally_xml(grn: GoodsReceivedNote, verify_url: str) -> str:
    supplier_name = grn.supplier.name if grn.supplier else "Sundry Creditor"
    po_number = grn.purchase_order.po_number if grn.purchase_order else ""
    invoice_number = grn.invoice.invoice_number if grn.invoice else ""
    ref_number = invoice_number or po_number or grn.grn_number
    disputed_val = round(float(grn.total_discrepancy_value or 0.0), 2)
    accepted_val = round(float(grn.total_accepted_value or 0.0), 2)
    claim_type = (getattr(grn, "claim_type", None) or "SHORTAGE").upper()
    vch_type = "Debit Note" if (claim_type in ("EXPIRED_RETURN", "DAMAGED_RETURN") or disputed_val > 0) else "Receipt Note"

    dt = grn.received_date
    if dt is not None:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        tally_date = dt.astimezone(IST).strftime("%Y%m%d")
    else:
        tally_date = "20260101"

    evidence_sha256 = _resolve_evidence_sha256(grn) or "N/A"
    narration = (
        f"SDTC {grn.grn_number} | Ref: {ref_number} | "
        f"Accepted: INR {accepted_val:.2f} | Disputed: INR {disputed_val:.2f} | "
        f"SHA256: {evidence_sha256} | Verify: {verify_url}"
    )

    inventory_entries = []
    for it in grn.items or []:
        qty = float(it.accepted_qty or 0.0) if vch_type == "Receipt Note" else float(
            (it.damaged_qty or 0.0) + (it.missing_qty or 0.0)
        )
        rate = round(float(it.unit_price or 0.0), 2)
        amount = round(qty * rate, 2)
        unit = xml_escape(it.unit or "Nos")
        item_name = xml_escape(it.item_name or "Goods")
        inventory_entries.append(
            f"""          <ALLINVENTORYENTRIES.LIST>
            <STOCKITEMNAME>{item_name}</STOCKITEMNAME>
            <ISDEEMEDPOSITIVE>{"Yes" if vch_type == "Receipt Note" else "No"}</ISDEEMEDPOSITIVE>
            <RATE>{rate:.2f}/{unit}</RATE>
            <AMOUNT>{amount:.2f}</AMOUNT>
            <ACTUALQTY>{qty:g} {unit}</ACTUALQTY>
            <BILLEDQTY>{float(it.invoiced_qty or qty):g} {unit}</BILLEDQTY>
          </ALLINVENTORYENTRIES.LIST>"""
        )

    ledger_amount = disputed_val if vch_type == "Debit Note" else accepted_val
    inventory_block = "\n".join(inventory_entries)

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>Vouchers</REPORTNAME>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <VOUCHER VCHTYPE="{xml_escape(vch_type)}" ACTION="Create">
            <DATE>{tally_date}</DATE>
            <VOUCHERTYPENAME>{xml_escape(vch_type)}</VOUCHERTYPENAME>
            <VOUCHERNUMBER>{xml_escape(grn.grn_number)}</VOUCHERNUMBER>
            <REFERENCE>{xml_escape(ref_number)}</REFERENCE>
            <PARTYLEDGERNAME>{xml_escape(supplier_name)}</PARTYLEDGERNAME>
            <NARRATION>{xml_escape(narration)}</NARRATION>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>{xml_escape(supplier_name)}</LEDGERNAME>
              <ISDEEMEDPOSITIVE>{"Yes" if vch_type == "Debit Note" else "No"}</ISDEEMEDPOSITIVE>
              <AMOUNT>{-ledger_amount if vch_type == "Receipt Note" else ledger_amount:.2f}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
{inventory_block}
          </VOUCHER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>
"""


def _build_csv(grn: GoodsReceivedNote, verify_url: str) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "GRN Number",
        "PO Number",
        "Invoice Number",
        "Supplier Name",
        "Supplier GSTIN",
        "Received Date (IST)",
        "Item Name",
        "Unit",
        "PO Qty",
        "Invoiced Qty",
        "Received Qty",
        "Damaged Qty",
        "Missing Qty",
        "Accepted Qty",
        "Unit Price (INR)",
        "Discrepancy Type",
        "Discrepancy Cost (INR)",
        "Accepted Value (INR)",
        "Evidence SHA-256",
        "Verify URL",
    ])

    supplier_name = grn.supplier.name if grn.supplier else "N/A"
    supplier_gstin = (grn.supplier.gstin or "") if grn.supplier else ""
    po_number = grn.purchase_order.po_number if grn.purchase_order else ""
    invoice_number = grn.invoice.invoice_number if grn.invoice else ""
    received_ist = _to_ist_iso(grn.received_date) or ""
    evidence_sha256 = _resolve_evidence_sha256(grn) or ""

    items = grn.items or []
    if not items:
        writer.writerow([
            grn.grn_number,
            po_number,
            invoice_number,
            supplier_name,
            supplier_gstin,
            received_ist,
            "",
            "",
            0,
            0,
            0,
            0,
            0,
            0,
            0.0,
            "NONE",
            round(float(grn.total_discrepancy_value or 0.0), 2),
            round(float(grn.total_accepted_value or 0.0), 2),
            evidence_sha256,
            verify_url,
        ])
    else:
        for it in items:
            accepted_val = round(float(it.accepted_qty or 0.0) * float(it.unit_price or 0.0), 2)
            writer.writerow([
                grn.grn_number,
                po_number,
                invoice_number,
                supplier_name,
                supplier_gstin,
                received_ist,
                it.item_name,
                it.unit,
                float(it.po_qty or 0.0),
                float(it.invoiced_qty or 0.0),
                float(it.received_qty or 0.0),
                float(it.damaged_qty or 0.0),
                float(it.missing_qty or 0.0),
                float(it.accepted_qty or 0.0),
                round(float(it.unit_price or 0.0), 2),
                it.discrepancy_type or "NONE",
                round(float(it.discrepancy_cost or 0.0), 2),
                accepted_val,
                evidence_sha256,
                verify_url,
            ])

    return output.getvalue()


@export_router.get("/api/grns/{grn_id}/export")
def export_grn(
    grn_id: str,
    request: Request,
    format: str = Query("zoho_json", pattern="^(tally_xml|zoho_json|csv)$"),
    db: Session = Depends(_get_db),
):
    """Export a verified GRN as TallyPrime XML, Zoho/RazorpayX AP JSON, or CSV."""
    grn = (
        db.query(GoodsReceivedNote)
        .options(
            joinedload(GoodsReceivedNote.supplier),
            joinedload(GoodsReceivedNote.purchase_order),
            joinedload(GoodsReceivedNote.invoice),
            joinedload(GoodsReceivedNote.items),
            joinedload(GoodsReceivedNote.evidence_photos),
        )
        .filter(
            or_(
                GoodsReceivedNote.id == grn_id,
                GoodsReceivedNote.grn_number == grn_id,
            )
        )
        .first()
    )
    if not grn:
        raise HTTPException(status_code=404, detail="GRN not found")

    base_url = str(request.base_url).rstrip("/")
    verify_url = f"{base_url}/verify/{grn.id}"
    safe_name = (grn.grn_number or grn.id).replace(" ", "_")

    if format == "tally_xml":
        xml_payload = _build_tally_xml(grn, verify_url)
        return Response(
            content=xml_payload,
            media_type="application/xml",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}_tally.xml"'
            },
        )

    if format == "csv":
        csv_payload = _build_csv(grn, verify_url)
        return Response(
            content=csv_payload,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}_reconciliation.csv"'
            },
        )

    payload = _build_zoho_payload(grn, verify_url)
    return JSONResponse(
        content=payload,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}_zoho_ap.json"'
        },
    )
