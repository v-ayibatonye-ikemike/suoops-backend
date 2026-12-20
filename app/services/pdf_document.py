"""Shared customer document content and the native A4 renderer."""

import base64
from io import BytesIO
from xml.sax.saxutils import escape, quoteattr

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table

from app.utils.invoice_money import display_value, invoice_symbol


def document_data(invoice, receipt=False):
    issuer = getattr(invoice, "issuer", None)
    merchant = getattr(issuer, "business_name", None) or getattr(issuer, "name", None)
    number = getattr(invoice, "display_number", None) or invoice.invoice_id
    status = "paid" if receipt else invoice.status
    pending = status == "pending"
    action = "View invoice & pay" if pending else "View invoice status"
    hint = "Open or scan to check the latest status."
    if receipt:
        action = "Verify receipt"
        hint = "Open or scan to verify this payment with SuoOps."
    elif pending:
        online = (
            getattr(invoice, "online_fee_kobo", None) is not None
            or getattr(issuer, "online_payments_active", False) or getattr(invoice, "channel", None) == "storefront"
            or getattr(invoice, "legacy_bank_hidden", False)
        )
        hint = "Open or scan for secure checkout." if online else "Open or scan for payment instructions."

    dates = []
    if getattr(invoice, "created_at", None):
        dates.append(("Issued", invoice.created_at.strftime("%d %b %Y")))
    if pending and getattr(invoice, "due_date", None):
        dates.append(("Due", invoice.due_date.strftime("%d %b %Y")))
    if receipt:
        method = getattr(invoice, "payment_method", None)
        if method:
            dates.append(("Method", method.replace("_", " ").title()))

    def money(value):
        return f"{invoice_symbol(invoice)}{display_value(invoice, value):,.2f}"

    adjustments = []
    discount = getattr(invoice, "discount_amount", None)
    if discount:
        adjustments.extend([("Subtotal", money(invoice.amount + discount)), ("Discount", "-" + money(discount))])
    vat = getattr(invoice, "vat_amount", None)
    if vat and getattr(invoice, "vat_category", None) != "none":
        rate = getattr(invoice, "vat_rate", None)
        if getattr(invoice, "fiscal_code", None):
            dates.append(("Fiscal code", invoice.fiscal_code))
        adjustments.append((f"VAT ({rate:g}%)" if rate else "VAT", money(vat)))
    customer = invoice.customer
    return dict(
        merchant=merchant or "Merchant", number=number, title="Receipt" if receipt else "Invoice",
        status=status.replace("_", " ").upper(), action=action, hint=hint, dates=dates,
        customer=getattr(customer, "name", None) or "Customer",
        contacts=[v for v in (getattr(customer, "email", None), getattr(customer, "phone", None)) if v],
        items=[(line.description, line.quantity, money(line.unit_price), money(line.quantity * line.unit_price))
               for line in invoice.lines],
        adjustments=adjustments, total=money(invoice.amount),
        label="Amount paid" if receipt else "Amount due" if pending else "Invoice total",
    )


def render_document(invoice, url, qr, logo=None, paid_at=None):
    receipt = paid_at is not None
    d = document_data(invoice, receipt)
    ink, green, muted = "#142F2B", "#006E51", "#526A66"
    rule = colors.HexColor("#D6E3DF")
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=42, rightMargin=42,
                            topMargin=42, bottomMargin=62, title=f"{d['title']} {d['number']}")
    width = doc.width - 12

    def text(value, size=10, color=ink, bold=False, right=False, link=None):
        style = ParagraphStyle("body", fontName="Helvetica-Bold" if bold else "Helvetica",
                               fontSize=size, leading=size * 1.35, textColor=colors.HexColor(color),
                               alignment=2 if right else 0)
        content = escape(str(value).replace("₦", "NGN "))
        if link:
            content = f"<link href={quoteattr(link)}><u>{content}</u></link>"
        return Paragraph(content, style)

    def table(rows, widths, extra=(), repeat=0):
        return Table(rows, colWidths=widths, repeatRows=repeat, splitInRow=1, style=[
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
            *extra,
        ])

    def picture(data, size):
        return Image(BytesIO(base64.b64decode(data.split(",", 1)[1])), size, size, kind="proportional")

    identity = text(d["merchant"], 17, ink, True)
    if logo:
        try:
            mark = picture(logo, 52)
            mark.wrap(52, 52)
            identity = table([[mark, identity]], [64, width - 250])
        except (ValueError, OSError, IndexError):
            pass
    heading = [text(d["title"], 27, ink, True, True), text(d["number"], 11, muted, right=True)]
    buyer = [text("RECEIVED FROM" if receipt else "BILL TO", 8, green, True),
             Spacer(1, 4), text(d["customer"], 13, ink, True), *[text(v, 10, muted) for v in d["contacts"]]]
    details = [text(d["status"], 11, green, True, True), Spacer(1, 5)]
    details += [text(f"{key}:  {value}", right=True) for key, value in d["dates"]]
    if receipt:
        details.append(text(f"Paid:  {paid_at}", right=True))
    accent = ("LINEBELOW", (0, 0), (-1, 0), 2, colors.HexColor(green))
    story = [table([[identity, heading]], [width - 186, 186], [accent]),
             Spacer(1, 12), table([[buyer, details]], [width - 223, 223]), Spacer(1, 22)]
    headers = ("DESCRIPTION", "QTY", "UNIT PRICE", "AMOUNT")
    rows = [[text(v, 8, muted, True, i > 0) for i, v in enumerate(headers)]]
    rows.extend([text(v, 10, ink, i == 3, i > 0) for i, v in enumerate(row)] for row in d["items"])
    story.append(table(rows, [width - 270, 40, 110, 120], [("LINEBELOW", (0, 0), (-1, -1), .6, rule)], 1))
    totals = [[text(k, right=True), text(v, right=True)] for k, v in d["adjustments"]]
    totals.append([text(d["label"], 12, green, True, True), text(d["total"], 20, green, True, True)])
    action = [text(d["action"], 13, green, True, link=url), Spacer(1, 5), text(d["hint"], 10, muted)]
    story.append(KeepTogether([Spacer(1, 10), table(totals, [width - 235, 235]), Spacer(1, 28),
                               table([[picture(qr, 78), action]], [95, width - 95],
                                     [("LINEABOVE", (0, 0), (-1, 0), .6, rule)])]))
    from app.services.payment_provenance import LABELS, payment_confirmation

    confirmation = payment_confirmation(invoice) if receipt else None
    if confirmation:
        story.append(text(LABELS[confirmation], 10, ink, True))
    recorded = confirmation in ("business", "under_review")
    confirmer = "Recorded by" if recorded else "Confirmed by"
    for field, label in [("created_by", "Prepared by"), ("status_updated_by", confirmer)]:
        if field == "status_updated_by" and not receipt:
            continue
        name = getattr(getattr(invoice, field, None), "name", None)
        if name:
            story.append(text(f"{label}: {name}", 9, muted))

    def footer(canvas, document):
        canvas.setFillColor(colors.HexColor(muted))
        canvas.setFont("Helvetica", 9)
        canvas.drawString(48, 34, "Powered by SuoOps")
        canvas.drawRightString(A4[0] - 48, 34, f"{d['number']}   /   {document.page}")

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()
