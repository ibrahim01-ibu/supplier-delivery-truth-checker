"""Goods Received Note (GRN) and Commercial Discrepancy Memo Report Generator.
Generates printable, auditable, high-contrast HTML & JSON reports for warehouse accountability.
"""
from datetime import datetime
from typing import Dict, Any, List
from backend.reconciliation import DeliveryReconciliationSummary

def generate_grn_html(
    grn_number: str,
    summary: DeliveryReconciliationSummary,
    receiver_name: str = "Receiving Officer",
    received_date: str = None
) -> str:
    """Produces clean, print-friendly, responsive HTML document for the GRN and Discrepancy Report."""
    if not received_date:
        received_date = datetime.now().strftime("%d-%b-%Y %I:%M %p")

    status_badge_class = "badge-success" if summary.is_clean_delivery else "badge-danger"
    status_text = "CLEAN DELIVERY - ACCEPTED" if summary.is_clean_delivery else "DISCREPANCY RECORDED - COMMERCIAL DISCREPANCY MEMO"

    items_rows = []
    for idx, item in enumerate(summary.items, 1):
        disc_class = "item-row-clean" if item.discrepancy_type.value == "NONE" else "item-row-warning"
        items_rows.append(f"""
        <tr class="{disc_class}">
            <td style="text-align: center;">{idx}</td>
            <td><strong>{item.item_name}</strong></td>
            <td style="text-align: right;">{item.po_qty:g} {item.unit}</td>
            <td style="text-align: right;">{item.invoiced_qty:g} {item.unit}</td>
            <td style="text-align: right;">{item.received_qty:g} {item.unit}</td>
            <td style="text-align: right; color: #9333ea; font-weight: bold;">{item.invoice_overbilled_qty:g}</td>
            <td style="text-align: right; color: #b91c1c; font-weight: bold;">{item.damaged_qty:g}</td>
            <td style="text-align: right; color: #c2410c; font-weight: bold;">{item.physical_shortage_qty:g}</td>
            <td style="text-align: right; font-weight: bold; color: #15803d;">{item.accepted_qty:g}</td>
            <td style="text-align: right;">₹{item.invoiced_unit_price:,.2f}</td>
            <td style="text-align: right;">₹{item.accepted_value:,.2f}</td>
            <td style="text-align: right; color: #b91c1c; font-weight: bold;">₹{item.total_discrepancy_cost:,.2f}</td>
            <td style="font-size: 0.85rem;">{item.remarks}</td>
        </tr>
        """)

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>GRN #{grn_number} - Supplier Delivery Truth Checker</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
            color: #1f2937;
            background-color: #f3f4f6;
            margin: 0;
            padding: 20px;
        }}
        .report-container {{
            max-width: 1000px;
            margin: 0 auto;
            background: #ffffff;
            padding: 32px;
            border-radius: 8px;
            box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1);
        }}
        .header {{
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            border-bottom: 2px solid #e5e7eb;
            padding-bottom: 20px;
            margin-bottom: 24px;
        }}
        .title-block h1 {{
            margin: 0 0 4px 0;
            font-size: 24px;
            color: #111827;
        }}
        .title-block p {{
            margin: 0;
            color: #6b7280;
            font-size: 14px;
        }}
        .meta-grid {{
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 16px;
            background: #f9fafb;
            padding: 16px;
            border-radius: 6px;
            margin-bottom: 24px;
        }}
        .meta-card h4 {{
            margin: 0 0 4px 0;
            font-size: 12px;
            text-transform: uppercase;
            color: #6b7280;
        }}
        .meta-card p {{
            margin: 0;
            font-size: 15px;
            font-weight: 600;
            color: #111827;
        }}
        .badge {{
            display: inline-block;
            padding: 4px 10px;
            font-size: 12px;
            font-weight: 700;
            border-radius: 9999px;
            text-transform: uppercase;
        }}
        .badge-success {{
            background-color: #dcfce7;
            color: #15803d;
        }}
        .badge-danger {{
            background-color: #fee2e2;
            color: #b91c1c;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            margin-bottom: 24px;
            font-size: 13px;
        }}
        th {{
            background-color: #f3f4f6;
            color: #374151;
            padding: 10px 8px;
            text-align: left;
            border-bottom: 2px solid #d1d5db;
            font-weight: 600;
        }}
        td {{
            padding: 10px 8px;
            border-bottom: 1px solid #e5e7eb;
        }}
        .item-row-warning {{
            background-color: #fffbeb;
        }}
        .financial-summary {{
            display: flex;
            justify-content: flex-end;
            margin-bottom: 30px;
        }}
        .calc-box {{
            width: 380px;
            background: #f9fafb;
            border: 1px solid #e5e7eb;
            border-radius: 6px;
            padding: 16px;
        }}
        .calc-row {{
            display: flex;
            justify-content: space-between;
            padding: 6px 0;
            font-size: 14px;
        }}
        .calc-row.total {{
            border-top: 2px solid #d1d5db;
            margin-top: 8px;
            padding-top: 10px;
            font-weight: bold;
            font-size: 16px;
        }}
        .debit-note-alert {{
            background: #fef2f2;
            border-left: 4px solid #ef4444;
            padding: 14px;
            margin-bottom: 24px;
            border-radius: 4px;
        }}
        .debit-note-alert h3 {{
            margin: 0 0 6px 0;
            color: #991b1b;
            font-size: 16px;
        }}
        .debit-note-alert p {{
            margin: 0;
            font-size: 13px;
            color: #7f1d1d;
        }}
        .footer-signatures {{
            display: grid;
            grid-template-columns: repeat(2, 1fr);
            gap: 40px;
            margin-top: 40px;
            padding-top: 20px;
            border-top: 1px dashed #d1d5db;
        }}
        .sign-line {{
            border-top: 1px solid #9ca3af;
            margin-top: 40px;
            text-align: center;
            font-size: 13px;
            color: #4b5563;
            padding-top: 4px;
        }}
        .table-scroll {{
            width: 100%;
            overflow-x: auto;
            -webkit-overflow-scrolling: touch;
            margin-bottom: 24px;
        }}
        .table-scroll table {{
            margin-bottom: 0;
        }}
        @media (max-width: 767px) {{
            body {{ padding: 10px; }}
            .report-container {{ padding: 16px; }}
            .header {{ flex-direction: column; gap: 12px; }}
            .header > div:last-child {{ text-align: left !important; }}
            .meta-grid {{ grid-template-columns: repeat(2, 1fr); gap: 12px; }}
            .financial-summary {{ justify-content: stretch; }}
            .calc-box {{ width: 100%; }}
            .footer-signatures {{ grid-template-columns: 1fr; gap: 20px; }}
        }}
        @media print {{
            body {{ background: white; padding: 0; }}
            .report-container {{ box-shadow: none; border: none; }}
            .no-print {{ display: none; }}
        }}
    </style>
</head>
<body>
    <div class="report-container">
        <div class="header">
            <div class="title-block">
                <h1>Goods Received Note (GRN)</h1>
                <p>Official Supplier Delivery Truth & Discrepancy Verification Document</p>
            </div>
            <div style="text-align: right;">
                <span class="badge {status_badge_class}">{status_text}</span>
                <p style="margin: 6px 0 0 0; font-size: 13px; color: #6b7280;">Document: <strong>{grn_number}</strong></p>
            </div>
        </div>

        <div class="meta-grid">
            <div class="meta-card">
                <h4>Supplier Name</h4>
                <p>{summary.supplier_name}</p>
            </div>
            <div class="meta-card">
                <h4>Purchase Order</h4>
                <p>{summary.po_number}</p>
            </div>
            <div class="meta-card">
                <h4>Supplier Invoice</h4>
                <p>{summary.invoice_number or 'N/A'}</p>
            </div>
            <div class="meta-card">
                <h4>Verification Date</h4>
                <p>{received_date}</p>
            </div>
        </div>

        {"<div class='debit-note-alert'><h3>⚠️ Commercial Discrepancy Memo: ₹" + f"{summary.suggested_debit_note_amount:,.2f}" + "</h3><p>Discrepancy breakdown: invoice overbilling (₹" + f"{summary.total_invoice_overbilling_cost:,.2f}" + "), physical shortage vs PO (₹" + f"{summary.total_physical_shortage_cost:,.2f}" + "), and damaged goods rejected at dock (₹" + f"{summary.total_damage_cost:,.2f}" + ").</p></div>" if not summary.is_clean_delivery else ""}

        <div class="table-scroll">
        <table>
            <thead>
                <tr>
                    <th style="width: 30px;">#</th>
                    <th>Item Description</th>
                    <th style="text-align: right;">PO Qty</th>
                    <th style="text-align: right;">Inv Qty</th>
                    <th style="text-align: right;">Rec Qty</th>
                    <th style="text-align: right;">Overbilled</th>
                    <th style="text-align: right;">Damaged</th>
                    <th style="text-align: right;">Missing</th>
                    <th style="text-align: right;">Accepted</th>
                    <th style="text-align: right;">Unit Price</th>
                    <th style="text-align: right;">Accepted Val</th>
                    <th style="text-align: right;">Discrepancy</th>
                    <th>Accountability Remarks</th>
                </tr>
            </thead>
            <tbody>
                {''.join(items_rows)}
            </tbody>
        </table>
        </div>

        <div class="financial-summary">
            <div class="calc-box">
                <div class="calc-row">
                    <span>Invoiced / Billed Amount:</span>
                    <span>₹{summary.total_invoiced_value:,.2f}</span>
                </div>
                <div class="calc-row" style="color: #9333ea;">
                    <span>Invoice Overbilling Deductions:</span>
                    <span>- ₹{summary.total_invoice_overbilling_cost:,.2f}</span>
                </div>
                <div class="calc-row" style="color: #c2410c;">
                    <span>Physical Shortage Deductions:</span>
                    <span>- ₹{summary.total_physical_shortage_cost:,.2f}</span>
                </div>
                <div class="calc-row" style="color: #b91c1c;">
                    <span>Damaged / Rejected Deductions:</span>
                    <span>- ₹{summary.total_damage_cost:,.2f}</span>
                </div>
                <div class="calc-row total" style="color: #15803d;">
                    <span>Net Payable to Supplier:</span>
                    <span>₹{summary.total_accepted_value:,.2f}</span>
                </div>
                <div class="calc-row" style="font-weight: 600; color: #b91c1c; border-top: 1px dashed #d1d5db; margin-top: 4px; padding-top: 4px;">
                    <span>Commercial Discrepancy Memo Amount:</span>
                    <span>₹{summary.suggested_debit_note_amount:,.2f}</span>
                </div>
            </div>
        </div>

        <div class="footer-signatures">
            <div>
                <p style="font-size: 13px; margin: 0;">Verified via Voice Inspection Audit Log</p>
                <div class="sign-line">Warehouse Receiving Officer ({receiver_name})</div>
            </div>
            <div>
                <p style="font-size: 13px; margin: 0;">Delivery Driver / Supplier Representative Acknowledgement</p>
                <div class="sign-line">Supplier Delivery Personnel</div>
            </div>
        </div>
    </div>
</body>
</html>
"""
    return html
