from datetime import date
from types import SimpleNamespace

import pytest

from app.bot.invoice_intent_processor import InvoiceIntentProcessor
from app.services.notification.channels.whatsapp import WhatsAppChannel
from app.services.pdf_service import PDFService


@pytest.mark.parametrize("status", ["pending", "paid", "cancelled", "awaiting_confirmation"])
def test_sent_invoice(status):
    bank = dict(bank_name="Sample Bank", account_number="0000000000", account_name="Example")
    invoice = SimpleNamespace(
        status=status, invoice_id="DEMO-001", currency="NGN", amount=50000,
        customer=SimpleNamespace(name="Test Customer"), issuer=SimpleNamespace(**bank),
        created_at=date(2026, 12, 16), due_date=date(2026, 12, 23),
        lines=[SimpleNamespace(description="Design", quantity=2, unit_price=25000)],
    )
    pdf = PDFService(None)
    url = pdf._build_customer_portal_url(invoice.invoice_id)
    html = pdf.jinja.get_template("invoice.html").render(
        invoice=invoice, bank_details=bank, customer_portal_url=url, currency_symbol="NGN ",
        qr_code=pdf._qr_for_url(url),
    )
    assert html.count("data:image/png;base64,") == 1
    assert "50,000.00" in html
    for content in (
        html,
        WhatsAppChannel._build_payment_message(None, invoice, "Example"),
        InvoiceIntentProcessor._build_payment_link_message(None, invoice, invoice.issuer),
    ):
        assert content.count(url) == 1
        assert bank["account_number"] not in content
        assert bank["bank_name"] not in content
        assert ("View invoice & pay" in content.replace("&amp;", "&")) == (status == "pending")
