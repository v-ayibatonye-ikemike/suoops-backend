import json
from datetime import datetime, timedelta, timezone
from functools import partial
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from test_invoice_payment_service import _seed

from app.models.models import StorefrontOrderEscrow
from app.services import bitnob_checkout as checkout
from app.services import bitnob_disbursement as disbursement
from app.services import bitnob_live as live
from app.services import escrow_service, invoice_payment_service, merchant_payment_policy
from app.services.bitnob_bank import BankIntent
from app.utils.feature_gate import platform_fee_kobo


@pytest.fixture
def prepared(db_session, monkeypatch):
    issuer, invoice = _seed(db_session)
    invoice.currency, invoice.amount = "USDT", 10050
    db_session.commit()
    for key, value in {
        "ENV": "prod", "ESCROW_ENABLED": True, "BITNOB_LIVE_CHECKOUT_ENABLED": True,
        "BITNOB_LIVE_COMPANY_ID": "company", "BITNOB_LIVE_CLIENT_ID": "fixture",
        "BITNOB_LIVE_CLIENT_SECRET": SecretStr("client-secret"),
        "BITNOB_LIVE_WEBHOOK_SECRET": SecretStr("webhook-secret"),
    }.items():
        monkeypatch.setattr(checkout.settings, key, value)
    monkeypatch.setattr(merchant_payment_policy, "merchant_verified", lambda _: True)
    monkeypatch.setattr(invoice_payment_service, "merchant_uses_platform_balance", lambda _: True)
    monkeypatch.setattr(checkout, "create_ethereum_address", lambda *_: "0x" + "a" * 40)
    monkeypatch.setattr(checkout, "fetch_usdt_quote", Mock(side_effect=AssertionError))
    monkeypatch.setattr(checkout, "fetch_exact_input_quote", Mock(side_effect=AssertionError))
    row = checkout.prepare_checkout(db_session, invoice, issuer)
    assert checkout.public_status(row) == {
        "reference": row.reference, "state": "awaiting_deposit", "amount_kobo": 0,
        "estimated_usdt_units": 100_500_000, "address": row.address, "chain": "ethereum",
    }
    assert not db_session.query(StorefrontOrderEscrow).count()

    def deposit(units, expected="deposit_received"):
        event = live.EthereumUsdtDeposit(uuid4(), uuid4(), row.address, "0x" + "b" * 64, units)
        monkeypatch.setattr(checkout, "parse_confirmed_deposit", lambda *_: event)
        assert checkout.record_confirmed_deposit(db_session, b"", "") == expected

    return invoice, row, deposit


def test_cancel_unfunded_address_preserves_late_deposit(db_session, prepared):
    from app.services.invoice_service import build_invoice_service

    invoice, row, deposit = prepared
    service = build_invoice_service(db_session)
    ref, address = row.reference, row.address
    service.update_status(invoice.issuer_id, invoice.invoice_id, "cancelled")
    assert invoice.status == "cancelled" and row.reference == ref and row.address == address
    assert "address" not in checkout.public_status(row)
    with pytest.raises(ValueError):
        service.update_status(invoice.issuer_id, invoice.invoice_id, "pending")
    deposit(100_500_000, "deposit_review")
    assert invoice.status == "cancelled" and row.state == "deposit_review"
    assert not row.conversion


def test_cannot_cancel_after_partial_deposit(db_session, prepared):
    from app.services.invoice_service import build_invoice_service

    invoice, row, deposit = prepared
    deposit(1)
    with pytest.raises(ValueError):
        build_invoice_service(db_session).update_status(invoice.issuer_id, invoice.invoice_id, "cancelled")
    assert invoice.status == "pending" and row.state == "deposit_received"


@pytest.mark.parametrize("assess", [True, False])
def test_one_micro_short(db_session, prepared, assess):
    invoice, row, deposit = prepared
    deposit(100_499_999)
    if assess:
        assert checkout.assess_deposit(db_session, invoice.id) == "deposit_review"
    with pytest.raises(checkout.PaymentInitError):
        checkout.convert_reviewed_deposit(db_session, invoice.id, 5)
    assert row.state == "deposit_review" and not row.conversion and not row.amount_kobo


@pytest.mark.parametrize("extra", [0, 1, 2_000_000])
def test_verified_usdt_settlement(db_session, prepared, monkeypatch, extra):
    invoice, row, deposit = prepared
    deposit(100_500_000 + extra)
    assert checkout.assess_deposit(db_session, invoice.id) == "conversion_review"
    assert row.amount_kobo == 0
    orders = []
    credit = "150749.99"

    def provider(request):
        path = request.url.path
        if path == "/api/whoami":
            return httpx.Response(200, json={"data": {"environment": "live"}})
        if path == "/api/exchange-rates/conversions/order":
            return httpx.Response(200, json={"data": {
                "id": "order", "company_id": "company", "status": "completed",
                "from_currency": "USDT", "to_currency": "NGN", "from_amount": "100.5", "to_amount": credit,
            }})
        terms = json.loads(request.content)
        expected = {"base_currency": "USDT", "quote_currency": "NGN", "side": "SELL", "quantity": "100.50"}
        if path == "/api/trading/quotes":
            assert terms == expected
            return httpx.Response(200, json={"data": {"quote": {
                **terms, "id": "quote", "price": "1500",
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
                "exchange": {"send_currency": "USDT", "send_quantity": "100.5",
                             "receive_currency": "NGN", "receive_quantity": "150750.00"},
            }}})
        assert path == "/api/trading/orders"
        assert terms == {**expected, "quote_id": "quote", "price": "1500", "reference": "trade-" + row.reference}
        orders.append(terms)
        return httpx.Response(200, json={"data": {"order": {
            **terms, "id": "order", "status": "filled", "filled_quantity": "100.5", "remaining_quantity": "0",
        }}})

    for name in ("fetch_exact_input_quote", "execute_conversion", "verify_conversion_credit"):
        monkeypatch.setattr(checkout, name, partial(getattr(live, name), transport=httpx.MockTransport(provider)))
    review = partial(checkout.convert_reviewed_deposit, db_session, invoice.id, 5, expected_units=100_500_000)
    with pytest.raises(checkout.PaymentInitError, match="below"):
        review(minimum_kobo=15_075_001)
    assert not orders
    with monkeypatch.context() as risk:
        risk.setattr(escrow_service, "collection_limits", lambda *_: (150749, None))
        with pytest.raises(checkout.PaymentInitError, match="above"):
            review(minimum_kobo=15_075_000)
        assert not orders and not row.amount_kobo
    with pytest.raises(live.BitnobLiveError, match="expected NGN credit"):
        review(minimum_kobo=15_075_000)
    assert invoice.status == "pending" and not db_session.query(StorefrontOrderEscrow).count()
    assert row.conversion["surplus_units"] == extra and row.amount_kobo == 15_075_000
    credit = "150750"
    assert checkout.reconcile_conversion(db_session, invoice.id) == "ngn_settlement_review"
    assert invoice.status == "paid" and invoice.amount == 10050 and len(orders) == 1
    assert db_session.query(type(invoice).reporting_amount()).filter_by(id=invoice.id).scalar() == 150750
    escrow = db_session.query(StorefrontOrderEscrow).one()
    assert escrow.status == "held" and escrow.charge_reference == row.reference
    assert escrow.fee_kobo == invoice.platform_fee_kobo == platform_fee_kobo(150750)
    assert escrow.gross_kobo == escrow.payout_kobo + escrow.fee_kobo == row.amount_kobo
    assert checkout._protected_total(db_session, invoice, row.reference, funded=True) == row.amount_kobo
    bank = Mock()
    bank.verified_beneficiary.return_value = {"account_name": "Buyer"}
    bank.quote.side_effect = lambda ref, gross, _: BankIntent(ref, "q", "p", gross, gross - 5000, "digest")
    bank.status.return_value = "SUCCESS"
    monkeypatch.setattr(disbursement, "BitnobBank", lambda _: bank)
    refund = partial(
        disbursement.submit_approved_bank_transfer, db_session, invoice.id, action="refund",
        bank_code="123456", account_number="1234567890", ownership_evidence="support-123", reviewer_id=7,
    )
    with pytest.raises(checkout.PaymentInitError, match="entitlement"):
        refund(gross_kobo=row.amount_kobo + escrow.fee_kobo)
    refund(gross_kobo=row.amount_kobo)
    assert escrow.status == "refunded" and bank.quote.call_args.args[1] == 15_075_000


@pytest.mark.parametrize("sent,received", [("100.51", "150750"), ("100.50", "150750.001")])
def test_invalid_exchange_legs(sent, received):
    terms = live._sell_terms(100_500_000)
    quote = {
        **terms, "id": "test", "price": "1500",
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
        "exchange": {"send_currency": "USDT", "send_quantity": sent,
                     "receive_currency": "NGN", "receive_quantity": received},
    }
    with pytest.raises(live.BitnobLiveError):
        live._parse_quote({"quote": quote}, 0, terms)
