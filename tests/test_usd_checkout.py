from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt
import pytest

from app.api.routes_webhooks import _handle_paystack_invoice_payment
from app.core.config import settings
from app.models import models
from app.models.payment_models import PaymentTransaction
from app.services import exchange_rate, usd_checkout
from app.services.invoice_payment_service import PaymentInitError, start_invoice_payment
from tests.test_invoice_payment_service import _seed


@pytest.fixture
def usd_invoice(db_session, monkeypatch):
    merchant, invoice = _seed(db_session)
    merchant.online_payments_opt_in = True
    merchant.online_terms_v1_at = models.utcnow()
    invoice.currency = "USD"
    invoice.amount = Decimal("100.01")
    invoice.invoice_type = "revenue"
    db_session.commit()
    monkeypatch.setattr(
        usd_checkout, "get_checkout_rate",
        lambda: exchange_rate.CheckoutRate(Decimal("1500.1234"), date(2026, 12, 14)),
    )
    return merchant, invoice


def test_quote_is_bound_to_original_invoice(usd_invoice):
    _, invoice = usd_invoice
    quote, token = usd_checkout.issue_quote(invoice)
    assert quote["ngn_kobo"] == 15_002_734
    assert quote["rate_date"] == "2026-12-14"
    assert quote["rate_source"] == "CBN NFEM weighted average"
    assert usd_checkout.read_quote(token, invoice) == quote
    for changed in (
        SimpleNamespace(invoice_id="OTHER", issuer_id=invoice.issuer_id, amount=invoice.amount),
        SimpleNamespace(invoice_id=invoice.invoice_id, issuer_id=invoice.issuer_id, amount=Decimal("101")),
    ):
        with pytest.raises(jwt.InvalidTokenError):
            usd_checkout.read_quote(token, changed)


def test_cbn_uses_latest_weighted_average_and_keeps_friday_for_monday(monkeypatch):
    rows = [
        {"ratedate": "December-10-2026", "weightedAvgRate": "1395.2853"},
        {"ratedate": "December-11-2026", "weightedAvgRate": "1396.4937", "closingrate": "1397.5000"},
    ]
    response = Mock()
    response.json.return_value = rows
    get = Mock(return_value=response)
    monkeypatch.setattr(exchange_rate.httpx, "get", get)
    monday = date(2026, 12, 14)
    assert exchange_rate._fetch_cbn_checkout_rate(monday) == exchange_rate.CheckoutRate(
        Decimal("1396.4937"), date(2026, 12, 11),
    )
    get.assert_called_once_with(exchange_rate._CBN_NFEM_URL, timeout=5)
    assert exchange_rate._fetch_cbn_checkout_rate(date(2026, 12, 15)) is None
    rows.insert(0, {"ratedate": "December-14-2026", "weightedAvgRate": "1397.5317"})
    assert exchange_rate._fetch_cbn_checkout_rate(monday) == exchange_rate.CheckoutRate(
        Decimal("1397.5317"), monday,
    )
    rows[0]["weightedAvgRate"] = "NaN"
    assert exchange_rate._fetch_cbn_checkout_rate(monday) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("extra", [0, 1950])
async def test_checkout_reserves_exact_ngn_charge_and_reuses_link(db_session, usd_invoice, monkeypatch, cancel, extra):
    merchant, invoice = usd_invoice
    for name, value in {
        "USD_NGN_CHECKOUT_ENABLED": True, "ESCROW_ENABLED": True, "PAYSTACK_SECRET": "fixture",
        "ESCROW_TRUSTED_COLLECTOR_PROVIDER": "paystack", "ESCROW_HOLD_BANK_TRANSFER_ONLY": False,
        "PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED": True,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr("app.services.merchant_payment_policy.merchant_verified", lambda _: True)
    quote, token = usd_checkout.issue_quote(invoice)
    with patch("app.services.collections.get_collection_provider_named") as provider:
        collector = provider.return_value
        collector.name = "paystack"
        collector.initialize_hold_charge.return_value = SimpleNamespace(
            authorization_url="https://checkout.paystack.com/fixture",
        )
        with pytest.raises(PaymentInitError, match="quote expired"):
            await start_invoice_payment(db_session, invoice, merchant)
        first = await start_invoice_payment(db_session, invoice, merchant, quote_token=token)
        assert await start_invoice_payment(db_session, invoice, merchant) == first
        collector.initialize_hold_charge.assert_called_once()
        assert collector.initialize_hold_charge.call_args.kwargs["amount_kobo"] == quote["ngn_kobo"]

    transaction = db_session.query(PaymentTransaction).filter_by(reference=first["reference"]).one()
    escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
    assert transaction.currency == "NGN"
    assert escrow.gross_kobo == transaction.amount == quote["ngn_kobo"]
    assert transaction.payment_metadata["usd_checkout"] == quote
    assert transaction.payment_metadata["requires_provider_settlement"] is True
    assert invoice.currency == "USD"
    assert invoice.amount == Decimal("100.01")

    reference = first["reference"]
    if cancel:
        from app.services.invoice_service import build_invoice_service

        service = build_invoice_service(db_session)
        service.update_status(merchant.id, invoice.invoice_id, "cancelled")
        assert invoice.status == "cancelled" and escrow.charge_reference == reference
        with pytest.raises(PaymentInitError):
            await start_invoice_payment(db_session, invoice, merchant)
        with pytest.raises(ValueError):
            service.update_status(merchant.id, invoice.invoice_id, "pending")
    event = {"event": "charge.success", "data": {"reference": reference}}
    with patch("app.services.collections.get_collection_provider_named") as provider:
        verified = provider.return_value.verify_charge.return_value
        verified.status = "successful"
        verified.currency = "NGN"
        verified.amount_kobo = quote["ngn_kobo"] + 1
        verified.provider_tx_id = "1234"
        verified.raw = {"data": {"reference": reference, "channel": "bank_transfer"}}
        assert _handle_paystack_invoice_payment(event, db_session, None)["status"] == "error"
        assert invoice.status == ("cancelled" if cancel else "pending")
        verified.amount_kobo = quote["ngn_kobo"] + extra
        if extra:
            verified.raw["data"].update(requested_amount=quote["ngn_kobo"], fees=extra)
        with patch("app.services.invoice_components.status.InvoiceStatusMixin._complete_paid_invoice"):
            result = _handle_paystack_invoice_payment(event, db_session, None)
        if cancel:
            assert result["status"] == "review"
            assert invoice.status == "cancelled" and not invoice.paid_at
            assert escrow.held_for_review and escrow.status == "canceled"
            assert transaction.payment_metadata["late_payment_review"]
            return
        assert result["status"] in {"success", "ok"}
    assert invoice.status == "paid"
    assert escrow.status == "held"
    assert transaction.payment_metadata["requires_provider_settlement"] is True
    assert transaction.payment_metadata["provider_transaction_id"] == "1234"
    assert transaction.amount == quote["ngn_kobo"]
    assert transaction.payment_metadata["paystack_amounts"]["customer_fee_kobo"] == extra
    if extra:
        from app.services.escrow_service import _provider_settlement_cleared

        with (
            patch("app.services.merchant_payment_policy.merchant_verified", return_value=True),
            patch("app.services.paystack_settlements.settled_charges") as settled,
        ):
            settled.return_value = {(reference, "1234", transaction.amount): "s1"}
            assert not _provider_settlement_cleared(db_session, escrow)
            settled.return_value = {(reference, "1234", transaction.amount + extra): "s2"}
            assert _provider_settlement_cleared(db_session, escrow)
