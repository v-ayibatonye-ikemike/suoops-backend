from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.services.pdf_document import document_data
from app.services.pdf_service import PDFService, settings


def example():
    return SimpleNamespace(
        invoice_type="revenue", invoice_id="DEMO-STUDIO-0248", display_number="INV-0248",
        issuer=SimpleNamespace(business_name="Palm & Loom", online_payments_active=True),
        customer=SimpleNamespace(name="Amina Bello", email="amina@example.com"),
        created_at=date(2026, 12, 12), due_date=date(2026, 12, 19),
        paid_at=datetime(2026, 12, 15, 11, 32), payment_method="bank_transfer",
        currency="NGN", amount=245000, status="pending",
        lines=[
            SimpleNamespace(description=name, quantity=qty, unit_price=price)
            for name, qty, price in [
                ("Handwoven linen curtains", 2, 65000), ("Indigo cotton cushions", 4, 15000),
                ("Woven table runner", 1, 35000), ("Delivery and installation", 1, 20000),
            ]
        ],
    )


@pytest.mark.parametrize("online", [True, False])
def test_invoice_privacy_and_status(online):
    invoice = example()
    invoice.issuer.online_payments_active = online
    service = PDFService(None)
    url = service._build_customer_portal_url(invoice.invoice_id)
    bank = {"account_number": "SECRET"}
    html = service._render_invoice_html(invoice, bank, None, url, service._qr_for_url(url))
    assert "SECRET" not in html and "VAT" not in html
    assert "INV-0248" in html and url in html
    assert ("secure checkout" in html) == online
    assert "View invoice &amp; pay" in html
    for invoice.status in ["paid", "cancelled", "awaiting_confirmation"]:
        html = service._render_invoice_html(invoice, bank, None, url)
        assert "View invoice status" in html and "Amount due" not in html
        assert "checkout" not in html and "SECRET" not in html


def test_receipt_verification_and_vat():
    invoice = example()
    del invoice.display_number
    invoice.vat_amount = 1250
    invoice.vat_rate = 7.5
    service = PDFService(None)
    url = service._verification_url(invoice.invoice_id)
    html = service.jinja.get_template("receipt.html").render(
        invoice=invoice, paid_at_display="15 Dec", customer_portal_url=url,
        qr_code=service._generate_qr_code(invoice.invoice_id),
    )
    assert document_data(invoice)["number"] == invoice.invoice_id
    assert "VAT (7.5%)" in html and "1,250.00" in html
    assert "Bank Transfer" in html and "15 Dec" in html
    assert "Verify receipt" in html and url in html and "/pay/" not in html


def test_native_pagination_and_links(monkeypatch):
    monkeypatch.setattr(settings, "HTML_PDF_ENABLED", False)
    invoice = example()
    invoice.lines *= 20
    service = PDFService(SimpleNamespace(upload_bytes=lambda data, key: data))
    pdf = service.generate_invoice_pdf(invoice)
    assert pdf.count(b"/Type /Page\n") > 1
    assert b"/pay/DEMO-STUDIO-0248" in pdf
    invoice.status = "paid"
    receipt = service.generate_receipt_pdf(invoice)
    assert b"/verify/DEMO-STUDIO-0248" in receipt and b"/pay/" not in receipt
