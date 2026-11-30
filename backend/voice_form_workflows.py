"""Modular Conversational Workflows for Supplier, Purchase Order, and Invoice Creation.

Each workflow maintains explicit state transitions, validates against live SQLite
records, supports quantity/price/item corrections, and requires explicit user
confirmation before persisting to the database.
"""
import re
import uuid
from typing import Any, Dict, List, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.database import (
    Supplier,
    PurchaseOrder,
    POItem,
    SupplierInvoice,
    InvoiceItem,
)
from backend.reconciliation import round_currency
from backend.voice_parser import match_supplier_name, normalize_utterance
from backend.voice_form_entities import (
    extract_correction,
    extract_gstin,
    extract_invoice_number,
    extract_line_item,
    extract_phone_number,
    extract_po_number,
    is_cancellation,
    is_confirmation,
    is_done_adding,
    is_skip,
)


def _format_inr(amount: float) -> str:
    return f"{round_currency(amount):,.2f}"


def _find_supplier_ci(db: Session, name: str) -> Optional[Supplier]:
    clean = (name or "").strip().lower()
    if not clean:
        return None
    return db.query(Supplier).filter(func.lower(Supplier.name) == clean).first()


def _extract_supplier_name_text(raw: str, known_suppliers: List[str]) -> str:
    cleaned = re.sub(
        r"^(?:supplier\s+name\s+(?:is\s+)?|supplier\s+(?:is\s+)?|from\s+|name\s+is\s+)",
        "",
        (raw or "").strip(),
        flags=re.IGNORECASE,
    ).strip(" .,")
    matched = match_supplier_name(cleaned, known_suppliers)
    return matched or cleaned


def _apply_item_correction_or_done(
    transcript: str,
    items: List[Dict[str, Any]],
    build_readback_fn,
) -> Optional[Dict[str, Any]]:
    """Shared handler for AWAITING_MORE_ITEMS / AWAITING_CONFIRMATION edits."""
    corr = extract_correction(transcript, items)
    if corr:
        act = corr["action"]
        if act in ("ambiguous", "missing", "clarify", "invalid"):
            return {"handled": True, "next_state": None, "prompt": corr["message"]}
        idx = corr["index"]
        if act == "remove":
            removed = items.pop(idx)
            if not items:
                return {
                    "handled": True,
                    "next_state": "AWAITING_ITEM",
                    "prompt": f"Removed {removed['item_name']}. What item should I add?",
                }
            return {
                "handled": True,
                "next_state": None,
                "prompt": f"Removed {removed['item_name']}. {build_readback_fn()}",
            }
        if act == "update_qty":
            items[idx]["qty"] = corr["value"]
            return {
                "handled": True,
                "next_state": None,
                "prompt": f"Updated {items[idx]['item_name']} quantity to {corr['value']:g}. {build_readback_fn()}",
            }
        if act == "update_price":
            items[idx]["unit_price"] = corr["value"]
            return {
                "handled": True,
                "next_state": None,
                "prompt": f"Updated {items[idx]['item_name']} unit price to {corr['value']:g} rupees. {build_readback_fn()}",
            }
    return None


class SupplierCreationWorkflow:
    """Conversational state machine for creating a Supplier."""

    workflow_type = "supplier"

    def __init__(self, session_id: str, language: str = "en-IN"):
        self.session_id = session_id
        self.language = language
        self.state = "IDLE"
        self.supplier_name: Optional[str] = None
        self.contact_phone: Optional[str] = None
        self.gstin: Optional[str] = None
        self.saved_record: Optional[Dict[str, Any]] = None

    def start(self) -> Dict[str, Any]:
        self.state = "AWAITING_SUPPLIER_NAME"
        return self._resp("Tell me the supplier name.")

    def to_form_data(self) -> Dict[str, Any]:
        return {
            "name": self.supplier_name or "",
            "contact_phone": self.contact_phone or "",
            "gstin": self.gstin or "",
        }

    def _readback(self) -> str:
        phone_str = self.contact_phone or "not provided"
        gstin_str = self.gstin or "not provided"
        return (
            f"Supplier {self.supplier_name}, phone {phone_str}, GSTIN {gstin_str}. Shall I save it?"
        )

    def _resp(self, prompt: str, action: str = "LISTEN") -> Dict[str, Any]:
        return {
            "workflow_session_id": self.session_id,
            "workflow_type": self.workflow_type,
            "state": self.state,
            "prompt": prompt,
            "action": action,
            "form_data": self.to_form_data(),
            "saved_record": self.saved_record,
        }

    def process_utterance(self, transcript: str, db: Session) -> Dict[str, Any]:
        if self.state in ("COMPLETED", "CANCELLED"):
            return self._resp("Supplier workflow is already finished.", action=self.state)

        raw = (transcript or "").strip()
        if not raw:
            return self._resp("I didn't catch that. Please speak again.")

        if is_cancellation(raw):
            self.state = "CANCELLED"
            return self._resp("Supplier creation cancelled.", action="CANCELLED")

        if self.state == "AWAITING_SUPPLIER_NAME":
            known = [s.name for s in db.query(Supplier).all()]
            name = _extract_supplier_name_text(raw, known)
            if not name:
                return self._resp("Please tell me the supplier name.")
            existing = _find_supplier_ci(db, name)
            if existing:
                return self._resp(f"Supplier {existing.name} already exists. Please speak a different supplier name.")
            self.supplier_name = name
            self.state = "AWAITING_PHONE"
            return self._resp("What is the phone number? You can also say skip.")

        if self.state == "AWAITING_PHONE":
            if is_skip(raw):
                self.contact_phone = None
            else:
                phone = extract_phone_number(raw)
                if not phone:
                    return self._resp("Please provide a valid phone number, or say skip.")
                self.contact_phone = phone
            self.state = "AWAITING_GSTIN"
            return self._resp("What is the GSTIN? Or say skip.")

        if self.state == "AWAITING_GSTIN":
            if is_skip(raw):
                self.gstin = None
            else:
                gstin = extract_gstin(raw)
                if not gstin:
                    return self._resp("Please provide a valid GSTIN, or say skip.")
                self.gstin = gstin
            self.state = "AWAITING_CONFIRMATION"
            return self._resp(self._readback(), action="CONFIRM")

        if self.state == "AWAITING_CONFIRMATION":
            if is_confirmation(raw):
                clean_name = (self.supplier_name or "").strip()
                if not clean_name:
                    self.state = "AWAITING_SUPPLIER_NAME"
                    return self._resp("Supplier name is required. Tell me the supplier name.")
                existing = _find_supplier_ci(db, clean_name)
                if existing:
                    self.state = "COMPLETED"
                    self.saved_record = {"id": existing.id, "name": existing.name}
                    return self._resp(f"Supplier {existing.name} already exists.", action="COMPLETED")
                supp = Supplier(
                    id=str(uuid.uuid4()),
                    name=clean_name,
                    contact_phone=self.contact_phone,
                    gstin=self.gstin,
                )
                db.add(supp)
                db.commit()
                db.refresh(supp)
                self.saved_record = {"id": supp.id, "name": supp.name}
                self.state = "COMPLETED"
                return self._resp(f"Supplier {supp.name} saved successfully.", action="COMPLETED")
            return self._resp(f"Please say confirm to save, or cancel. {self._readback()}", action="CONFIRM")

        return self._resp("Please continue.")


class _BaseOrderWorkflow:
    """Shared line-item collection, correction, and readback logic for PO & Invoice."""

    def __init__(self, session_id: str, language: str = "en-IN"):
        self.session_id = session_id
        self.language = language
        self.state = "IDLE"
        self.po_number: Optional[str] = None
        self.supplier_name: Optional[str] = None
        self.items: List[Dict[str, Any]] = []
        self.pending_item: Optional[Dict[str, Any]] = None
        self.saved_record: Optional[Dict[str, Any]] = None

    def _total_amount(self) -> float:
        return round_currency(sum(it["qty"] * it["unit_price"] for it in self.items))

    def _items_summary_text(self) -> str:
        parts = [f"{it['qty']:g} {it['unit']} of {it['item_name']}" for it in self.items]
        return " and ".join(parts)

    def _handle_item_step(self, raw: str, readback_fn) -> str:
        """Advance AWAITING_ITEM / AWAITING_QUANTITY / AWAITING_UNIT_PRICE."""
        if self.state == "AWAITING_ITEM":
            extracted = extract_line_item(raw)
            if not extracted["item_name"]:
                return "Please tell me the item name, quantity, and price."
            self.pending_item = {
                "item_name": extracted["item_name"],
                "qty": extracted["qty"],
                "unit": extracted["unit"] or "piece",
                "unit_price": extracted["unit_price"],
            }
            if self.pending_item["qty"] is None or self.pending_item["qty"] <= 0:
                self.state = "AWAITING_QUANTITY"
                return f"How many units of {self.pending_item['item_name']}?"
            if self.pending_item["unit_price"] is None or self.pending_item["unit_price"] < 0:
                self.state = "AWAITING_UNIT_PRICE"
                return f"What is the unit price per {self.pending_item['unit']} for {self.pending_item['item_name']}?"
            self.items.append(self.pending_item)
            self.pending_item = None
            self.state = "AWAITING_MORE_ITEMS"
            return "Do you want to add another item? You can add one, make a correction, or say done."

        if self.state == "AWAITING_QUANTITY":
            norm = normalize_utterance(raw)
            m = re.search(r"(\d+(?:\.\d+)?)", norm)
            if not m or float(m.group(1)) <= 0:
                return "Please say a valid quantity greater than zero."
            self.pending_item["qty"] = float(m.group(1))
            extracted = extract_line_item(raw)
            if extracted.get("unit") and extracted["unit"] != "piece":
                self.pending_item["unit"] = extracted["unit"]
            if self.pending_item["unit_price"] is None:
                self.state = "AWAITING_UNIT_PRICE"
                return f"What is the unit price per {self.pending_item['unit']} for {self.pending_item['item_name']}?"
            self.items.append(self.pending_item)
            self.pending_item = None
            self.state = "AWAITING_MORE_ITEMS"
            return "Do you want to add another item? Or say done to review."

        if self.state == "AWAITING_UNIT_PRICE":
            norm = normalize_utterance(raw)
            m = re.search(r"(\d+(?:\.\d+)?)", norm)
            if not m or float(m.group(1)) < 0:
                return "Please say a valid unit price."
            self.pending_item["unit_price"] = float(m.group(1))
            self.items.append(self.pending_item)
            self.pending_item = None
            self.state = "AWAITING_MORE_ITEMS"
            return "Do you want to add another item? Or say done to review."

        return readback_fn()


class PurchaseOrderWorkflow(_BaseOrderWorkflow):
    """Conversational state machine for creating a Purchase Order."""

    workflow_type = "po"

    def start(self) -> Dict[str, Any]:
        self.state = "AWAITING_PO_NUMBER"
        return self._resp("What is the purchase order number?")

    def to_form_data(self) -> Dict[str, Any]:
        return {
            "po_number": self.po_number or "",
            "supplier_name": self.supplier_name or "",
            "items": [
                {
                    "item_name": it["item_name"],
                    "expected_qty": it["qty"],
                    "unit": it["unit"],
                    "unit_price": it["unit_price"],
                }
                for it in self.items
            ],
            "total_amount": self._total_amount(),
        }

    def _readback(self) -> str:
        return (
            f"Your purchase order {self.po_number} for {self.supplier_name} contains "
            f"{self._items_summary_text()}. Total value is {_format_inr(self._total_amount())} rupees. "
            f"Shall I save it?"
        )

    def _resp(self, prompt: str, action: str = "LISTEN") -> Dict[str, Any]:
        return {
            "workflow_session_id": self.session_id,
            "workflow_type": self.workflow_type,
            "state": self.state,
            "prompt": prompt,
            "action": action,
            "form_data": self.to_form_data(),
            "saved_record": self.saved_record,
        }

    def process_utterance(self, transcript: str, db: Session) -> Dict[str, Any]:
        if self.state in ("COMPLETED", "CANCELLED"):
            return self._resp("Purchase order workflow is finished.", action=self.state)

        raw = (transcript or "").strip()
        if not raw:
            return self._resp("I didn't catch that. Please speak again.")

        if is_cancellation(raw):
            self.state = "CANCELLED"
            return self._resp("Purchase order creation cancelled.", action="CANCELLED")

        if self.state == "AWAITING_PO_NUMBER":
            po_num = extract_po_number(raw)
            if not po_num:
                return self._resp("Please tell me the purchase order number, for example PO 105.")
            existing = db.query(PurchaseOrder).filter(PurchaseOrder.po_number == po_num).first()
            if existing:
                return self._resp(f"Purchase Order {po_num} already exists. Please speak a new PO number.")
            self.po_number = po_num
            self.state = "AWAITING_SUPPLIER"
            return self._resp("Which supplier?")

        if self.state == "AWAITING_SUPPLIER":
            known = [s.name for s in db.query(Supplier).all()]
            supp = _extract_supplier_name_text(raw, known)
            if not supp:
                return self._resp("Please tell me the supplier name.")
            existing_supp = _find_supplier_ci(db, supp)
            self.supplier_name = existing_supp.name if existing_supp else supp
            self.state = "AWAITING_ITEM"
            return self._resp("What item should I add? Include quantity, unit, and unit price.")

        if self.state in ("AWAITING_ITEM", "AWAITING_QUANTITY", "AWAITING_UNIT_PRICE"):
            prompt = self._handle_item_step(raw, self._readback)
            return self._resp(prompt)

        if self.state == "AWAITING_MORE_ITEMS":
            edit_res = _apply_item_correction_or_done(raw, self.items, self._readback)
            if edit_res:
                if edit_res["next_state"]:
                    self.state = edit_res["next_state"]
                return self._resp(edit_res["prompt"])
            if is_done_adding(raw) or is_confirmation(raw):
                if not self.items:
                    self.state = "AWAITING_ITEM"
                    return self._resp("Please add at least one item first.")
                self.state = "AWAITING_CONFIRMATION"
                return self._resp(self._readback(), action="CONFIRM")
            # Try parsing another item directly
            self.state = "AWAITING_ITEM"
            prompt = self._handle_item_step(raw, self._readback)
            return self._resp(prompt)

        if self.state == "AWAITING_CONFIRMATION":
            edit_res = _apply_item_correction_or_done(raw, self.items, self._readback)
            if edit_res:
                if edit_res["next_state"]:
                    self.state = edit_res["next_state"]
                return self._resp(edit_res["prompt"], action="CONFIRM" if self.state == "AWAITING_CONFIRMATION" else "LISTEN")
            if is_confirmation(raw):
                return self._save_po(db)
            return self._resp(f"Say confirm to save, cancel to discard, or speak a correction. {self._readback()}", action="CONFIRM")

        return self._resp("Please continue.")

    def _save_po(self, db: Session) -> Dict[str, Any]:
        if not self.po_number or not self.supplier_name or not self.items:
            self.state = "AWAITING_CONFIRMATION"
            return self._resp("Missing PO number, supplier, or items. Cannot save.")

        existing = db.query(PurchaseOrder).filter(PurchaseOrder.po_number == self.po_number).first()
        if existing:
            self.state = "AWAITING_PO_NUMBER"
            return self._resp(f"Purchase Order {self.po_number} already exists. Speak another PO number.")

        supp = _find_supplier_ci(db, self.supplier_name)
        if not supp:
            supp = Supplier(id=str(uuid.uuid4()), name=self.supplier_name)
            db.add(supp)
            db.commit()
            db.refresh(supp)

        po_id = str(uuid.uuid4())
        total_amt = 0.0
        po_items = []
        for it in self.items:
            line_total = round_currency(it["qty"] * it["unit_price"])
            total_amt += line_total
            po_items.append(
                POItem(
                    id=str(uuid.uuid4()),
                    po_id=po_id,
                    item_name=it["item_name"],
                    expected_qty=float(it["qty"]),
                    unit=it["unit"],
                    unit_price=float(it["unit_price"]),
                    total_price=line_total,
                )
            )

        po = PurchaseOrder(
            id=po_id,
            po_number=self.po_number,
            supplier_id=supp.id,
            total_expected_amount=round_currency(total_amt),
            status="PENDING",
            items=po_items,
        )
        db.add(po)
        db.commit()
        db.refresh(po)
        self.saved_record = {
            "id": po.id,
            "po_number": po.po_number,
            "supplier_name": supp.name,
            "total_expected_amount": po.total_expected_amount,
        }
        self.state = "COMPLETED"
        return self._resp(
            f"Purchase Order {po.po_number} for {supp.name} saved. Total value is {_format_inr(po.total_expected_amount)} rupees.",
            action="COMPLETED",
        )


class InvoiceCreationWorkflow(_BaseOrderWorkflow):
    """Conversational state machine for registering a Supplier Invoice."""

    workflow_type = "invoice"

    def __init__(self, session_id: str, language: str = "en-IN"):
        super().__init__(session_id, language)
        self.invoice_number: Optional[str] = None
        self._matched_po: Optional[PurchaseOrder] = None

    def start(self) -> Dict[str, Any]:
        self.state = "AWAITING_INVOICE_NUMBER"
        return self._resp("What is the invoice number?")

    def to_form_data(self) -> Dict[str, Any]:
        return {
            "invoice_number": self.invoice_number or "",
            "po_number": self.po_number or "",
            "supplier_name": self.supplier_name or "",
            "items": [
                {
                    "item_name": it["item_name"],
                    "invoiced_qty": it["qty"],
                    "unit": it["unit"],
                    "unit_price": it["unit_price"],
                }
                for it in self.items
            ],
            "billed_amount": self._total_amount(),
        }

    def _readback(self) -> str:
        return (
            f"Invoice {self.invoice_number} linked to {self.po_number} for {self.supplier_name} has "
            f"{self._items_summary_text()}. Total billed amount is {_format_inr(self._total_amount())} rupees. "
            f"Shall I save it?"
        )

    def _resp(self, prompt: str, action: str = "LISTEN") -> Dict[str, Any]:
        return {
            "workflow_session_id": self.session_id,
            "workflow_type": self.workflow_type,
            "state": self.state,
            "prompt": prompt,
            "action": action,
            "form_data": self.to_form_data(),
            "saved_record": self.saved_record,
        }

    def process_utterance(self, transcript: str, db: Session) -> Dict[str, Any]:
        if self.state in ("COMPLETED", "CANCELLED"):
            return self._resp("Invoice workflow is finished.", action=self.state)

        raw = (transcript or "").strip()
        if not raw:
            return self._resp("I didn't catch that. Please speak again.")

        if is_cancellation(raw):
            self.state = "CANCELLED"
            return self._resp("Invoice registration cancelled.", action="CANCELLED")

        if self.state == "AWAITING_INVOICE_NUMBER":
            inv_num = extract_invoice_number(raw)
            if not inv_num:
                return self._resp("Please tell me the invoice number, for example INV 205.")
            existing = db.query(SupplierInvoice).filter(SupplierInvoice.invoice_number == inv_num).first()
            if existing:
                return self._resp(f"Invoice {inv_num} already exists. Please speak a new invoice number.")
            self.invoice_number = inv_num
            self.state = "AWAITING_PO_NUMBER"
            return self._resp("Which purchase order is this invoice for?")

        if self.state == "AWAITING_PO_NUMBER":
            po_num = extract_po_number(raw)
            if not po_num:
                return self._resp("Please tell me the purchase order number.")
            po = db.query(PurchaseOrder).filter(PurchaseOrder.po_number == po_num).first()
            if not po:
                return self._resp(f"Purchase Order {po_num} was not found. Please speak an existing purchase order number.")
            self.po_number = po.po_number
            self._matched_po = po
            self.state = "AWAITING_SUPPLIER"
            return self._resp("What is the supplier name?")

        if self.state == "AWAITING_SUPPLIER":
            import difflib
            cleaned_supp = re.sub(
                r"^(?:supplier\s+name\s+(?:is\s+)?|supplier\s+(?:is\s+)?|from\s+|name\s+is\s+)",
                "",
                raw,
                flags=re.IGNORECASE,
            ).strip(" .,")
            if not cleaned_supp:
                return self._resp("Please tell me the supplier name.")
            po = db.query(PurchaseOrder).filter(PurchaseOrder.po_number == self.po_number).first()
            po_supp_name = po.supplier.name if (po and po.supplier) else ""
            if po_supp_name:
                ratio = difflib.SequenceMatcher(None, cleaned_supp.lower(), po_supp_name.lower()).ratio()
                if cleaned_supp.lower() not in po_supp_name.lower() and po_supp_name.lower() not in cleaned_supp.lower() and ratio < 0.72:
                    return self._resp(
                        f"Supplier mismatch: {self.po_number} belongs to {po_supp_name}, not {cleaned_supp}. "
                        f"Please confirm {po_supp_name} or say cancel."
                    )
            self.supplier_name = po_supp_name or cleaned_supp
            self.state = "AWAITING_ITEM"
            return self._resp("Tell me the invoiced items, with quantity, unit, and billed price.")

        if self.state in ("AWAITING_ITEM", "AWAITING_QUANTITY", "AWAITING_UNIT_PRICE"):
            prompt = self._handle_item_step(raw, self._readback)
            return self._resp(prompt)

        if self.state == "AWAITING_MORE_ITEMS":
            edit_res = _apply_item_correction_or_done(raw, self.items, self._readback)
            if edit_res:
                if edit_res["next_state"]:
                    self.state = edit_res["next_state"]
                return self._resp(edit_res["prompt"])
            if is_done_adding(raw) or is_confirmation(raw):
                if not self.items:
                    self.state = "AWAITING_ITEM"
                    return self._resp("Please add at least one invoiced item first.")
                self.state = "AWAITING_CONFIRMATION"
                return self._resp(self._readback(), action="CONFIRM")
            self.state = "AWAITING_ITEM"
            prompt = self._handle_item_step(raw, self._readback)
            return self._resp(prompt)

        if self.state == "AWAITING_CONFIRMATION":
            edit_res = _apply_item_correction_or_done(raw, self.items, self._readback)
            if edit_res:
                if edit_res["next_state"]:
                    self.state = edit_res["next_state"]
                return self._resp(edit_res["prompt"], action="CONFIRM" if self.state == "AWAITING_CONFIRMATION" else "LISTEN")
            if is_confirmation(raw):
                return self._save_invoice(db)
            return self._resp(f"Say confirm to save, cancel to discard, or speak a correction. {self._readback()}", action="CONFIRM")

        return self._resp("Please continue.")

    def _save_invoice(self, db: Session) -> Dict[str, Any]:
        if not self.invoice_number or not self.po_number or not self.items:
            self.state = "AWAITING_CONFIRMATION"
            return self._resp("Missing invoice number, PO number, or items.")

        existing = db.query(SupplierInvoice).filter(SupplierInvoice.invoice_number == self.invoice_number).first()
        if existing:
            self.state = "AWAITING_INVOICE_NUMBER"
            return self._resp(f"Invoice {self.invoice_number} already exists. Speak another invoice number.")

        po = db.query(PurchaseOrder).filter(PurchaseOrder.po_number == self.po_number).first()
        if not po:
            self.state = "AWAITING_PO_NUMBER"
            return self._resp(f"Purchase Order {self.po_number} not found. Speak an existing PO number.")

        inv_id = str(uuid.uuid4())
        total_billed = 0.0
        inv_items = []
        for it in self.items:
            line_total = round_currency(it["qty"] * it["unit_price"])
            total_billed += line_total
            inv_items.append(
                InvoiceItem(
                    id=str(uuid.uuid4()),
                    invoice_id=inv_id,
                    item_name=it["item_name"],
                    invoiced_qty=float(it["qty"]),
                    unit=it["unit"],
                    unit_price=float(it["unit_price"]),
                    total_price=line_total,
                )
            )

        inv = SupplierInvoice(
            id=inv_id,
            invoice_number=self.invoice_number,
            po_id=po.id,
            supplier_id=po.supplier_id,
            billed_amount=round_currency(total_billed),
            items=inv_items,
        )
        db.add(inv)
        db.commit()
        db.refresh(inv)
        self.saved_record = {
            "id": inv.id,
            "invoice_number": inv.invoice_number,
            "po_number": po.po_number,
            "billed_amount": inv.billed_amount,
        }
        self.state = "COMPLETED"
        return self._resp(
            f"Invoice {inv.invoice_number} for {po.po_number} saved. Billed amount is {_format_inr(inv.billed_amount)} rupees.",
            action="COMPLETED",
        )


ACTIVE_FORM_WORKFLOWS: Dict[str, Any] = {}
