"""Async tests for NotificationService facade (invoice + receipt).

These tests focus on verifying that the public composite methods
`send_invoice_notification` and `send_receipt_notification` orchestrate
channel calls and return an aggregate dict with the expected shape.

Network / provider calls are monkeypatched out so tests run quickly and
without external dependencies.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import Mock

import pytest

from app.models import models
from app.services.notification.service import NotificationService


@pytest.fixture()
def sample_invoice(db_session):  # type: ignore[override]
    # Create issuer
    user = models.User(
        phone="+2348111111111",
        name="Biz",
        email="biz@example.com",
        business_name="BizCo",
        bank_name="Bank",
        account_number="0123456789",
        account_name="BIZCO",
    )
    db_session.add(user)
    db_session.commit()
    # Create customer
    customer = models.Customer(
        name="Customer",
        phone="+2348222222222",
        email="cust@example.com",
    )
    db_session.add(customer)
    db_session.commit()
    inv = models.Invoice(
        invoice_id="INV-TEST-123",
        issuer_id=user.id,
        customer_id=customer.id,
        amount=Decimal("1000.00"),
        status="pending",
        pdf_url="http://pdf.local/invoice/INV-TEST-123.pdf",
    )
    db_session.add(inv)
    db_session.commit()
    db_session.refresh(inv)
    return inv


@pytest.mark.asyncio
async def test_send_invoice_notification(monkeypatch, sample_invoice):
    service = NotificationService()
    calls = {"email": 0, "whatsapp": 0}

    async def fake_invoice_email(self, invoice, recipient_email, pdf_url=None, subject="New Invoice"):
        calls["email"] += 1
        return True

    async def fake_invoice_whatsapp(self, invoice, recipient_phone, pdf_url=None):
        calls["whatsapp"] += 1
        return True

    monkeypatch.setattr(NotificationService, "send_invoice_email", fake_invoice_email)
    monkeypatch.setattr(NotificationService, "send_invoice_whatsapp", fake_invoice_whatsapp)

    result = await service.send_invoice_notification(
        invoice=sample_invoice,
        customer_email=sample_invoice.customer.email,  # type: ignore[arg-type]
        customer_phone=sample_invoice.customer.phone,  # type: ignore[arg-type]
        pdf_url=sample_invoice.pdf_url,
    )

    assert result == {"email": True, "whatsapp": True}
    assert calls == {"email": 1, "whatsapp": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("text_sent,document_sent", [(False, False), (True, False)])
async def test_returning_customer_failure_is_not_reported_as_success(
    monkeypatch,
    sample_invoice,
    text_sent,
    document_sent,
):
    from app.bot.whatsapp_client import WhatsAppClient
    from app.core.config import settings

    service = NotificationService()
    service.whatsapp_key = "test-key"
    service.whatsapp_phone_number_id = "test-phone-id"
    sample_invoice.customer.whatsapp_opted_in = True
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_INVOICE_PAYMENT", "invoice_pdf")
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_INVOICE", "invoice_basic")
    monkeypatch.setattr(WhatsAppClient, "send_text", Mock(return_value=text_sent))
    monkeypatch.setattr(WhatsAppClient, "send_document", Mock(return_value=document_sent))
    monkeypatch.setattr(WhatsAppClient, "send_template", Mock(return_value=False))
    sent = await service.send_invoice_whatsapp(sample_invoice, sample_invoice.customer.phone, sample_invoice.pdf_url)
    assert sent is False


@pytest.mark.asyncio
async def test_expired_returning_customer_window_uses_document_template(monkeypatch, sample_invoice):
    from app.bot.whatsapp_client import WhatsAppClient
    from app.core.config import settings

    service = NotificationService()
    service.whatsapp_key = "test-key"
    service.whatsapp_phone_number_id = "test-phone-id"
    sample_invoice.customer.whatsapp_opted_in = True
    sample_invoice.whatsapp_delivery_pending = True
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_INVOICE_PAYMENT", "invoice_pdf")
    monkeypatch.setattr(WhatsAppClient, "send_text", Mock(return_value=False))
    template = Mock(return_value=True)
    monkeypatch.setattr(WhatsAppClient, "send_template", template)
    sent = await service.send_invoice_whatsapp(sample_invoice, sample_invoice.customer.phone, sample_invoice.pdf_url)
    assert sent is True
    assert sample_invoice.whatsapp_delivery_pending is False
    assert template.call_args.kwargs["template_name"] == "invoice_pdf"
    assert template.call_args.kwargs["components"][0]["type"] == "header"


@pytest.mark.asyncio
async def test_send_receipt_notification(monkeypatch, sample_invoice, db_session):
    # Simulate invoice paid & receipt URL
    sample_invoice.status = "paid"
    sample_invoice.receipt_pdf_url = "http://pdf.local/receipt/INV-TEST-123.pdf"
    db_session.commit()

    service = NotificationService()
    calls = {"email": 0, "whatsapp": 0}

    async def fake_receipt_email(self, invoice, recipient_email, pdf_url=None):
        calls["email"] += 1
        return True

    async def fake_receipt_whatsapp(self, invoice, recipient_phone, pdf_url=None):
        calls["whatsapp"] += 1
        return True

    monkeypatch.setattr(NotificationService, "send_receipt_email", fake_receipt_email)
    monkeypatch.setattr(NotificationService, "send_receipt_whatsapp", fake_receipt_whatsapp)

    result = await service.send_receipt_notification(
        invoice=sample_invoice,
        customer_email=sample_invoice.customer.email,  # type: ignore[arg-type]
        customer_phone=sample_invoice.customer.phone,  # type: ignore[arg-type]
        pdf_url=sample_invoice.receipt_pdf_url,
    )

    assert result == {"email": True, "whatsapp": True}
    assert calls == {"email": 1, "whatsapp": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("currency,expected", [("NGN", "₦1,000.00"), ("USD", "$1,000.00"), ("USDT", "USDT 10.00")])
@pytest.mark.parametrize("document_template", [True, False])
async def test_invoice_templates_use_invoice_currency_without_conversion(
    monkeypatch,
    sample_invoice,
    currency,
    expected,
    document_template,
):
    from app.bot.whatsapp_client import WhatsAppClient
    from app.core.config import settings

    sample_invoice.currency = currency
    service = NotificationService()
    service.whatsapp_key = "test-key"
    service.whatsapp_phone_number_id = "test-phone"
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_INVOICE_PAYMENT", "invoice_pdf" if document_template else None)
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_INVOICE", "invoice_basic")
    send = Mock(return_value=True)
    monkeypatch.setattr(WhatsAppClient, "send_template", send)
    assert await service.send_invoice_whatsapp(sample_invoice, sample_invoice.customer.phone, sample_invoice.pdf_url)
    components = send.call_args.kwargs["components"]
    body = next(component for component in components if component["type"] == "body")
    assert body["parameters"][3 if document_template else 2]["text"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("currency,amount,expected", [
    ("USD", "1000", "$1,000.00"), ("USDT", "200", "USDT 2.00"), ("USDT", "205", "USDT 2.05"),
    ("NGN", "200", "₦200.00"),
])
async def test_receipt_template_preserves_invoice_amount(monkeypatch, sample_invoice, currency, amount, expected):
    from app.bot.whatsapp_client import WhatsAppClient
    from app.core.config import settings

    sample_invoice.currency = currency
    sample_invoice.amount = Decimal(amount)
    service = NotificationService()
    service.whatsapp_key = "test-key"
    service.whatsapp_phone_number_id = "test-phone"
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_RECEIPT", "payment_receipt")
    send = Mock(return_value=True)
    monkeypatch.setattr(WhatsAppClient, "send_template", send)
    assert await service.send_receipt_whatsapp(sample_invoice, sample_invoice.customer.phone, sample_invoice.pdf_url)
    body = next(component for component in send.call_args.kwargs["components"] if component["type"] == "body")
    assert body["parameters"][2]["text"] == expected
