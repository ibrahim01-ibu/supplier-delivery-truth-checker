import pytest
from backend.reconciliation import reconcile_line_item, reconcile_delivery, DiscrepancyType
from backend.voice_parser import extract_spoken_quantities, parse_tamil_number, match_supplier_name

def test_tamil_number_parsing():
    assert parse_tamil_number("ஒன்று") == 1
    assert parse_tamil_number("ஐந்து") == 5
    assert parse_tamil_number("பத்து") == 10
    assert parse_tamil_number("இருபது") == 20
    assert parse_tamil_number("நாப்பத்தி அஞ்சு") == 45
    assert parse_tamil_number("ஐம்பத்தி ஐந்து") == 55
    assert parse_tamil_number("நூறு") == 100

def test_spoken_quantities_extraction_tamil():
    # Spoken Tamil: 45 bags arrived, 5 damaged
    t1 = "நாப்பத்தி அஞ்சு மூட்டை வந்தது ஐந்து சேதம்"
    res1 = extract_spoken_quantities(t1)
    assert res1["received_qty"] == 45
    assert res1["damaged_qty"] == 5
    assert res1["unit"] == "bag"

def test_spoken_quantities_extraction_english():
    # Spoken English: 50 bags received, 3 damaged
    t2 = "50 bags received and 3 damaged"
    res2 = extract_spoken_quantities(t2)
    assert res2["received_qty"] == 50
    assert res2["damaged_qty"] == 3
    assert res2["unit"] == "bag"

def test_spoken_quantities_extraction_tanglish():
    # Mixed Tamil-English
    t3 = "40 bag vanthuchu, 2 damage"
    res3 = extract_spoken_quantities(t3)
    assert res3["received_qty"] == 40
    assert res3["damaged_qty"] == 2
    assert res3["unit"] == "bag"

def test_reconcile_clean_delivery():
    res = reconcile_line_item(
        item_name="Basmati Rice",
        unit="bag",
        po_qty=100,
        invoiced_qty=100,
        received_qty=100,
        damaged_qty=0,
        po_unit_price=1200.0
    )
    assert res.missing_qty == 0
    assert res.damaged_qty == 0
    assert res.accepted_qty == 100
    assert res.accepted_value == 120000.0
    assert res.total_discrepancy_cost == 0.0
    assert res.discrepancy_type == DiscrepancyType.NONE

def test_reconcile_with_shortage_and_damage():
    # PO: 50 bags @ ₹2000 = ₹100,000
    # Invoiced: 50 bags @ ₹2000
    # Received: 45 bags (5 missing)
    # Damaged: 5 bags among received
    # Accepted good: 40 bags
    res = reconcile_line_item(
        item_name="Ponni Rice 25kg",
        unit="bag",
        po_qty=50,
        invoiced_qty=50,
        received_qty=45,
        damaged_qty=5,
        po_unit_price=2000.0
    )
    assert res.missing_qty == 5
    assert res.damaged_qty == 5
    assert res.accepted_qty == 40
    assert res.shortage_cost == 10000.0  # 5 * 2000
    assert res.damage_cost == 10000.0    # 5 * 2000
    assert res.total_discrepancy_cost == 20000.0
    assert res.accepted_value == 80000.0 # 40 * 2000
    assert res.discrepancy_type == DiscrepancyType.SHORTAGE_AND_DAMAGE

def test_delivery_level_reconciliation():
    items = [
        {"item_name": "Ponni Rice", "po_qty": 50, "invoiced_qty": 50, "received_qty": 45, "damaged_qty": 5, "unit_price": 2000.0, "unit": "bag"},
        {"item_name": "Toor Dal", "po_qty": 20, "invoiced_qty": 20, "received_qty": 20, "damaged_qty": 0, "unit_price": 1500.0, "unit": "bag"}
    ]
    summary = reconcile_delivery("PO-100", "Sri Murugan Traders", items, "INV-99")
    assert summary.total_po_value == 130000.0
    assert summary.total_accepted_value == 110000.0
    assert summary.total_discrepancy_value == 20000.0
    assert summary.suggested_debit_note_amount == 20000.0
    assert summary.is_clean_delivery is False

def test_supplier_name_matching():
    candidates = ["Sri Murugan Traders", "Raja Provision Store", "Kavitha Agro Foods"]
    assert match_supplier_name("goods from sri murugan", candidates) == "Sri Murugan Traders"
    assert match_supplier_name("முருகன் ஸ்டோர்", ["முருகன் ஸ்டோர்", "அன்னை ஏஜென்சி"]) == "முருகன் ஸ்டோர்"

def test_three_way_reconciliation_overbilling_shortage_damage():
    # PO=100, Invoice=102 (2 overbilled), Received=94 (6 physical shortage vs PO), Damaged=2
    # Accepted good = 92; Total debit note vs invoice = 102 - 92 = 10 units (no double-counting)
    res = reconcile_line_item(
        item_name="Ponni Rice 25kg",
        unit="bag",
        po_qty=100,
        invoiced_qty=102,
        received_qty=94,
        damaged_qty=2,
        po_unit_price=100.0,
        invoiced_unit_price=100.0
    )
    assert res.po_variance_qty == -6.0
    assert res.invoice_overbilled_qty == 2.0
    assert res.invoice_overbilling_cost == 200.0
    assert res.physical_shortage_qty == 6.0
    assert res.physical_shortage_cost == 600.0
    assert res.damaged_qty == 2.0
    assert res.damage_cost == 200.0
    assert res.accepted_qty == 92.0
    assert res.accepted_value == 9200.0
    assert res.invoiced_total == 10200.0
    assert res.total_discrepancy_cost == 1000.0
    assert res.accepted_value + res.total_discrepancy_cost == res.invoiced_total


def test_reconciliation_po50_inv52_rec45_dam5():
    """Exact case from smoke test: PO=50, Invoice=52, Received=45, Damaged=5 @ ₹2,000.
    Must separate invoice overbilling (2) from physical missing vs PO (5), not mix into 7.
    """
    res = reconcile_line_item(
        item_name="Ponni Rice 25kg",
        unit="bag",
        po_qty=50,
        invoiced_qty=52,
        received_qty=45,
        damaged_qty=5,
        po_unit_price=2000.0,
        invoiced_unit_price=2000.0,
    )
    assert res.invoice_overbilled_qty == 2.0
    assert res.ordered_uninvoiced_qty == 0.0
    assert res.physical_shortage_qty == 5.0
    assert res.missing_qty == 5.0
    assert res.damaged_qty == 5.0
    assert res.accepted_qty == 40.0
    assert res.invoice_overbilling_cost == 4000.0
    assert res.physical_shortage_cost == 10000.0
    assert res.damage_cost == 10000.0
    assert res.total_discrepancy_cost == 24000.0
    assert res.accepted_value == 80000.0
    assert res.invoiced_total == 104000.0
    assert res.accepted_value + res.total_discrepancy_cost == res.invoiced_total


def test_reconciliation_ordered_but_uninvoiced():
    """Distinguishes ordered-but-uninvoiced (PO=50, Inv=40 -> 10) from invoiced-but-not-received (40-38=2)."""
    res = reconcile_line_item(
        item_name="Toor Dal 25kg",
        unit="bag",
        po_qty=50,
        invoiced_qty=40,
        received_qty=38,
        damaged_qty=1,
        po_unit_price=1500.0,
        invoiced_unit_price=1500.0,
    )
    assert res.ordered_uninvoiced_qty == 10.0
    assert res.invoice_overbilled_qty == 0.0
    assert res.physical_shortage_qty == 2.0
    assert res.missing_qty == 2.0
    assert res.damaged_qty == 1.0
    assert res.accepted_qty == 37.0
    assert res.accepted_value == 37 * 1500.0
    assert res.total_discrepancy_cost == 3 * 1500.0
    assert res.accepted_value + res.total_discrepancy_cost == res.invoiced_total


def test_grn_html_displays_separate_discrepancy_categories():
    from backend.grn_report import generate_grn_html
    summary = reconcile_delivery(
        po_number="PO-DEMO-1",
        supplier_name="Sri Murugan Traders",
        invoice_number="INV-DEMO-1",
        line_items=[{
            "item_name": "Ponni Rice 25kg",
            "unit": "bag",
            "po_qty": 50,
            "invoiced_qty": 52,
            "received_qty": 45,
            "damaged_qty": 5,
            "unit_price": 2000.0,
            "invoiced_unit_price": 2000.0,
        }],
    )
    html = generate_grn_html("GRN-TEST-1", summary)
    assert "Overbilled" in html
    assert "Invoice Overbilling Deductions" in html
    assert "Physical Shortage Deductions" in html
    assert "Damaged / Rejected Deductions" in html
    assert "4,000.00" in html
    assert "10,000.00" in html
    assert "24,000.00" in html
