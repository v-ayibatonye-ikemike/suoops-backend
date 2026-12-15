from datetime import date
from decimal import Decimal

import pytest
from test_invoice_endpoints import _auth_headers, _signup_and_get_token, client

from app.api.routes_invoice_public import _public_invoice_payload, _usd_estimate
from app.models.schemas.invoice import InvoiceCreate, InvoicePublicOut
from app.services import exchange_rate
from tests.test_invoice_payment_service import _seed


@pytest.mark.parametrize("currency", ["USD", "USDT", "BTC", "USDC"])
def test_new_revenue_requires_naira(monkeypatch, currency):
    headers = _auth_headers(_signup_and_get_token())
    monkeypatch.setattr("app.services.bitnob_checkout.available", lambda user: True)
    assert client.get("/users/me", headers=headers).json()["usdt_invoice_enabled"] is False
    payload = {"currency": currency, "amount": 10050, "customer_name": "Example",
               "lines": [{"quantity": 2, "description": "Service", "unit_price": 5025}]}
    assert client.post("/invoices/", json=payload, headers=headers).status_code == 422
    assert InvoiceCreate.model_validate({**payload, "currency": "NGN"}).amount == 10050


def test_legacy_usdt_checkout(db_session, monkeypatch):
    seller, invoice = _seed(db_session)
    invoice.currency = "USDT"
    invoice.amount = Decimal("10050")
    db_session.commit()
    monkeypatch.setattr("app.services.bitnob_checkout.available", lambda user: True)
    public = InvoicePublicOut.model_validate(_public_invoice_payload(invoice, seller))
    assert public.currency == "USDT" and Decimal(str(public.amount)) == 10050
    assert public.online_only and public.usdt_checkout_available
    assert not public.account_number and not public.online_payments_enabled and not public.usd_estimate


def test_estimate_is_indicative_only(monkeypatch):
    rate = exchange_rate.CheckoutRate(Decimal("1500"), date.today())
    monkeypatch.setattr(exchange_rate, "get_checkout_rate", lambda: rate)
    assert _usd_estimate(Decimal("15007.50")) == "10.01"
    monkeypatch.setattr(exchange_rate, "get_checkout_rate", lambda: None)
    assert _usd_estimate(Decimal("15000")) is None
