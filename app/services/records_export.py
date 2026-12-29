"""Full records export: "Your records are yours."

Builds a ZIP of CSVs with the data owner's customers, invoices (+ line items),
payments, orders and expenses. Only the owner's rows are read, internal/secret
fields (payment provider references, tracking tokens, fee ledgers, file URLs)
are left out, and text cells are neutralised against spreadsheet formula injection.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import zipfile
from collections.abc import Iterable, Iterator
from decimal import Decimal

from sqlalchemy.orm import Session, aliased, selectinload

from app.models.models import Customer, Invoice, InvoiceLine, InvoicePayment, StorefrontRequest

_BATCH = 500
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

README = """Your records are yours. Download them anytime.

This archive was exported from SuoOps on {generated} (UTC) for {business}.
Every file is a CSV (comma-separated, UTF-8) that opens in Excel, Google Sheets or Numbers.

customers.csv      Everyone you have invoiced: name, phone, email, number of invoices and totals.
invoices.csv       Your sales invoices (store orders, WhatsApp/DM orders, walk-in and manual invoices):
                   status, amounts, VAT, discount, amount paid and balance due.
invoice_lines.csv  The items on each invoice (description, quantity, unit price, line total).
payments.csv       Part payments recorded against invoices. Invoices paid in one go show their
                   paid date and amount in invoices.csv (paid_at, amount_paid).
orders.csv         Orders and bookings from your store: status, fulfilment stage, pickup/delivery,
                   needed-by date, deposit and the linked invoice numbers.
stays.csv          Stay bookings (shortlets/rooms): unit, check-in/out dates, nights, guests,
                   nightly total, cleaning fee, refundable caution fee and how it was settled.
expenses.csv       Your expenses, including the sale/order each cost was linked to (if any).

Notes
- Amounts are in the invoice currency (NGN unless stated).
- Text that starts with =, +, - or @ is prefixed with an apostrophe so spreadsheets
  treat it as text, not a formula.
- Receipt images, PDFs and payment-provider secrets are not included.
"""


def safe_cell(value: object) -> object:
    """CSV cell value with formula-injection protection for text."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dt.datetime):
        return value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, (int, float, Decimal)):
        return value
    text = str(value)
    # Spreadsheets ignore leading whitespace/newlines, so " =cmd()" is still a formula.
    if text.lstrip().startswith(_FORMULA_PREFIXES) or text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def _csv_bytes(header: list[str], rows: Iterable[Iterable[object]]) -> Iterator[bytes]:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for i, row in enumerate(rows, 1):
        writer.writerow([safe_cell(v) for v in row])
        if i % _BATCH == 0:
            yield buf.getvalue().encode("utf-8")
            buf.seek(0)
            buf.truncate()
    yield buf.getvalue().encode("utf-8")


def _number(inv_id: int | None) -> str:
    return f"INV-{inv_id:06d}" if inv_id else ""


def _customers(db: Session, owner_id: int):
    from sqlalchemy import func

    rows = (
        db.query(
            Customer.id,
            Customer.name,
            Customer.phone,
            Customer.email,
            func.count(Invoice.id),
            func.coalesce(func.sum(Invoice.amount), 0),
            func.min(Invoice.created_at),
            func.max(Invoice.created_at),
        )
        .join(Invoice, Invoice.customer_id == Customer.id)
        .filter(Invoice.issuer_id == owner_id, Invoice.invoice_type == "revenue")
        .group_by(Customer.id, Customer.name, Customer.phone, Customer.email)
        .order_by(Customer.id)
    )
    yield from rows.yield_per(_BATCH)


def _invoices(db: Session, owner_id: int):
    q = (
        db.query(Invoice, Customer.name, Customer.phone, Customer.email)
        .outerjoin(Customer, Customer.id == Invoice.customer_id)
        .filter(Invoice.issuer_id == owner_id, Invoice.invoice_type == "revenue")
        .order_by(Invoice.id)
    )
    for inv, name, phone, email in q.yield_per(_BATCH):
        yield (
            inv.display_number, inv.invoice_id, inv.created_at, inv.status, inv.currency,
            inv.amount, inv.discount_amount, inv.vat_amount, inv.amount_paid, inv.balance_due,
            inv.due_date, inv.paid_at, inv.payment_method, inv.channel, inv.customer_id, name, phone, email,
            inv.storefront_delivery_address, inv.notes,
        )


def _invoice_lines(db: Session, owner_id: int):
    q = (
        db.query(InvoiceLine, Invoice.id)
        .join(Invoice, Invoice.id == InvoiceLine.invoice_id)
        .filter(Invoice.issuer_id == owner_id, Invoice.invoice_type == "revenue")
        .order_by(Invoice.id, InvoiceLine.id)
    )
    for line, inv_id in q.yield_per(_BATCH):
        qty = line.quantity or 0
        price = Decimal(line.unit_price or 0)
        yield (_number(inv_id), line.description, qty, price, price * qty, line.product_id)


def _payments(db: Session, owner_id: int):
    q = (
        db.query(InvoicePayment)
        .join(Invoice, Invoice.id == InvoicePayment.invoice_id)
        .filter(InvoicePayment.issuer_id == owner_id, Invoice.issuer_id == owner_id)
        .order_by(InvoicePayment.id)
    )
    for p in q.yield_per(_BATCH):
        yield (p.id, _number(p.invoice_id), p.created_at, p.amount, p.note)


def _orders(db: Session, owner_id: int):
    q = db.query(StorefrontRequest).filter(StorefrontRequest.user_id == owner_id).order_by(StorefrontRequest.id)
    for o in q.yield_per(_BATCH):
        items = "; ".join(
            f"{line.get('quantity', 1)} x {line.get('description', '')} @ {line.get('unit_price', '')}"
            for line in (o.lines or [])
            if isinstance(line, dict)
        )
        yield (
            o.id, o.created_at, o.status, o.fulfilment_status, o.fulfilment_updated_at, o.fulfilment_method,
            o.needed_by, o.duration_minutes, o.customer_name, o.customer_phone, o.customer_email,
            o.delivery_address, items, o.amount, o.order_total, o.deposit_amount,
            _number(o.invoice_id), _number(o.balance_invoice_id),
        )


def _stays(db: Session, owner_id: int):
    from app.models.inventory_models import Product
    from app.models.stay_models import StayBooking

    q = (
        db.query(StayBooking, Product.name)
        .join(Product, Product.id == StayBooking.product_id)
        .filter(StayBooking.user_id == owner_id)
        .order_by(StayBooking.id)
    )
    for b, unit in q.yield_per(_BATCH):
        yield (
            b.id, b.request_id, unit, b.check_in, b.check_out, (b.check_out - b.check_in).days, b.guests, b.units,
            b.status, b.source, b.secured_at, b.nights_total, b.cleaning_fee, b.caution_fee, b.caution_status,
            b.caution_deducted, b.caution_reason, b.caution_settled_at,
        )


def _expenses(db: Session, owner_id: int):
    linked = aliased(Invoice)
    q = (
        db.query(Invoice, linked.id)
        .options(selectinload(Invoice.lines))
        .outerjoin(linked, (linked.id == Invoice.cost_for_invoice_id) & (linked.issuer_id == owner_id))
        .filter(Invoice.issuer_id == owner_id, Invoice.invoice_type == "expense")
        .order_by(Invoice.id)
    )
    for exp, linked_id in q.yield_per(_BATCH):
        description = exp.lines[0].description if exp.lines else None
        when = exp.due_date or exp.created_at
        yield (
            exp.id, when.date() if when else None, exp.category, description, exp.merchant or exp.vendor_name,
            exp.amount, exp.currency, exp.status, bool(exp.receipt_url), exp.input_method, exp.channel,
            exp.notes, _number(linked_id),
        )


FILES: list[tuple[str, list[str], object]] = [
    ("customers.csv", ["customer_id", "name", "phone", "email", "invoice_count", "total_invoiced",
                       "first_invoice_at", "last_invoice_at"], _customers),
    ("invoices.csv", ["invoice_number", "invoice_id", "created_at", "status", "currency", "amount",
                      "discount", "vat_amount", "amount_paid", "balance_due", "due_date", "paid_at",
                      "payment_method", "channel", "customer_id", "customer_name", "customer_phone",
                      "customer_email", "delivery_address", "notes"], _invoices),
    ("invoice_lines.csv", ["invoice_number", "description", "quantity", "unit_price", "line_total",
                           "product_id"], _invoice_lines),
    ("payments.csv", ["payment_id", "invoice_number", "recorded_at", "amount", "note"], _payments),
    ("orders.csv", ["order_id", "created_at", "status", "fulfilment_stage", "fulfilment_updated_at",
                    "fulfilment_method", "needed_by", "duration_minutes", "customer_name", "customer_phone",
                    "customer_email", "delivery_address", "items", "amount", "order_total", "deposit_amount",
                    "invoice_number", "balance_invoice_number"], _orders),
    ("stays.csv", ["booking_id", "order_id", "unit", "check_in", "check_out", "nights", "guests", "units",
                   "status", "source", "secured_at", "nights_total", "cleaning_fee", "caution_fee",
                   "caution_status", "caution_deducted", "caution_reason", "caution_settled_at"], _stays),
    ("expenses.csv", ["expense_id", "date", "category", "description", "merchant", "amount", "currency",
                      "status", "has_receipt", "input_method", "channel", "notes", "linked_invoice_number"],
     _expenses),
]


def build_records_zip(db: Session, owner_id: int, business_name: str | None) -> bytes:
    out = io.BytesIO()
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", README.format(generated=now, business=business_name or "your business"))
        for name, header, rows in FILES:
            with zf.open(name, "w") as fh:
                fh.write(b"\xef\xbb\xbf")  # BOM so Excel reads UTF-8 (naira sign, names) correctly
                for chunk in _csv_bytes(header, rows(db, owner_id)):  # type: ignore[operator]
                    fh.write(chunk)
    return out.getvalue()
