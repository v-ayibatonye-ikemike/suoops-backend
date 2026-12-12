"""Regression tests for the invoice / storefront online-payment path."""

import datetime as dt
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.models import models
from app.models.payment_models import PaymentStatus, PaymentTransaction
from app.services.invoice_payment_service import PaymentInitError, start_invoice_payment


def _seed(db):
    issuer = models.User(
        phone="+2348160000000",
        name="Owner",
        business_name="Owner Biz",
        bank_name="Opay",
        account_number="0123456789",
        account_name="OWNER",
        paystack_subaccount_active=True,
        paystack_subaccount_code="ACCT_test123",
    )
    db.add(issuer)
    db.commit()
    db.refresh(issuer)

    cust = models.Customer(name="Buyer", phone="+2348161111111", email="buyer@example.com")
    db.add(cust)
    db.commit()
    db.refresh(cust)

    now = dt.datetime.now(dt.timezone.utc)
    inv = models.Invoice(
        invoice_id="INV-PAYTEST-1",
        issuer_id=issuer.id,
        customer_id=cust.id,
        amount=Decimal("11000"),
        status="pending",
        created_at=now,
        due_date=now + dt.timedelta(days=3),
    )
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return issuer, inv


@pytest.mark.parametrize("tier,order,held", [("basic", 200000, 500000), ("identity", 400000, 1000000)])
def test_collection_limit_boundaries(db_session, tier, order, held):
    from app.services.escrow_service import collection_limit_error, create_order_escrow

    user, invoice = _seed(db_session)
    with patch("app.services.merchant_payment_policy.merchant_tier", return_value=tier):
        assert collection_limit_error(db_session, user, order * 100) is None
        assert collection_limit_error(db_session, user, order * 100 + 1)
        create_order_escrow(
            db_session, invoice=invoice, seller=user, gross_naira=Decimal(held - order),
            customer_lat=None, customer_lng=None, no_delivery=True, checkout_fee_kobo=0,
        )
        db_session.commit()
        assert collection_limit_error(db_session, user, order * 100) is None
        escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
        escrow.gross_kobo += 1
        db_session.commit()
        assert collection_limit_error(db_session, user, order * 100)
        assert collection_limit_error(db_session, user, order * 100, invoice.id) is None


@pytest.mark.asyncio
async def test_start_invoice_payment_populates_plan_columns(db_session):
    """The PaymentTransaction must set the legacy NOT NULL plan_before/plan_after
    columns; omitting them previously caused a NotNullViolation on commit."""
    issuer, inv = _seed(db_session)

    mock_response = Mock()
    mock_response.raise_for_status = Mock()
    mock_response.json.return_value = {
        "status": True,
        "data": {"authorization_url": "https://paystack.test/pay/xyz"},
    }

    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(return_value=mock_response)
        result = await start_invoice_payment(db_session, inv, issuer)

    assert result["authorization_url"] == "https://paystack.test/pay/xyz"
    assert result["reference"].startswith("INVPAY-INV-PAYTEST-1-")

    tx = db_session.query(PaymentTransaction).filter(PaymentTransaction.reference == result["reference"]).one()
    assert tx.plan_before is not None
    assert tx.plan_after is not None
    assert tx.status == PaymentStatus.PENDING
    assert tx.amount == 1_100_000  # ₦11,000 in kobo
    assert tx.currency == "NGN"
    payload = mock_client.return_value.__aenter__.return_value.post.call_args.kwargs["json"]
    assert payload["currency"] == "NGN"
    assert payload["amount"] == tx.amount
    assert payload["subaccount"] == issuer.paystack_subaccount_code
    assert payload["transaction_charge"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["USD", "GBP", "EUR", "BTC"])
async def test_foreign_priced_invoice_cannot_be_charged_as_naira(db_session, currency):
    issuer, inv = _seed(db_session)
    inv.currency = currency
    db_session.commit()
    with patch("httpx.AsyncClient") as provider:
        with pytest.raises(PaymentInitError, match="naira-priced invoices only"):
            await start_invoice_payment(db_session, inv, issuer)
    provider.assert_not_called()
    assert db_session.query(PaymentTransaction).count() == 0


@pytest.mark.parametrize("approved,active,currency,channel,online,international,only", [
    (False, True, "NGN", "whatsapp", True, False, False),
    (True, True, "NGN", "whatsapp", True, True, False),
    (True, False, "NGN", "whatsapp", False, False, False),
    (True, True, "USD", "whatsapp", False, False, False),
    (True, True, "NGN", "storefront", True, False, True),
])
def test_invoice_options_keep_bank_transfer_and_gate_international_claims(
    db_session, monkeypatch, approved, active, currency, channel, online, international, only,
):
    from app.api.routes_invoice_public import _public_invoice_payload
    from app.core.config import settings

    issuer, inv = _seed(db_session)
    issuer.paystack_subaccount_active = active
    inv.currency = currency
    inv.channel = channel
    monkeypatch.setattr(settings, "PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED", approved)
    monkeypatch.setattr("app.services.merchant_payment_policy.merchant_verified", lambda _: True)
    monkeypatch.setattr(settings, "ESCROW_HOLD_BANK_TRANSFER_ONLY", False)
    result = _public_invoice_payload(inv, issuer)
    assert result["online_payments_enabled"] is online
    assert result["international_cards_available"] is international
    assert result["online_only"] is only
    assert result["account_number"] == (None if only else issuer.account_number)


def test_normal_invoice_online_checkout_reuses_shared_service(client, db_session, monkeypatch):
    issuer, inv = _seed(db_session)
    expected = {"authorization_url": "https://checkout.paystack.com/fixture", "reference": "fixture", "amount": 11000}
    initialize = AsyncMock(return_value=expected)
    monkeypatch.setattr("app.services.invoice_payment_service.start_invoice_payment", initialize)
    response = client.post(f"/public/invoices/{inv.invoice_id}/pay")
    assert response.status_code == 200, response.text
    assert response.json() == expected
    assert initialize.call_args.kwargs["hold"] is False
    assert initialize.call_args.args[2].id == issuer.id
