"""Deterministic 3-Way Reconciliation and Mathematical Verification.
All financial arithmetic, missing items, damaged items, and debit notes
are calculated strictly with deterministic, non-LLM, exact floating-point/decimal logic.
"""
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any
from enum import Enum

class DiscrepancyType(str, Enum):
    NONE = "NONE"
    SHORTAGE = "SHORTAGE"
    DAMAGE = "DAMAGE"
    EXCESS = "EXCESS"
    SHORTAGE_AND_DAMAGE = "SHORTAGE_AND_DAMAGE"
    PRICE_MISMATCH = "PRICE_MISMATCH"

@dataclass
class ItemReconciliationResult:
    item_name: str
    unit: str
    po_qty: float
    invoiced_qty: float
    received_qty: float
    damaged_qty: float
    missing_qty: float
    accepted_qty: float
    unit_price: float
    invoiced_unit_price: float
    po_total: float
    invoiced_total: float
    accepted_value: float
    shortage_cost: float
    damage_cost: float
    total_discrepancy_cost: float
    discrepancy_type: DiscrepancyType
    remarks: str
    po_variance_qty: float = 0.0
    invoice_overbilled_qty: float = 0.0
    invoice_overbilling_cost: float = 0.0
    ordered_uninvoiced_qty: float = 0.0
    physical_shortage_qty: float = 0.0
    physical_shortage_cost: float = 0.0

@dataclass
class DeliveryReconciliationSummary:
    po_number: str
    invoice_number: Optional[str]
    supplier_name: str
    total_po_value: float
    total_invoiced_value: float
    total_accepted_value: float
    total_shortage_cost: float
    total_damage_cost: float
    total_discrepancy_value: float
    suggested_debit_note_amount: float
    is_clean_delivery: bool
    status: str
    items: List[ItemReconciliationResult] = field(default_factory=list)
    total_invoice_overbilling_cost: float = 0.0
    total_physical_shortage_cost: float = 0.0

def round_currency(val: float) -> float:
    return round(float(val), 2)


def compute_received_quantity(
    container_count: int = 0,
    units_per_container: int = 0,
    loose_units: int = 0,
    direct_received_qty: Optional[float] = None,
) -> Dict[str, Any]:
    """Deterministic compound packaging conversion: (containers * units_per) + loose."""
    c = int(container_count or 0)
    u = int(units_per_container or 0)
    l = int(loose_units or 0)
    if c > 0 and u > 0:
        qty = float((c * u) + l)
        formula = f"{c} × {u}" + (f" + {l}" if l > 0 else "") + f" = {qty:g}"
        return {"received_qty": qty, "formula": formula}
    qty = float(direct_received_qty or 0.0)
    return {"received_qty": qty, "formula": f"{qty:g}"}

def reconcile_line_item(
    item_name: str,
    unit: str,
    po_qty: float,
    invoiced_qty: float,
    received_qty: float,
    damaged_qty: float,
    po_unit_price: float,
    invoiced_unit_price: Optional[float] = None
) -> ItemReconciliationResult:
    """Computes exact quantities and monetary impact deterministically."""
    effective_unit_price = invoiced_unit_price if invoiced_unit_price is not None else po_unit_price
    effective_unit_price = round_currency(effective_unit_price)

    po_qty = float(po_qty)
    invoiced_qty = float(invoiced_qty)
    received_qty = float(received_qty)
    damaged_qty = max(0.0, float(damaged_qty))

    # Separate 3-way variances without double-counting:
    # 1. PO variance: physical received minus PO ordered (negative = short vs PO)
    po_variance_qty = received_qty - po_qty
    # 2. Invoice overbilling: units billed above PO quantity
    invoice_overbilled_qty = max(0.0, invoiced_qty - po_qty) if (po_qty > 0 and invoiced_qty > 0) else 0.0
    # 3. Ordered-but-uninvoiced: units ordered on PO but omitted from supplier invoice
    ordered_uninvoiced_qty = max(0.0, po_qty - invoiced_qty) if (po_qty > 0 and invoiced_qty > 0) else 0.0
    # 4. Physical shortage (invoiced-and-expected-but-not-received):
    #    Uses min(po_qty, invoiced_qty) so invoice overbilling is never mixed into physical shortage.
    expected_deliverable_qty = min(po_qty, invoiced_qty) if (po_qty > 0 and invoiced_qty > 0) else (po_qty if po_qty > 0 else invoiced_qty)
    physical_shortage_qty = max(0.0, expected_deliverable_qty - received_qty)

    # Physical missing quantity is strictly physical_shortage_qty (never includes invoice overbilling)
    missing_qty = physical_shortage_qty
    accepted_qty = max(0.0, received_qty - damaged_qty)

    # Discrepancy classification
    baseline_expected_qty = invoiced_qty if invoiced_qty > 0 else po_qty
    has_shortage = physical_shortage_qty > 0
    has_overbilling = invoice_overbilled_qty > 0
    has_damage = damaged_qty > 0
    is_excess = received_qty > baseline_expected_qty

    if (has_shortage or has_overbilling) and has_damage:
        disc_type = DiscrepancyType.SHORTAGE_AND_DAMAGE
    elif has_shortage or has_overbilling:
        disc_type = DiscrepancyType.SHORTAGE
    elif has_damage:
        disc_type = DiscrepancyType.DAMAGE
    elif is_excess:
        disc_type = DiscrepancyType.EXCESS
    else:
        disc_type = DiscrepancyType.NONE

    # Financial arithmetic
    po_total = round_currency(po_qty * po_unit_price)
    invoiced_total = round_currency(invoiced_qty * effective_unit_price)
    accepted_value = round_currency(accepted_qty * effective_unit_price)

    # Cost of overbilling, physical shortage, and damages (no double-counting)
    invoice_overbilling_cost = round_currency(invoice_overbilled_qty * effective_unit_price)
    physical_shortage_cost = round_currency(physical_shortage_qty * effective_unit_price)
    shortage_cost = physical_shortage_cost
    damage_cost = round_currency(damaged_qty * effective_unit_price)
    total_discrepancy_cost = round_currency(invoice_overbilling_cost + physical_shortage_cost + damage_cost)

    remarks_parts = []
    if invoice_overbilled_qty > 0:
        remarks_parts.append(f"Invoice overbilled by {invoice_overbilled_qty:g} {unit} (₹{invoice_overbilling_cost:,.2f})")
    if ordered_uninvoiced_qty > 0:
        remarks_parts.append(f"Ordered but uninvoiced: {ordered_uninvoiced_qty:g} {unit}")
    if physical_shortage_qty > 0:
        remarks_parts.append(f"Physical shortage of {physical_shortage_qty:g} {unit} (₹{physical_shortage_cost:,.2f})")
    if damaged_qty > 0:
        remarks_parts.append(f"Damaged {damaged_qty:g} {unit} rejected (₹{damage_cost:,.2f})")
    if is_excess:
        excess_qty = received_qty - baseline_expected_qty
        remarks_parts.append(f"Excess of {excess_qty:g} {unit} received")
    if not remarks_parts:
        remarks_parts.append("Fully received in good condition")

    return ItemReconciliationResult(
        item_name=item_name,
        unit=unit,
        po_qty=po_qty,
        invoiced_qty=invoiced_qty,
        received_qty=received_qty,
        damaged_qty=damaged_qty,
        missing_qty=missing_qty,
        accepted_qty=accepted_qty,
        unit_price=po_unit_price,
        invoiced_unit_price=effective_unit_price,
        po_total=po_total,
        invoiced_total=invoiced_total,
        accepted_value=accepted_value,
        shortage_cost=shortage_cost,
        damage_cost=damage_cost,
        total_discrepancy_cost=total_discrepancy_cost,
        discrepancy_type=disc_type,
        remarks="; ".join(remarks_parts),
        po_variance_qty=po_variance_qty,
        invoice_overbilled_qty=invoice_overbilled_qty,
        invoice_overbilling_cost=invoice_overbilling_cost,
        ordered_uninvoiced_qty=ordered_uninvoiced_qty,
        physical_shortage_qty=physical_shortage_qty,
        physical_shortage_cost=physical_shortage_cost,
    )

def reconcile_delivery(
    po_number: str,
    supplier_name: str,
    line_items: List[Dict[str, Any]],
    invoice_number: Optional[str] = None
) -> DeliveryReconciliationSummary:
    """Performs full 3-way reconciliation across all delivery items."""
    results: List[ItemReconciliationResult] = []

    total_po_val = 0.0
    total_inv_val = 0.0
    total_acc_val = 0.0
    total_short_val = 0.0
    total_dam_val = 0.0
    total_disc_val = 0.0
    total_overbill_val = 0.0
    total_phys_short_val = 0.0

    for item in line_items:
        res = reconcile_line_item(
            item_name=item.get("item_name", "Unknown Item"),
            unit=item.get("unit", "units"),
            po_qty=float(item.get("po_qty", 0.0)),
            invoiced_qty=float(item.get("invoiced_qty", item.get("po_qty", 0.0))),
            received_qty=float(item.get("received_qty", 0.0)),
            damaged_qty=float(item.get("damaged_qty", 0.0)),
            po_unit_price=float(item.get("unit_price", 0.0)),
            invoiced_unit_price=float(item.get("invoiced_unit_price", item.get("unit_price", 0.0)))
        )
        results.append(res)
        total_po_val += res.po_total
        total_inv_val += res.invoiced_total
        total_acc_val += res.accepted_value
        total_short_val += res.shortage_cost
        total_dam_val += res.damage_cost
        total_disc_val += res.total_discrepancy_cost
        total_overbill_val += res.invoice_overbilling_cost
        total_phys_short_val += res.physical_shortage_cost

    total_po_val = round_currency(total_po_val)
    total_inv_val = round_currency(total_inv_val)
    total_acc_val = round_currency(total_acc_val)
    total_short_val = round_currency(total_short_val)
    total_dam_val = round_currency(total_dam_val)
    total_disc_val = round_currency(total_disc_val)
    total_overbill_val = round_currency(total_overbill_val)
    total_phys_short_val = round_currency(total_phys_short_val)

    # Debit Note amount is total discrepancy amount to be subtracted from supplier invoice
    suggested_debit_note = total_disc_val
    is_clean = (total_disc_val == 0.0)
    status = "ACCEPTED" if is_clean else "ACCEPTED_WITH_DISCREPANCY"

    return DeliveryReconciliationSummary(
        po_number=po_number,
        invoice_number=invoice_number,
        supplier_name=supplier_name,
        total_po_value=total_po_val,
        total_invoiced_value=total_inv_val,
        total_accepted_value=total_acc_val,
        total_shortage_cost=total_short_val,
        total_damage_cost=total_dam_val,
        total_discrepancy_value=total_disc_val,
        suggested_debit_note_amount=suggested_debit_note,
        is_clean_delivery=is_clean,
        status=status,
        items=results,
        total_invoice_overbilling_cost=total_overbill_val,
        total_physical_shortage_cost=total_phys_short_val,
    )
