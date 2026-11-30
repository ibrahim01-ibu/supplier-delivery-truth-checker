"""Voice-Controlled Receiving State Machine.
Guides the receiving employee through the receiving conversation without requiring manual clicks or typing.
State flow:
IDLE -> SELECT_SUPPLIER -> CONFIRM_ORDER -> RECEIVING_ITEM -> CONFIRM_ITEM -> REVIEW_SUMMARY -> FINALIZE_GRN
"""
import time
from enum import Enum
from typing import Dict, Any, List, Optional
from backend.reconciliation import reconcile_delivery, DeliveryReconciliationSummary
from backend.voice_parser import extract_spoken_quantities, match_supplier_name, AFFIRMATIVE_TERMS, NEGATIVE_TERMS

class SessionState(str, Enum):
    IDLE = "IDLE"
    SELECT_SUPPLIER = "SELECT_SUPPLIER"
    CONFIRM_ORDER = "CONFIRM_ORDER"
    RECEIVING_ITEM = "RECEIVING_ITEM"
    CONFIRM_ITEM = "CONFIRM_ITEM"
    REVIEW_SUMMARY = "REVIEW_SUMMARY"
    COMPLETED = "COMPLETED"

class ReceivingSession:
    def __init__(self, session_id: str, language: str = "en-IN"):
        self.session_id = session_id
        self.language = language  # en-IN, ta-IN
        self.state = SessionState.IDLE
        self.supplier_id: Optional[str] = None
        self.supplier_name: Optional[str] = None
        self.po_id: Optional[str] = None
        self.po_number: Optional[str] = None
        self.invoice_number: Optional[str] = None
        
        # Items list to receive: [{"item_name", "po_qty", "unit", "unit_price", "invoiced_qty"}]
        self.order_items: List[Dict[str, Any]] = []
        self.current_item_index: int = 0
        
        # Recorded receiving progress: {index: {"received_qty", "damaged_qty", "missing_qty"}}
        self.received_records: Dict[int, Dict[str, Any]] = {}
        
        # Pending verification for the currently inspected item
        self.pending_item_verification: Optional[Dict[str, Any]] = None
        
        # Final reconciliation summary
        self.reconciliation_summary: Optional[DeliveryReconciliationSummary] = None
        self.last_turn_timings: Dict[str, float] = {}

    def start_receiving(self) -> Dict[str, Any]:
        self.state = SessionState.SELECT_SUPPLIER
        prompt = (
            "எந்த சப்ளையரிடம் இருந்து சரக்கு வந்திருக்கிறது? அல்லது PO எண்ணைக் கூறுங்கள்."
            if self.language.startswith("ta") else
            "Which supplier is delivering goods? Or speak the Purchase Order number."
        )
        return {
            "state": self.state.value,
            "prompt": prompt,
            "session_id": self.session_id,
            "action": "LISTEN"
        }

    def process_utterance(
        self,
        transcript: str,
        known_suppliers: List[Dict[str, str]],
        active_pos: List[Dict[str, Any]],
        parsed_analysis: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Core state machine transition driven by employee spoken input."""
        self.last_turn_timings = {
            "transcript_parsing_ms": 0.0,
            "supplier_po_matching_ms": 0.0,
            "reconciliation_ms": 0.0,
        }
        raw_text = transcript.strip()
        if parsed_analysis is not None:
            analysis = parsed_analysis
        else:
            t_parse0 = time.perf_counter()
            analysis = extract_spoken_quantities(raw_text)
            self.last_turn_timings["transcript_parsing_ms"] = round((time.perf_counter() - t_parse0) * 1000.0, 3)

        if self.state == SessionState.SELECT_SUPPLIER:
            t_match0 = time.perf_counter()
            # Check for PO number spoken (e.g. "PO-101", "101")
            for po in active_pos:
                po_num = po["po_number"].lower()
                clean_num = po_num.replace("po-", "").replace("po", "").strip()
                if po_num in raw_text.lower() or (clean_num and clean_num in raw_text.lower()):
                    self.po_id = po["id"]
                    self.po_number = po["po_number"]
                    self.supplier_id = po["supplier_id"]
                    self.supplier_name = po["supplier_name"]
                    self.invoice_number = po.get("invoice_number")
                    self.invoice_id = po.get("invoice_id")
                    self.order_items = po["items"]
                    self.current_item_index = 0
                    self.state = SessionState.CONFIRM_ORDER

                    inv_msg = f" (Invoice: {self.invoice_number})" if self.invoice_number else ""
                    prompt = (
                        f"PO {self.po_number} சப்ளையர் {self.supplier_name}{inv_msg} காணப்பட்டது. {len(self.order_items)} பொருட்கள் உள்ளன. சரக்கு சரிபார்ப்பை தொடங்கலாமா?"
                        if self.language.startswith("ta") else
                        f"Found {self.po_number} for {self.supplier_name}{inv_msg} with {len(self.order_items)} items. Shall we start verification?"
                    )
                    self.last_turn_timings["supplier_po_matching_ms"] = round((time.perf_counter() - t_match0) * 1000.0, 3)
                    return {
                        "state": self.state.value,
                        "prompt": prompt,
                        "session": self.to_dict(),
                        "action": "CONFIRM"
                    }

            # Check for Supplier Name spoken
            supp_names = [s["name"] for s in known_suppliers]
            matched = match_supplier_name(raw_text, supp_names)
            if matched:
                # Find supplier obj
                s_obj = next(s for s in known_suppliers if s["name"] == matched)
                self.supplier_id = s_obj["id"]
                self.supplier_name = s_obj["name"]
                
                # Find matching open PO for this supplier
                matching_pos = [p for p in active_pos if p["supplier_id"] == self.supplier_id]
                if matching_pos:
                    po = matching_pos[0]
                    self.po_id = po["id"]
                    self.po_number = po["po_number"]
                    self.order_items = po["items"]
                    self.current_item_index = 0
                    self.state = SessionState.CONFIRM_ORDER
                    prompt = (
                        f"சப்ளையர் {self.supplier_name} க்கான ஆர்டர் {self.po_number} கிடைத்தது. சரிபார்க்கலாமா?"
                        if self.language.startswith("ta") else
                        f"Selected {self.supplier_name}, Order {self.po_number}. Ready to inspect items?"
                    )
                    self.last_turn_timings["supplier_po_matching_ms"] = round((time.perf_counter() - t_match0) * 1000.0, 3)
                    return {
                        "state": self.state.value,
                        "prompt": prompt,
                        "session": self.to_dict(),
                        "action": "CONFIRM"
                    }
                else:
                    prompt = (
                        f"சப்ளையர் {self.supplier_name} க்கு நிலுவையில் உள்ள ஆர்டர்கள் இல்லை."
                        if self.language.startswith("ta") else
                        f"No pending purchase orders found for {self.supplier_name}."
                    )
                    self.last_turn_timings["supplier_po_matching_ms"] = round((time.perf_counter() - t_match0) * 1000.0, 3)
                    return {"state": self.state.value, "prompt": prompt, "session": self.to_dict(), "action": "LISTEN"}

            self.last_turn_timings["supplier_po_matching_ms"] = round((time.perf_counter() - t_match0) * 1000.0, 3)

            prompt = (
                "மன்னிக்கவும், சப்ளையர் பெயர் அல்லது PO எண்ணை தெளிவாக கூறவும்."
                if self.language.startswith("ta") else
                "Could not identify the supplier or PO. Please speak clearly, e.g., 'PO-101' or 'Sri Murugan Traders'."
            )
            return {"state": self.state.value, "prompt": prompt, "session": self.to_dict(), "action": "LISTEN"}

        elif self.state == SessionState.CONFIRM_ORDER:
            if analysis["is_affirmative"]:
                self.state = SessionState.RECEIVING_ITEM
                self.current_item_index = 0
                return self._prompt_current_item()
            elif analysis["is_negative"]:
                self.state = SessionState.SELECT_SUPPLIER
                prompt = "சரி, வேறு சப்ளையர் அல்லது PO எண்ணைக் கூறுங்கள்." if self.language.startswith("ta") else "Okay, speak another supplier or PO number."
                return {"state": self.state.value, "prompt": prompt, "session": self.to_dict(), "action": "LISTEN"}
            else:
                prompt = "தயவுசெய்து 'சரி' (Yes) அல்லது 'இல்லை' (No) என்று கூறவும்." if self.language.startswith("ta") else "Please say 'Yes' to proceed or 'No' to reselect."
                return {"state": self.state.value, "prompt": prompt, "session": self.to_dict(), "action": "CONFIRM"}

        elif self.state == SessionState.RECEIVING_ITEM:
            curr_item = self.order_items[self.current_item_index]
            expected_qty = curr_item["expected_qty"]
            unit = curr_item["unit"]

            if analysis.get("needs_clarification") or analysis["received_qty"] is None:
                reason = analysis.get("clarification_reason")
                if reason == "damaged_exceeds_received":
                    prompt = (
                        f"சேதம் ({analysis['damaged_qty']:g}) பெறப்பட்ட அளவை விட அதிகமாக உள்ளது. சரியான அளவை மீண்டும் கூறவும்."
                        if self.language.startswith("ta") else
                        f"Damaged count ({analysis['damaged_qty']:g}) cannot exceed received count. Please repeat the quantities for {curr_item['item_name']}."
                    )
                elif reason == "missing_received_total_with_damage":
                    prompt = (
                        f"{analysis['damaged_qty']:g} சேதம் பதிவானது. மொத்தம் எத்தனை {curr_item['item_name']} வந்தது என்று கூறவும்."
                        if self.language.startswith("ta") else
                        f"Noted {analysis['damaged_qty']:g} damaged. How many total {curr_item['item_name']} were received?"
                    )
                else:
                    prompt = (
                        f"எத்தனை {curr_item['item_name']} கிடைத்தது என்று தெளிவாக கூறவும். (எதிர்பார்ப்பு: {expected_qty:g} {unit})"
                        if self.language.startswith("ta") else
                        f"Please clearly state the quantity received for {curr_item['item_name']}. Expected is {expected_qty:g} {unit}."
                    )
                return {"state": self.state.value, "prompt": prompt, "session": self.to_dict(), "action": "LISTEN", "needs_clarification": True}

            received = analysis["received_qty"]
            damaged = analysis["damaged_qty"]
            missing = max(0.0, expected_qty - received)
            accepted = max(0.0, received - damaged)

            self.pending_item_verification = {
                "item_name": curr_item["item_name"],
                "received_qty": received,
                "damaged_qty": damaged,
                "missing_qty": missing,
                "accepted_qty": accepted,
                "unit": unit
            }
            self.state = SessionState.CONFIRM_ITEM

            prompt = (
                f"{curr_item['item_name']}: {received:g} பெறப்பட்டது, {damaged:g} சேதம், {missing:g} வரவில்லை. சரியா?"
                if self.language.startswith("ta") else
                f"{curr_item['item_name']}: Received {received:g}, Damaged {damaged:g}, Missing {missing:g}. Is this correct?"
            )
            return {
                "state": self.state.value,
                "prompt": prompt,
                "session": self.to_dict(),
                "pending_item": self.pending_item_verification,
                "action": "CONFIRM"
            }

        elif self.state == SessionState.CONFIRM_ITEM:
            if analysis["is_affirmative"]:
                # Save confirmed record
                self.received_records[self.current_item_index] = self.pending_item_verification
                self.pending_item_verification = None
                self.current_item_index += 1

                # If all items inspected, move to REVIEW_SUMMARY
                if self.current_item_index >= len(self.order_items):
                    self.state = SessionState.REVIEW_SUMMARY
                    return self._generate_reconciliation_summary()
                else:
                    self.state = SessionState.RECEIVING_ITEM
                    return self._prompt_current_item()

            elif analysis["is_negative"] or analysis["received_qty"] is not None or analysis.get("damaged_explicit"):
                # User is correcting the item count directly
                if analysis["received_qty"] is not None:
                    # Direct replacement of received (and damaged if specified, else preserve prior damaged if only received changed)
                    curr_item = self.order_items[self.current_item_index]
                    expected_qty = curr_item["expected_qty"]
                    unit = curr_item["unit"]
                    received = analysis["received_qty"]
                    damaged = analysis["damaged_qty"] if analysis.get("damaged_explicit") else (
                        self.pending_item_verification["damaged_qty"] if self.pending_item_verification else 0.0
                    )
                    missing = max(0.0, expected_qty - received)
                    accepted = max(0.0, received - damaged)
                    self.pending_item_verification = {
                        "item_name": curr_item["item_name"],
                        "received_qty": received,
                        "damaged_qty": damaged,
                        "missing_qty": missing,
                        "accepted_qty": accepted,
                        "unit": unit,
                    }
                    prompt = (
                        f"திருத்தப்பட்டது — {curr_item['item_name']}: {received:g} பெறப்பட்டது, {damaged:g} சேதம், {missing:g} வரவில்லை. சரியா?"
                        if self.language.startswith("ta") else
                        f"Updated {curr_item['item_name']}: Received {received:g}, Damaged {damaged:g}, Missing {missing:g}. Is this correct?"
                    )
                    return {
                        "state": self.state.value,
                        "prompt": prompt,
                        "session": self.to_dict(),
                        "pending_item": self.pending_item_verification,
                        "action": "CONFIRM",
                    }
                elif analysis.get("damaged_explicit") and self.pending_item_verification:
                    # Damage-only contextual correction e.g. "5 damage illa, 3 damage"
                    curr_item = self.order_items[self.current_item_index]
                    expected_qty = curr_item["expected_qty"]
                    unit = curr_item["unit"]
                    received = self.pending_item_verification["received_qty"]
                    damaged = analysis["damaged_qty"]
                    if damaged > received:
                        prompt = (
                            f"சேதம் ({damaged:g}) பெறப்பட்ட அளவை ({received:g}) விட அதிகமாக உள்ளது. சரியான அளவை மீண்டும் கூறவும்."
                            if self.language.startswith("ta") else
                            f"Damaged ({damaged:g}) cannot exceed received ({received:g}). Please repeat."
                        )
                        return {"state": self.state.value, "prompt": prompt, "session": self.to_dict(), "action": "CONFIRM", "needs_clarification": True}
                    missing = max(0.0, expected_qty - received)
                    accepted = max(0.0, received - damaged)
                    self.pending_item_verification["damaged_qty"] = damaged
                    self.pending_item_verification["accepted_qty"] = accepted
                    prompt = (
                        f"திருத்தப்பட்டது — {curr_item['item_name']}: {received:g} பெறப்பட்டது, {damaged:g} சேதம், {missing:g} வரவில்லை. சரியா?"
                        if self.language.startswith("ta") else
                        f"Updated {curr_item['item_name']}: Received {received:g}, Damaged {damaged:g}, Missing {missing:g}. Is this correct?"
                    )
                    return {
                        "state": self.state.value,
                        "prompt": prompt,
                        "session": self.to_dict(),
                        "pending_item": self.pending_item_verification,
                        "action": "CONFIRM",
                    }
                else:
                    # Ask to repeat count
                    self.state = SessionState.RECEIVING_ITEM
                    curr_item = self.order_items[self.current_item_index]
                    prompt = (
                        f"சரி, {curr_item['item_name']} பெறப்பட்ட சரியான எண்ணிக்கையைக் கூறுங்கள்."
                        if self.language.startswith("ta") else
                        f"Understood. Speak the corrected received and damaged count for {curr_item['item_name']}."
                    )
                    return {"state": self.state.value, "prompt": prompt, "session": self.to_dict(), "action": "LISTEN"}

        elif self.state == SessionState.REVIEW_SUMMARY:
            if analysis["is_affirmative"]:
                self.state = SessionState.COMPLETED
                prompt = (
                    f"சரக்கு அறிக்கை (GRN) உறுதி செய்யப்பட்டது. டெபிட் நோட் அறிக்கை தயாராக உள்ளது."
                    if self.language.startswith("ta") else
                    f"GRN confirmed and saved. Supplier Discrepancy Debit Note generated."
                )
                return {
                    "state": self.state.value,
                    "prompt": prompt,
                    "session": self.to_dict(),
                    "action": "COMPLETED"
                }
            elif analysis["is_negative"]:
                # Back to inspect first item
                self.current_item_index = 0
                self.state = SessionState.RECEIVING_ITEM
                prompt = (
                    "சரிபார்ப்பை மீண்டும் முதலிலிருந்து தொடங்குகிறோம்."
                    if self.language.startswith("ta") else
                    "Restarting item verification from item 1."
                )
                res = self._prompt_current_item()
                res["prompt"] = f"{prompt} {res['prompt']}"
                return res

        return {
            "state": self.state.value,
            "prompt": "தயவுசெய்து மீண்டும் கூறவும்." if self.language.startswith("ta") else "Please speak again.",
            "session": self.to_dict(),
            "action": "LISTEN"
        }

    def _prompt_current_item(self) -> Dict[str, Any]:
        curr = self.order_items[self.current_item_index]
        idx_str = f"பொருள் {self.current_item_index + 1}/{len(self.order_items)}" if self.language.startswith("ta") else f"Item {self.current_item_index + 1} of {len(self.order_items)}"
        prompt = (
            f"{idx_str}: {curr['item_name']} - எதிர்பார்த்த அளவு {curr['expected_qty']:g} {curr['unit']}. எவ்வளவு பெறப்பட்டது?"
            if self.language.startswith("ta") else
            f"{idx_str}: {curr['item_name']} - Expected {curr['expected_qty']:g} {curr['unit']}. How many received?"
        )
        return {
            "state": self.state.value,
            "prompt": prompt,
            "session": self.to_dict(),
            "action": "LISTEN",
            "current_item": curr
        }

    def _generate_reconciliation_summary(self) -> Dict[str, Any]:
        line_items_data = []
        for idx, item in enumerate(self.order_items):
            rec = self.received_records.get(idx, {})
            line_items_data.append({
                "item_name": item["item_name"],
                "unit": item["unit"],
                "po_qty": item["expected_qty"],
                "invoiced_qty": item.get("invoiced_qty", item["expected_qty"]),
                "received_qty": rec.get("received_qty", 0.0),
                "damaged_qty": rec.get("damaged_qty", 0.0),
                "unit_price": item["unit_price"],
                "invoiced_unit_price": item.get("invoiced_unit_price", item["unit_price"])
            })

        t_rec0 = time.perf_counter()
        self.reconciliation_summary = reconcile_delivery(
            po_number=self.po_number or "PO-UNKNOWN",
            supplier_name=self.supplier_name or "Unknown Supplier",
            line_items=line_items_data,
            invoice_number=self.invoice_number
        )
        self.last_turn_timings["reconciliation_ms"] = round((time.perf_counter() - t_rec0) * 1000.0, 3)

        disc_val = self.reconciliation_summary.total_discrepancy_value
        if disc_val > 0:
            prompt = (
                f"சரிபார்ப்பு முடிந்தது. சேதம் மற்றும் விடுபட்ட மொத்த இழப்பு ₹{disc_val:,.2f}. GRN அறிக்கையை உறுதி செய்கிறீர்களா?"
                if self.language.startswith("ta") else
                f"Inspection complete. Total discrepancy is ₹{disc_val:,.2f}. Do you confirm GRN creation?"
            )
        else:
            prompt = (
                "அனைத்து பொருட்களும் சரியாக வந்துள்ளன. எந்த முரண்பாடும் இல்லை. GRN அறிக்கையை உறுதி செய்கிறீர்களா?"
                if self.language.startswith("ta") else
                "All items received clean with zero discrepancies. Do you confirm GRN creation?"
            )

        return {
            "state": self.state.value,
            "prompt": prompt,
            "session": self.to_dict(),
            "action": "CONFIRM",
            "summary": self.reconciliation_summary
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "state": self.state.value,
            "language": self.language,
            "supplier_id": self.supplier_id,
            "supplier_name": self.supplier_name,
            "po_id": self.po_id,
            "po_number": self.po_number,
            "current_item_index": self.current_item_index,
            "total_items": len(self.order_items),
            "order_items": self.order_items,
            "received_records": self.received_records,
            "pending_item": self.pending_item_verification
        }
