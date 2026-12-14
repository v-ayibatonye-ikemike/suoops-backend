import datetime as dt
from unittest.mock import Mock, patch

import httpx
import pytest

from app.core.config import settings
from app.models.payment_models import PaymentProvider, PaymentStatus, PaymentTransaction
from app.services.collections.base import ChargeStatus, CollectionError
from app.services.flutterwave_settlements import settled_charges
from tests.test_escrow import offline_bank  # noqa: F401
from tests.test_escrow_batch_payout import _fake_provider
from tests.test_invoice_payment_service import _seed


def _response(body):
    return httpx.Response(200, json=body, request=httpx.Request("GET", "https://api.flutterwave.com/v3/settlements"))


@pytest.mark.parametrize(
    "change,expected",
    [
        ({}, True),
        ({"destination": "wallet"}, True),
        ({"status": "pending"}, False),
        ({"destination": "bank"}, False),
        ({"destination": None}, False),
        ({"currency": "USD"}, False),
    ],
)
def test_requires_completed_ngn_platform_balance_settlement(monkeypatch, change, expected):
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    listing = {
        "status": "success",
        "meta": {"page_info": {"total_pages": 1}},
        "data": [
            {"id": 11, "status": "completed", "currency": "NGN"},
        ],
    }
    detail = {
        "id": 11,
        "status": "completed",
        "currency": "NGN",
        "destination": "autowallet",
        "transactions": [
            {
                "id": 17,
                "tx_ref": "INVPAY-fixture",
                "currency": "NGN",
                "status": "successful",
                "subaccount_settlement": 0,
            },
        ],
        **change,
    }
    with patch("httpx.Client") as client:
        client.return_value.__enter__.return_value.get.side_effect = [
            _response(listing),
            _response({"status": "success", "data": detail}),
        ]
        result = settled_charges(dt.date(2026, 12, 1), dt.date(2026, 12, 12))
    assert (("INVPAY-fixture", "17") in result) is expected
    assert ("INVPAY-fixture", "18") not in result


def test_settlement_transport_failure_is_explicit_and_never_retries_direct(monkeypatch):
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    with patch("httpx.Client", side_effect=httpx.ConnectError("proxy unavailable")) as client:
        with pytest.raises(CollectionError, match="unavailable"):
            settled_charges(dt.date(2026, 12, 1), dt.date(2026, 12, 12))
    client.assert_called_once()


@pytest.mark.parametrize(
    "meta",
    [None, {}, {"page_info": None}, {"page_info": {"total_pages": "2"}}, {"page_info": {"total_pages": 51}}],
)
def test_settlement_rejects_unconfirmed_pagination(monkeypatch, meta):
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    with patch("httpx.Client") as client:
        client.return_value.__enter__.return_value.get.return_value = _response(
            {"status": "success", "meta": meta, "data": []}
        )
        with pytest.raises(CollectionError, match="pagination"):
            settled_charges(dt.date(2026, 12, 1), dt.date(2026, 12, 12))


def test_settlement_reads_every_declared_page(monkeypatch):
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    pages = [
        _response({"status": "success", "meta": {"page_info": {"total_pages": 2}}, "data": []}),
        _response(
            {
                "status": "success",
                "meta": {"page_info": {"total_pages": 2}},
                "data": [{"id": 11, "status": "completed", "currency": "NGN"}],
            }
        ),
        _response(
            {
                "status": "success",
                "data": {
                    "id": 11,
                    "status": "completed",
                    "currency": "NGN",
                    "destination": "autowallet",
                    "transactions": [
                        {
                            "id": 17,
                            "tx_ref": "INVPAY-page-two",
                            "status": "successful",
                            "currency": "NGN",
                            "subaccount_settlement": 0,
                        }
                    ],
                },
            }
        ),
    ]
    with patch("httpx.Client") as client:
        get = client.return_value.__enter__.return_value.get
        get.side_effect = pages
        result = settled_charges(dt.date(2026, 12, 1), dt.date(2026, 12, 12))
    assert result == {("INVPAY-page-two", "17"): 11}
    assert [call.kwargs["params"]["page"] for call in get.call_args_list[:2]] == [1, 2]


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("rail", ["paystack", "flutterwave"])
def test_card_payout_waits_for_matching_provider_settlement(db_session, monkeypatch, batch, rail):
    from app.services import escrow_service as es

    issuer, invoice = _seed(db_session)
    escrow = es.create_order_escrow(
        db_session,
        invoice=invoice,
        seller=issuer,
        gross_naira=invoice.amount,
        customer_lat=None,
        customer_lng=None,
        no_delivery=True,
        checkout_fee_kobo=0,
    )
    reference = "INVPAY-settlement-fixture"
    escrow.status = "held"
    escrow.charge_reference = reference
    escrow.settle_at = escrow.release_due_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
    transaction = PaymentTransaction(
        user_id=issuer.id,
        reference=reference,
        amount=int(invoice.amount * 100),
        currency="NGN",
        provider=PaymentProvider.PAYSTACK if rail == "paystack" else PaymentProvider.FLUTTERWAVE,
        status=PaymentStatus.SUCCESS,
        plan_before="free",
        plan_after="free",
        customer_email="fixture@example.com",
        payment_metadata={
            "collector": rail,
            "requires_provider_settlement": True,
            "provider_transaction_id": "17",
        },
    )
    db_session.add(transaction)
    db_session.commit()
    provider = _fake_provider()
    provider.name = rail
    monkeypatch.setattr("app.services.payouts.get_payout_provider_named", lambda name: provider)
    evidence = {}
    monkeypatch.setattr(f"app.services.{rail}_settlements.settled_charges", lambda *args: evidence)

    def release():
        return (
            es.release_seller_batch(db_session, [escrow], provider_name=rail)
            if batch
            else es.release_escrow(
                db_session,
                escrow,
            )
        )

    assert not release()
    assert not provider.sent and escrow.transfer_reference is None
    amount = (transaction.amount,) if rail == "paystack" else ()
    evidence[(reference, "18", *amount)] = 11
    if rail == "paystack":
        evidence[(reference, "17", transaction.amount - 1)] = 11
    assert not release()
    assert not provider.sent
    evidence[(reference, "17", *amount)] = 11
    assert release()
    assert len(provider.sent) == 1
    assert provider.sent[0][1] == int(invoice.amount * 100)
    assert transaction.payment_metadata["provider_settlement_confirmed"] is True
    assert transaction.payment_metadata["provider_settlement_id"] == 11
    assert escrow.status == "released"


@pytest.mark.parametrize("method,required", [("card", True), ("banktransfer", False), (None, True)])
def test_webhook_uses_verified_payment_method_not_event_claims(db_session, monkeypatch, method, required):
    from app.api import routes_webhooks

    issuer, invoice = _seed(db_session)
    transaction = PaymentTransaction(
        user_id=issuer.id,
        reference="INVPAY-verified-method",
        amount=int(invoice.amount * 100),
        currency="NGN",
        provider=PaymentProvider.FLUTTERWAVE,
        status=PaymentStatus.PENDING,
        plan_before="free",
        plan_after="free",
        customer_email="fixture@example.com",
        payment_metadata={
            "invoice_id": invoice.invoice_id,
            "collector": "flutterwave",
            "requires_provider_settlement": True,
        },
    )
    db_session.add(transaction)
    db_session.commit()
    provider = Mock()
    provider.verify_charge.return_value = ChargeStatus(
        status="successful",
        amount_kobo=transaction.amount,
        currency="NGN",
        provider_tx_id="17",
        raw={"data": {"payment_type": method}},
    )
    monkeypatch.setattr("app.services.collections.get_collection_provider_named", lambda name: provider)
    monkeypatch.setattr(routes_webhooks, "_record_webhook", lambda *args: False)
    monkeypatch.setattr(routes_webhooks, "_finalize_invoice_payment", lambda *args, **kwargs: {"status": "success"})
    routes_webhooks._handle_flutterwave_invoice_payment(
        {
            "event": "charge.completed",
            "data": {"tx_ref": transaction.reference, "status": "successful", "payment_type": "banktransfer"},
        },
        db_session,
        None,
    )
    assert transaction.payment_metadata["provider_transaction_id"] == "17"
    assert transaction.payment_metadata["requires_provider_settlement"] is required
