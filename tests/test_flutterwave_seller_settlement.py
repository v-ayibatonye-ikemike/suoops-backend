"""Historical mappings and current platform-balance merchant collections."""

import datetime as dt
from unittest.mock import Mock, patch

import httpx
import pytest

from app.core.config import settings
from app.models import models
from app.models.payment_models import PaymentProvider, PaymentStatus, PaymentTransaction
from app.services.flutterwave_subaccount_service import FlutterwaveSubaccountError, FlutterwaveSubaccountService
from app.services.invoice_payment_service import PaymentInitError, start_invoice_payment
from tests.test_invoice_payment_service import _seed


@pytest.fixture(autouse=True)
def seller_splits_enabled(monkeypatch):
    monkeypatch.setattr(settings, "FLUTTERWAVE_SELLER_SPLITS_ENABLED", True)


@pytest.mark.asyncio
async def test_flutterwave_invoice_never_initializes_paystack(db_session, monkeypatch):
    issuer, invoice = _seed(db_session)
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "PAYSTACK_SECRET", None)
    with patch("httpx.AsyncClient") as paystack, patch("httpx.Client") as flutterwave:
        flutterwave.return_value.__enter__.return_value.post.return_value = Mock(
            status_code=200,
            json=Mock(return_value={"status": "success", "data": {"link": "https://checkout.flutterwave.com/fixture"}}),
        )
        with patch(
            "app.services.flutterwave_subaccount_service.FlutterwaveSubaccountService.ensure_subaccount",
            return_value="RS_fixture",
        ):
            result = await start_invoice_payment(db_session, invoice, issuer)
    paystack.assert_not_called()
    payload = flutterwave.return_value.__enter__.return_value.post.call_args.kwargs["json"]
    assert payload["currency"] == "NGN"
    assert "subaccounts" not in payload
    assert payload["payment_options"] == "banktransfer"
    transaction = db_session.query(PaymentTransaction).filter_by(reference=result["reference"]).one()
    assert transaction.provider.value == "flutterwave"
    assert transaction.payment_metadata["collector"] == "flutterwave"
    assert "settlement_subaccount" not in transaction.payment_metadata
    assert db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()


@pytest.fixture
def merchant_gateway(monkeypatch):
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    bank = Mock(return_value="044")
    monkeypatch.setattr("app.services.payouts.flutterwave.FlutterwavePayoutProvider._resolve_bank_code", bank)
    with patch("httpx.Client") as client:
        post = client.return_value.__enter__.return_value.post
        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.flutterwave.com/v3/subaccounts"),
            json={
                "status": "success",
                "data": {
                    "subaccount_id": "RS_fixture",
                    "account_number": "0123456789",
                    "account_bank": "044",
                },
            },
        )
        yield post


def test_merchant_mapping_is_confirmed_and_reused(db_session, merchant_gateway):
    issuer, _ = _seed(db_session)
    service = FlutterwaveSubaccountService(db_session)
    assert service.ensure_subaccount(issuer) == "RS_fixture"
    assert service.ensure_subaccount(issuer) == "RS_fixture"
    assert merchant_gateway.call_count == 1
    assert merchant_gateway.call_args.kwargs["json"]["split_type"] == "flat"
    assert merchant_gateway.call_args.kwargs["json"]["split_value"] == 0
    assert issuer.flutterwave_subaccount_active
    assert issuer.flutterwave_subaccount_bank_hash
    issuer.paystack_subaccount_active = False
    db_session.commit()
    assert issuer.online_payments_active
    assert db_session.query(models.User).filter(models.User.online_payments_active).count() == 1


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"status": "error"},
        {
            "status": "success",
            "data": {"subaccount_id": "RS_fixture", "account_number": "9999999999", "account_bank": "044"},
        },
        {
            "status": "success",
            "data": {"subaccount_id": "RS_fixture", "account_number": "0123456789", "account_bank": "999"},
        },
        {"status": "success", "data": {"subaccount_id": "", "account_number": "0123456789", "account_bank": "044"}},
    ],
)
def test_unconfirmed_merchant_mapping_never_enables_settlement(db_session, merchant_gateway, body):
    issuer, _ = _seed(db_session)
    merchant_gateway.return_value = httpx.Response(
        200,
        json=body,
        request=httpx.Request("POST", "https://api.flutterwave.com/v3/subaccounts"),
    )
    with pytest.raises(FlutterwaveSubaccountError, match="did not confirm"):
        FlutterwaveSubaccountService(db_session).ensure_subaccount(issuer)
    assert issuer.flutterwave_subaccount_code is None
    assert not issuer.flutterwave_subaccount_active


def test_failed_merchant_setup_does_not_retry_or_enable(db_session, merchant_gateway):
    issuer, _ = _seed(db_session)
    merchant_gateway.side_effect = httpx.ProxyError("fixture proxy unavailable")
    with pytest.raises(FlutterwaveSubaccountError, match="Could not confirm"):
        FlutterwaveSubaccountService(db_session).ensure_subaccount(issuer)
    assert merchant_gateway.call_count == 1
    assert not issuer.flutterwave_subaccount_active


def test_checkout_never_reenables_a_disabled_seller(db_session, merchant_gateway):
    issuer, _ = _seed(db_session)
    issuer.paystack_subaccount_active = False
    db_session.commit()
    with pytest.raises(FlutterwaveSubaccountError, match="not enabled"):
        FlutterwaveSubaccountService(db_session).ensure_subaccount(issuer, for_checkout=True)
    merchant_gateway.assert_not_called()


def test_direct_settlement_cannot_bypass_bank_change_freeze(db_session, merchant_gateway):
    issuer, _ = _seed(db_session)
    issuer.payout_frozen_until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)
    db_session.commit()
    with pytest.raises(FlutterwaveSubaccountError, match="cooldown"):
        FlutterwaveSubaccountService(db_session).ensure_subaccount(issuer, for_checkout=True)
    merchant_gateway.assert_not_called()


def test_changed_bank_never_reuses_old_split_destination(db_session, merchant_gateway):
    issuer, _ = _seed(db_session)
    service = FlutterwaveSubaccountService(db_session)
    service.ensure_subaccount(issuer)
    issuer.account_number = "9876543210"
    db_session.commit()
    merchant_gateway.return_value = httpx.Response(
        200,
        request=httpx.Request("POST", "https://api.flutterwave.com/v3/subaccounts"),
        json={
            "status": "success",
            "data": {
                "subaccount_id": "RS_newbank",
                "account_number": issuer.account_number,
                "account_bank": "044",
            },
        },
    )
    assert service.ensure_subaccount(issuer, for_checkout=True) == "RS_newbank"
    assert merchant_gateway.call_count == 2
    assert merchant_gateway.call_args.kwargs["json"]["account_number"] == "9876543210"


@pytest.mark.asyncio
async def test_flutterwave_hold_never_carries_a_seller_split(db_session, monkeypatch):
    issuer, invoice = _seed(db_session)
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "ESCROW_HOLD_BANK_TRANSFER_ONLY", True)
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "PAYSTACK_SECRET", None)
    with patch("httpx.Client") as client:
        client.return_value.__enter__.return_value.post.return_value = Mock(
            json=Mock(return_value={"status": "success", "data": {"link": "https://checkout.flutterwave.com/fixture"}}),
        )
        await start_invoice_payment(db_session, invoice, issuer, hold=True)
    payload = client.return_value.__enter__.return_value.post.call_args.kwargs["json"]
    assert payload["payment_options"] == "banktransfer"
    assert "subaccounts" not in payload
    assert issuer.flutterwave_subaccount_code is None


@pytest.mark.asyncio
async def test_missing_storefront_protection_never_creates_payable_transaction(db_session, monkeypatch):
    issuer, invoice = _seed(db_session)
    invoice.channel = "storefront"
    db_session.commit()
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    with patch(
        "app.services.flutterwave_subaccount_service.FlutterwaveSubaccountService.ensure_subaccount",
        side_effect=FlutterwaveSubaccountError("Unconfirmed bank"),
    ), patch("httpx.Client") as gateway, patch("httpx.AsyncClient") as paystack:
        with pytest.raises(PaymentInitError, match="Buyer protection"):
            await start_invoice_payment(db_session, invoice, issuer)
    gateway.assert_not_called()
    paystack.assert_not_called()
    assert db_session.query(PaymentTransaction).count() == 0


@pytest.mark.asyncio
async def test_obsolete_split_gate_does_not_change_the_existing_collector(db_session, monkeypatch):
    issuer, invoice = _seed(db_session)
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "FLUTTERWAVE_SELLER_SPLITS_ENABLED", False)
    monkeypatch.setattr(settings, "PAYSTACK_SECRET", "fixture-not-a-secret")
    with patch("httpx.Client") as flutterwave, patch("httpx.AsyncClient") as paystack:
        flutterwave.return_value.__enter__.return_value.post.return_value = Mock(
            status_code=200,
            json=Mock(
                return_value={"status": "success", "data": {"link": "https://checkout.flutterwave.com/fixture"}}
            ),
        )
        result = await start_invoice_payment(db_session, invoice, issuer)
    flutterwave.assert_called_once()
    paystack.assert_not_called()
    transaction = db_session.query(PaymentTransaction).filter_by(reference=result["reference"]).one()
    assert transaction.provider == PaymentProvider.FLUTTERWAVE


def test_flutterwave_activation_and_disable_do_not_require_paystack(client, db_session, monkeypatch, merchant_gateway):
    from app.core.security import create_access_token

    issuer, _ = _seed(db_session)
    issuer.paystack_subaccount_active = False
    issuer.paystack_subaccount_code = None
    db_session.commit()
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "PAYSTACK_SECRET", None)
    headers = {"Authorization": "Bearer " + create_access_token(str(issuer.id))}
    result = client.post("/invoices/enable-online-payments", headers=headers,
                         json={"accepted_terms": "online-collections-v1"})
    assert result.status_code == 200, result.text
    assert result.json()["subaccount_code"] is None
    db_session.refresh(issuer)
    assert issuer.online_payments_opt_in
    merchant_gateway.assert_not_called()
    assert client.get("/invoices/online-payments-status", headers=headers).json()["enabled"]
    assert client.get("/users/me", headers=headers).json()["online_payments_enabled"]
    assert client.post("/invoices/disable-online-payments", headers=headers).status_code == 200
    assert not client.get("/invoices/online-payments-status", headers=headers).json()["enabled"]


@pytest.mark.parametrize("approved", [False, True])
def test_foreign_card_claim_follows_flutterwave_not_paystack(db_session, monkeypatch, approved):
    from app.api.routes_invoice_public import _public_invoice_payload

    issuer, invoice = _seed(db_session)
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "PAYSTACK_SECRET", None)
    monkeypatch.setattr(settings, "FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED", approved)
    monkeypatch.setattr(settings, "ESCROW_HOLD_BANK_TRANSFER_ONLY", False)
    monkeypatch.setattr(settings, "PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED", not approved)
    result = _public_invoice_payload(invoice, issuer)
    assert result["online_payments_enabled"]
    # Provider approval never substitutes for the merchant's identity/business review.
    assert result["international_cards_available"] is False


@pytest.mark.parametrize("valid_split", [False, True])
def test_verified_split_completion_does_not_require_a_fake_escrow(db_session, monkeypatch, valid_split):
    from fastapi import HTTPException

    from app.api import routes_webhooks
    from app.services.collections.base import ChargeStatus

    issuer, invoice = _seed(db_session)
    transaction = PaymentTransaction(
        user_id=issuer.id,
        reference="INVPAY-split-test",
        amount=1100000,
        currency="NGN",
        plan_before="free",
        plan_after="free",
        provider=PaymentProvider.FLUTTERWAVE,
        status=PaymentStatus.PENDING,
        customer_email="buyer@example.test",
        payment_metadata={
            "invoice_id": invoice.invoice_id,
            "collector": "flutterwave",
            **({"settlement_mode": "seller_split", "settlement_subaccount": "RS_fixture"} if valid_split else {}),
        },
    )
    db_session.add(transaction)
    db_session.commit()
    collector = Mock()
    collector.verify_charge.return_value = ChargeStatus(
        status="successful", amount_kobo=1100000, currency="NGN", raw={}
    )
    monkeypatch.setattr("app.services.collections.get_collection_provider_named", lambda name: collector)
    service = Mock()
    service.get_public_invoice.return_value = (invoice, issuer)
    service.update_status.side_effect = lambda *a, **k: setattr(invoice, "status", "paid")
    monkeypatch.setattr("app.services.invoice_service.build_invoice_service", lambda db: service)
    event = {
        "event": "charge.completed",
        "data": {
            "tx_ref": transaction.reference,
            "status": "successful",
            "meta": {"invoice_id": "TAMPERED"},
        },
    }
    if not valid_split:
        with pytest.raises(HTTPException) as failure:
            routes_webhooks._handle_flutterwave_invoice_payment(event, db_session, None)
        assert failure.value.status_code == 503
        return
    assert routes_webhooks._handle_flutterwave_invoice_payment(event, db_session, None)["status"] == "success"
    assert invoice.status == "paid"
    assert transaction.status == PaymentStatus.SUCCESS
    assert db_session.query(models.StorefrontOrderEscrow).count() == 0
    assert routes_webhooks._handle_flutterwave_invoice_payment(event, db_session, None)["status"] == "duplicate"
