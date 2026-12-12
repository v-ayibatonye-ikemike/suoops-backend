"""Online invoices reuse the storefront collector without a second platform fee."""

from unittest.mock import Mock, patch

import pytest

from app.core.config import settings
from app.models import models
from app.services.collections.flutterwave import FlutterwaveCollectionProvider
from app.services.invoice_payment_service import start_invoice_payment
from tests.test_invoice_payment_service import _seed


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["whatsapp", "web"])
async def test_online_invoice_uses_existing_flutterwave_balance_and_payout(db_session, monkeypatch, channel):
    issuer, invoice = _seed(db_session)
    invoice.channel = channel
    db_session.commit()
    balance = issuer.wallet_balance_kobo
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "PAYSTACK_SECRET", None)
    charge = Mock(authorization_url="https://checkout.flutterwave.com/fixture", provider="flutterwave")
    with patch.object(FlutterwaveCollectionProvider, "initialize_hold_charge", return_value=charge) as collector:
        with patch("httpx.AsyncClient") as paystack:
            await start_invoice_payment(db_session, invoice, issuer)
    paystack.assert_not_called()
    assert collector.call_args.kwargs["amount_kobo"] == int(invoice.amount * 100)
    escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
    assert escrow.fee_kobo == 0
    assert escrow.payout_kobo == int(invoice.amount * 100)
    assert escrow.status == "pending"
    assert issuer.wallet_balance_kobo == balance


def test_enabled_card_checkout_is_explicit_and_never_uses_subaccounts(monkeypatch):
    monkeypatch.setattr(settings, "ESCROW_HOLD_BANK_TRANSFER_ONLY", False)
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED", True)
    monkeypatch.setattr("app.services.payment_activation.live_identity_ready", lambda: True)
    with patch("httpx.Client") as client:
        post = client.return_value.__enter__.return_value.post
        post.return_value = Mock(
            json=Mock(
                return_value={
                    "status": "success",
                    "data": {"link": "https://checkout.flutterwave.com/fixture"},
                }
            )
        )
        FlutterwaveCollectionProvider().initialize_hold_charge(
            amount_kobo=1000000,
            reference="INVPAY-fixture",
            customer_email="fixture@example.com",
            customer_phone=None,
            customer_name=None,
            callback_url="https://suoops.com/pay/fixture",
            narration="Invoice",
            metadata={"cards_allowed": True},
        )
    payload = post.call_args.kwargs["json"]
    assert payload["payment_options"] == "card,banktransfer"
    assert "subaccounts" not in payload


def test_platform_collection_opt_in_works_without_provider_subaccounts(db_session):
    issuer, _ = _seed(db_session)
    issuer.paystack_subaccount_active = False
    issuer.paystack_subaccount_code = None
    issuer.online_payments_opt_in = True
    db_session.commit()
    assert issuer.online_payments_active
    assert db_session.query(models.User).filter(models.User.online_payments_active).one().id == issuer.id
