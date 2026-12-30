"""Regression tests for the invoice / storefront online-payment path."""

import datetime as dt
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.models import models
from app.models.payment_models import PaymentStatus, PaymentTransaction
from app.services.invoice_payment_service import PaymentInitError, reserve_bitnob_checkout, start_invoice_payment


def _seed(db):
    issuer = models.User(
        phone="+2348160000000",
        name="Owner",
        business_name="Owner Biz",
        bank_name="Opay",
        account_number="0123456789",
        account_name="OWNER",
        paystack_subaccount_active=True,
        online_terms_v1_at=models.utcnow(),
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


@pytest.mark.parametrize("amount,fee", [
    (10000, 5000), (150000, 5000), (500000, 5000), (500050, 5001), (20000000, 100000),
    (99999999, 100000), (100000000, 200000), (100000001, 200000), (500000000, 200000),
])
def test_online_invoice_rate(amount, fee):
    from app.utils.invoice_delivery import online_invoice_fee

    assert online_invoice_fee(amount) == fee


@pytest.mark.parametrize("count,manual,online,high", [
    (14, 20000, 100000, 200000), (15, 10000, 75000, 150000),
    (29, 10000, 75000, 150000), (30, 5000, 60000, 120000),
    (44, 5000, 60000, 120000), (45, 5000, 45000, 90000),
    (59, 5000, 45000, 90000), (60, 5000, 30000, 60000),
    (74, 5000, 30000, 60000), (75, 5000, 15000, 30000),
    (89, 5000, 15000, 30000), (90, 5000, 5000, 5000), (150, 5000, 5000, 5000),
])
def test_monthly_fee_bands(count, manual, online, high):
    from app.utils.feature_gate import platform_fee_kobo
    from app.utils.invoice_delivery import online_invoice_fee

    assert platform_fee_kobo(200000, "manual", paid_count=count) == manual
    assert platform_fee_kobo(75000, "manual", paid_count=count) == max(5000, manual * 3 // 4)
    assert online_invoice_fee(99999999, paid_count=count) == online
    assert online_invoice_fee(100000000, paid_count=count) == high
    assert online_invoice_fee(5000000, paid_count=count) == max(5000, online // 2)
    assert online_invoice_fee(10000, paid_count=count) == 5000
    assert platform_fee_kobo(100000, "storefront", paid_count=count) == 200000


def test_lagos_month_counts_only_cleared_business_sales(db_session):
    from app.utils.feature_gate import paid_this_month

    issuer, existing = _seed(db_session)
    other = models.User(name="Another owner")
    db_session.add(other)
    db_session.flush()
    start = dt.datetime(2026, 12, 31, 23, tzinfo=dt.timezone.utc)
    specs = [
        {}, {"channel": "quick_sale"}, {"channel": "dashboard", "payment_review_status": "approved"},
        {"paid_at": start - dt.timedelta(seconds=1)}, {"channel": "storefront"}, {"invoice_type": "expense"},
        {"issuer_id": other.id}, {"payment_review_status": "pending"}, {"payment_review_status": "rejected"},
        {"status": "refunded"}, {"status": "awaiting_confirmation"}, {"status": "pending"}, {"status": "draft"},
        {"paid_at": None}, {}, {},
    ]
    for index, overrides in enumerate(specs):
        fields = dict(invoice_id=f"V-{index}", issuer_id=issuer.id, customer_id=existing.customer_id,
                      amount=1000, status="paid", paid_at=start, invoice_type="revenue")
        row = models.Invoice(**(fields | overrides))
        db_session.add(row)
        db_session.flush()
        if index in (14, 15):
            db_session.add(models.StorefrontOrderEscrow(
                invoice_id=row.id, seller_id=issuer.id, status="refunded" if index == 14 else "held",
                held_for_review=index == 15,
            ))
    db_session.commit()
    assert paid_this_month(db_session, issuer.id, now=start) == 3
    assert paid_this_month(db_session, issuer.id, now=start + dt.timedelta(days=31)) == 0


def _paid_sales(db, issuer, customer_id, count):
    for index in range(count):
        db.add(models.Invoice(
            invoice_id=f"PAID-{index}", issuer_id=issuer.id, customer_id=customer_id,
            amount=1000, status="paid", paid_at=dt.datetime.now(dt.timezone.utc), invoice_type="revenue",
        ))
    db.commit()


def test_quick_sale_crosses_threshold_before_next_manual_debit(db_session):
    from app.api.routes_invoice import get_invoice_quota
    from app.services.invoice_service import build_invoice_service

    issuer, existing = _seed(db_session)
    issuer.online_terms_v1_at = None
    issuer.wallet_balance_kobo = 30000
    _paid_sales(db_session, issuer, existing.customer_id, 14)
    service = build_invoice_service(db_session)
    sale = service.create_invoice(issuer.id, {
        "customer_name": "Walk-in", "channel": "quick_sale", "payment_method": "cash",
        "amount": 100000, "source_message_key": "quick-sale:threshold",
    }, settle_paid=True)
    assert sale.platform_fee_kobo == 20000 and sale.pricing_paid_count == 14
    assert get_invoice_quota(issuer.id, issuer.id, db_session).paid_this_month == 15
    invoice = service.create_invoice(issuer.id, {"customer_name": "Buyer", "amount": 100000})
    assert invoice.platform_fee_kobo == 10000 and invoice.pricing_paid_count == 15
    assert issuer.wallet_balance_kobo == 0


@pytest.mark.asyncio
async def test_online_checkout_keeps_creation_discount_after_count_changes(db_session):
    from app.services.invoice_service import build_invoice_service

    issuer, existing = _seed(db_session)
    _paid_sales(db_session, issuer, existing.customer_id, 15)
    invoice = build_invoice_service(db_session).create_invoice(
        issuer.id, {"customer_name": "Buyer", "amount": 100000},
    )
    assert invoice.pricing_paid_count == 15 and invoice.online_fee_kobo == 75000
    db_session.query(models.Invoice).filter_by(invoice_id="PAID-0").one().status = "refunded"
    db_session.commit()
    with patch("httpx.AsyncClient") as client:
        response = Mock()
        response.json.return_value = {"status": True, "data": {"authorization_url": "https://paystack.test/pay"}}
        post = AsyncMock(return_value=response)
        client.return_value.__aenter__.return_value.post = post
        await start_invoice_payment(db_session, invoice, issuer)
        assert post.call_args.kwargs["json"]["transaction_charge"] == 75000


def test_new_online_sale_minimum(db_session):
    from app.services.invoice_service import build_invoice_service

    issuer, _ = _seed(db_session)
    svc = build_invoice_service(db_session)
    with pytest.raises(ValueError, match="Minimum sale amount is ₦100"):
        svc.create_invoice(issuer.id, {"customer_name": "Buyer", "amount": Decimal("99.99")})
    with patch.object(svc, "_generate_pdf", return_value=None):
        invoice = svc.create_invoice(issuer.id, {"customer_name": "Buyer", "amount": Decimal("100")})
    assert invoice.online_fee_kobo == 5000
    assert invoice.platform_fee_kobo == 0


def _new_online(db):
    from app.services.invoice_service import build_invoice_service

    issuer, _ = _seed(db)
    issuer.wallet_balance_kobo = 0
    issuer.invoice_balance = 0
    db.commit()
    svc = build_invoice_service(db)
    with patch.object(svc, "_generate_pdf", return_value=None):
        invoice = svc.create_invoice(issuer.id, {
            "customer_name": "Example", "amount": Decimal("1500.00"), "currency": "NGN",
            "lines": [{"description": "Design", "unit_price": Decimal("1500.00"), "quantity": 1}],
        })
    assert invoice.status == "pending"
    assert invoice.online_fee_kobo == 5000
    assert invoice.platform_fee_kobo == issuer.wallet_balance_kobo == 0
    return svc, issuer, invoice


@pytest.mark.parametrize("legacy", [True, False])
def test_paused_links_stay_private_and_new_manual_sales_exceed_online_limits(db_session, legacy):
    from app.api.routes_invoice_public import _public_invoice_payload

    svc, issuer, invoice = _new_online(db_session)
    issuer.online_terms_v1_at = None
    issuer.wallet_balance_kobo = 100_000
    if legacy:
        invoice.online_fee_kobo = None
        invoice.legacy_bank_hidden = True
    db_session.commit()
    payload = _public_invoice_payload(invoice, issuer, db_session)
    assert payload["online_only"] and not payload["online_payments_enabled"]
    assert payload["account_number"] is None and payload["bank_name"] is None
    assert not payload["crypto_assets"]
    amount = Decimal("1500000.00")
    with patch.object(svc, "_generate_pdf", return_value=None):
        manual = svc.create_invoice(issuer.id, {
            "customer_name": "Manual", "amount": amount, "currency": "NGN",
            "lines": [{"description": "Order", "unit_price": amount, "quantity": 1}],
        })
    assert manual.online_fee_kobo is None and not manual.legacy_bank_hidden
    assert issuer.wallet_balance_kobo == 80_000


def test_online_only_survives_settings_and_cancellation(db_session):
    svc, issuer, invoice = _new_online(db_session)
    issuer.paystack_subaccount_active = False
    db_session.commit()
    for status in ("paid", "awaiting_confirmation"):
        with pytest.raises(ValueError, match="verified online"):
            svc.update_status(issuer.id, invoice.invoice_id, status, force=True)
    # An issued invoice's fee is earned: cancelling needs the wallet fee and never refunds it.
    with pytest.raises(ValueError, match="Top up your wallet"):
        svc.update_status(issuer.id, invoice.invoice_id, "cancelled")
    issuer.wallet_balance_kobo = 5_000
    db_session.commit()
    svc.update_status(issuer.id, invoice.invoice_id, "cancelled")
    assert invoice.platform_fee_kobo == 5_000 and issuer.wallet_balance_kobo == 0
    with pytest.raises(ValueError, match="closed"):
        svc.update_status(issuer.id, invoice.invoice_id, "pending")


@pytest.mark.asyncio
@pytest.mark.parametrize("amount,locked_fee", [
    ("1500", 1500), ("1500", 5000), ("200000", 100_000), ("200000", 200_000),
])
async def test_current_and_previously_issued_fees_remain_payable(db_session, amount, locked_fee):
    issuer, invoice = _seed(db_session)
    invoice.amount = Decimal(amount)
    invoice.online_fee_kobo = locked_fee
    db_session.commit()
    with patch("httpx.AsyncClient") as client:
        response = Mock()
        response.json.return_value = {"status": True, "data": {"authorization_url": "https://paystack.test/pay"}}
        post = AsyncMock(return_value=response)
        client.return_value.__aenter__.return_value.post = post
        await start_invoice_payment(db_session, invoice, issuer)
        assert post.call_args.kwargs["json"]["transaction_charge"] == locked_fee


@pytest.mark.asyncio
async def test_success_invoice_split_retries_and_cancellation(db_session):
    svc, issuer, invoice = _new_online(db_session)
    invoice.customer.email = "buyer@example.com"
    db_session.commit()
    with patch("httpx.AsyncClient") as client:
        response = Mock()
        response.json.return_value = {"status": True, "data": {"authorization_url": "https://paystack.test/pay"}}
        post = AsyncMock(return_value=response)
        client.return_value.__aenter__.return_value.post = post
        first = await start_invoice_payment(db_session, invoice, issuer, bank_transfer_only=True)
        again = await start_invoice_payment(db_session, invoice, issuer, bank_transfer_only=True)
        assert first["reference"] == again["reference"]
        post.assert_awaited_once()
        assert post.call_args.kwargs["json"]["transaction_charge"] == 5000
        assert post.call_args.kwargs["json"]["amount"] == 150000
    with pytest.raises(ValueError, match="payment in progress. Try again in 30 minutes"):
        svc.update_status(issuer.id, invoice.invoice_id, "cancelled")
    assert invoice.platform_fee_kobo == 0
    for _ in range(2):
        svc.update_status(issuer.id, invoice.invoice_id, "paid", via_online=True)
        assert invoice.platform_fee_kobo == 5000
        assert issuer.wallet_balance_kobo == 0


def test_invoice_quota_returns_exact_wallet_only_to_owner(db_session):
    from app.api.routes_invoice import get_invoice_quota

    issuer, _ = _seed(db_session)
    issuer.wallet_balance_kobo = 24999
    db_session.commit()
    quota = get_invoice_quota(issuer.id, issuer.id, db_session)
    assert quota.can_create
    assert quota.model_dump()["wallet_balance_kobo"] == 24999
    assert get_invoice_quota(issuer.id + 1, issuer.id, db_session).wallet_balance_kobo is None


@pytest.mark.asyncio
@pytest.mark.parametrize("paid_count,fee", [(None, 11000), (15, 8250), (90, 5000)])
async def test_bitnob_reservation_excludes_existing_checkout(db_session, monkeypatch, paid_count, fee):
    from app.services import invoice_payment_service as payments

    issuer, invoice = _seed(db_session)
    invoice.pricing_paid_count = paid_count
    invoice.online_fee_kobo = fee
    db_session.commit()
    monkeypatch.setattr(payments.settings, "ENV", "prod")
    monkeypatch.setattr(payments.settings, "ESCROW_ENABLED", True)
    monkeypatch.setattr(payments.settings, "BITNOB_LIVE_CHECKOUT_ENABLED", True)
    monkeypatch.setattr(payments, "merchant_uses_platform_balance", lambda _: True)
    with patch("app.services.merchant_payment_policy.merchant_verified", return_value=True):
        reference = reserve_bitnob_checkout(db_session, invoice, issuer, deposit_rate=Decimal("1500"))
        assert reserve_bitnob_checkout(db_session, invoice, issuer) == reference
    escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
    assert escrow.payout_kobo == 1100000 - fee
    assert escrow.fee_kobo == 0
    from app.services.invoice_service import build_invoice_service

    with pytest.raises(ValueError, match="crypto checkout is open"):
        build_invoice_service(db_session).update_status(issuer.id, invoice.invoice_id, "cancelled")
    with patch("app.services.collections.get_collection_provider_named") as provider:
        with pytest.raises(PaymentInitError, match="reserved for USDT"):
            await start_invoice_payment(db_session, invoice, issuer)
    provider.assert_not_called()
    assert db_session.query(PaymentTransaction).count() == 0


@pytest.mark.asyncio
async def test_bitnob_does_not_replace_a_prior_card_attempt(db_session, monkeypatch):
    from app.services import invoice_payment_service as payments

    issuer, invoice = _seed(db_session)
    with patch("httpx.AsyncClient") as client:
        response = Mock()
        response.json.return_value = {"status": True, "data": {"authorization_url": "https://paystack.test/pay"}}
        client.return_value.__aenter__.return_value.post = AsyncMock(return_value=response)
        await start_invoice_payment(db_session, invoice, issuer)
    monkeypatch.setattr(payments.settings, "ENV", "prod")
    monkeypatch.setattr(payments.settings, "ESCROW_ENABLED", True)
    monkeypatch.setattr(payments.settings, "BITNOB_LIVE_CHECKOUT_ENABLED", True)
    monkeypatch.setattr(payments, "merchant_uses_platform_balance", lambda _: True)
    with patch("app.services.merchant_payment_policy.merchant_verified", return_value=True):
        with pytest.raises(PaymentInitError, match="Another payment has already started"):
            reserve_bitnob_checkout(db_session, invoice, issuer)
    assert invoice.bitnob_checkout_reference is None


@pytest.mark.parametrize("required_units,state", [(1_200_000, "conversion_review"), (1_500_000, "deposit_review")])
def test_bitnob_persists_one_deposit_and_uses_fresh_quote(client, db_session, monkeypatch, required_units, state):
    import hashlib
    import hmac
    import json
    from uuid import uuid4

    from pydantic import SecretStr

    from app.services import bitnob_checkout, bitnob_disbursement, invoice_payment_service
    from app.services.bitnob_bank import BankIntent
    from app.services.bitnob_live import BitnobLiveError, UsdtQuote

    issuer, invoice = _seed(db_session)
    for key, value in {
        "ENV": "prod", "ESCROW_ENABLED": True, "BITNOB_LIVE_CHECKOUT_ENABLED": True,
        "BITNOB_LIVE_COMPANY_ID": "fixture", "BITNOB_LIVE_CLIENT_ID": "fixture",
        "BITNOB_LIVE_CLIENT_SECRET": SecretStr("client-secret"),
        "BITNOB_LIVE_WEBHOOK_SECRET": SecretStr("webhook-secret"),
    }.items():
        monkeypatch.setattr(bitnob_checkout.settings, key, value)
    monkeypatch.setattr(invoice_payment_service, "merchant_uses_platform_balance", lambda _: True)
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=10)
    quote = Mock(side_effect=[
        UsdtQuote("fresh", 1_100_000, required_units, expires),
        UsdtQuote("approved", 1_100_000, 1_100_000, expires, "0.0001"),
    ])
    address = Mock(return_value="0x" + "a" * 40)
    monkeypatch.setattr(bitnob_checkout, "fetch_usdt_quote", quote)
    monkeypatch.setattr(bitnob_checkout, "fetch_deposit_rate", lambda *_: Decimal("1500"))
    monkeypatch.setattr(bitnob_checkout, "create_ethereum_address", address)
    with patch("app.services.merchant_payment_policy.merchant_verified", return_value=True):
        checkout = bitnob_checkout.prepare_checkout(db_session, invoice, issuer)
        assert bitnob_checkout.prepare_checkout(db_session, invoice, issuer).reference == checkout.reference
    address.assert_called_once()
    quote.assert_not_called()
    assert checkout.estimated_units == 7_333_334
    raw = json.dumps({
        "event": "deposit.success", "event_id": str(uuid4()), "data": {
            "transaction_id": str(uuid4()), "address": checkout.address, "hash": "0x" + "b" * 64,
            "chain": "ethereum", "currency": "USDT", "fee": "0", "amount": "1200000",
        },
    }).encode()
    signature = hmac.new(b"webhook-secret", raw, hashlib.sha512).hexdigest()
    assert client.post("/webhooks/bitnob", content=raw).status_code == 400
    for _ in range(2):
        response = client.post("/webhooks/bitnob", content=raw, headers={"x-bitnob-signature": signature})
        assert response.status_code == 200
        assert response.json() == {"status": "recorded"}
    assert db_session.query(models.BitnobLiveDeposit).count() == 1
    assert bitnob_checkout.assess_deposit(db_session, invoice.id) == state
    assert quote.call_count == 1
    verify_credit = Mock()
    monkeypatch.setattr(bitnob_checkout, "verify_conversion_credit", verify_credit)

    def execute(_config, reference, approved_quote):
        persisted = db_session.get(models.BitnobLiveCheckout, invoice.id, populate_existing=True)
        assert persisted.state == "conversion_pending"
        assert persisted.conversion["reference"] == reference
        assert approved_quote.required_units == 1_100_000
        return "bitnob-order"

    submit = Mock(side_effect=execute)
    monkeypatch.setattr(bitnob_checkout, "execute_conversion", submit)
    if state == "conversion_review":
        assert bitnob_checkout.convert_reviewed_deposit(db_session, invoice.id, 7) == "ngn_settlement_review"
        assert checkout.conversion["surplus_units"] == 100_000
        verify_credit.assert_called_once()
        submit.assert_called_once()
    with pytest.raises(PaymentInitError, match="no unclaimed"):
        bitnob_checkout.convert_reviewed_deposit(db_session, invoice.id, 7)
    assert submit.call_count == (1 if state == "conversion_review" else 0)
    assert invoice.status == ("paid" if state == "conversion_review" else "pending")
    if state == "conversion_review":
        from app.services.escrow_service import EscrowError, payout_rail_for, refund_escrow, release_escrow

        escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
        assert escrow.status == "held" and payout_rail_for(db_session, escrow) == "bitnob"
        with pytest.raises(EscrowError, match="dedicated settlement"):
            release_escrow(db_session, escrow)
        with pytest.raises(EscrowError, match="dedicated settlement"):
            refund_escrow(db_session, escrow)
        with pytest.raises(PaymentInitError, match="buyer protection"):
            bitnob_disbursement.submit_approved_bank_transfer(
                db_session, invoice.id, action="release", bank_code=None, account_number=None,
                ownership_evidence="support-123", gross_kobo=escrow.payout_kobo, reviewer_id=7,
            )
        bank = Mock()
        bank.verified_beneficiary.return_value = {"account_name": "Buyer"}
        bank.quote.side_effect = lambda ref, gross, _: BankIntent(
            ref, "quote", "payout", gross, gross - 5_000, "beneficiary-digest",
        )
        bank.finalize.side_effect = BitnobLiveError("Ambiguous finalization.")
        bank.status.return_value = "SUCCESS"
        monkeypatch.setattr(bitnob_disbursement, "BitnobBank", lambda _: bank)
        decision = {
            "action": "refund", "bank_code": "123456", "account_number": "1234567890",
            "ownership_evidence": "support-123", "gross_kobo": 1_100_000, "reviewer_id": 7,
        }
        with pytest.raises(BitnobLiveError, match="Ambiguous"):
            bitnob_disbursement.submit_approved_bank_transfer(db_session, invoice.id, **decision)
        assert checkout.bank_transfer["intent"]["payout_id"] == "payout"
        with pytest.raises(PaymentInitError, match="must be reconciled"):
            bitnob_disbursement.submit_approved_bank_transfer(db_session, invoice.id, **decision)
        assert bitnob_disbursement.reconcile_bank_transfer(db_session, invoice.id) == "bank_transfer_confirmed"
        escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
        assert escrow.status == "refunded"
        assert invoice.status == "paid"
        bank.finalize.assert_called_once()
        bank.status.assert_called_once()


@pytest.mark.parametrize("gross", [1_999_999, 2_000_000, 3_123_456])
def test_bitnob_surplus_uses_one_intent_even_when_submission_times_out(db_session, monkeypatch, gross):
    from app.services import bitnob_surplus as surplus

    _, invoice = _seed(db_session)
    invoice_id = invoice.id
    invoice.status = "paid"
    reference = "SUOOPS-USDT-" + "a" * 32
    invoice.bitnob_checkout_reference = reference
    destination = "0x" + "b" * 40
    transaction_id = "019a3b60-7da6-75c8-9091-3c4d5e6f7a80"
    row = models.BitnobLiveCheckout(
        invoice_id=invoice_id, reference=reference, amount_kobo=1_100_000,
        address="0x" + "a" * 40, state="bank_transfer_confirmed",
        conversion={"transaction_id": "deposit", "units": 8_000_000, "surplus_units": gross},
        bank_transfer={"action": "release"},
    )
    db_session.add(row)
    db_session.flush()
    db_session.add(models.BitnobLiveDeposit(
        transaction_id="deposit", event_id="event", invoice_id=invoice_id,
        tx_hash="0x" + "c" * 64, units=8_000_000 + gross,
    ))
    db_session.commit()
    monkeypatch.setattr(surplus.settings, "ENV", "prod")
    monkeypatch.setattr(surplus.settings, "BITNOB_SURPLUS_WITHDRAWALS_ENABLED", True)
    provider = Mock(side_effect=surplus.BitnobLiveError("Timed out"))
    monkeypatch.setattr(surplus, "_provider", provider)

    def approve():
        return surplus.submit_surplus_refund(
            db_session, invoice_id, address=destination, expected_units=gross,
            evidence="support/case-123", reviewer_id=17,
        )

    if gross < 2_000_000:
        with pytest.raises(PaymentInitError):
            approve()
        provider.assert_not_called()
        assert row.surplus_refund is None
        assert row.conversion["surplus_units"] == gross
        return

    with pytest.raises(surplus.BitnobLiveError):
        approve()
    with pytest.raises(PaymentInitError):
        approve()
    provider.assert_called_once_with("POST", "/api/withdrawals", {
        "reference": f"surplus-{reference}", "currency": "USDT", "chain": "ethereum",
        "amount": str(gross - 1_000_000), "to_address": destination, "description": "Invoice surplus refund",
    })
    provider.side_effect = None
    settled = {
        "reference": f"surplus-{reference}", "currency": "USDT", "amount": str(gross - 1_000_000),
        "side": "Debit", "state": "SETTLED", "fee": "1000000", "transaction_id": transaction_id,
        "metadata": {"chain": "ethereum", "address": destination, "tx_hash": "0x" + "d" * 64},
    }
    for changed in (
        {"fee": "1000001"}, {"metadata": {**settled["metadata"], "address": "0x" + "e" * 40}}, {"metadata": {}},
    ):
        provider.return_value = {**settled, **changed}
        with pytest.raises(surplus.BitnobLiveError):
            surplus.reconcile_surplus_refund(db_session, invoice_id)
        assert row.surplus_refund["state"] == "pending"
    provider.return_value = settled
    assert surplus.reconcile_surplus_refund(db_session, invoice_id) == "refunded"
    provider.assert_called_with("GET", f"/api/transactions/surplus-{reference}")
    provider.reset_mock()
    assert surplus.reconcile_surplus_refund(db_session, invoice_id) == "refunded"
    provider.assert_not_called()
    assert row.bank_transfer == {"action": "release"}
    assert row.state == "bank_transfer_confirmed"
    assert invoice.status == "paid"


@pytest.mark.parametrize("tier,order,held", [("basic", 200000, 500000), ("identity", 400000, 1000000)])
def test_collection_limit_boundaries(db_session, tier, order, held):
    from app.services.escrow_service import collection_limit_error, create_order_escrow, remaining_collection_kobo

    user, invoice = _seed(db_session)
    with patch("app.services.merchant_payment_policy.merchant_tier", return_value=tier):
        assert collection_limit_error(db_session, user, order * 100) is None
        assert collection_limit_error(db_session, user, order * 100 + 1)
        assert remaining_collection_kobo(db_session, user, held) == held * 100
        create_order_escrow(
            db_session, invoice=invoice, seller=user, gross_naira=Decimal(held - order),
            customer_lat=None, customer_lng=None, no_delivery=True, checkout_fee_kobo=0,
        )
        db_session.commit()
        assert collection_limit_error(db_session, user, order * 100) is None
        escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
        escrow.gross_kobo += 1
        db_session.commit()
        assert remaining_collection_kobo(db_session, user, held) == order * 100 - 1
        assert collection_limit_error(db_session, user, order * 100)
        assert collection_limit_error(db_session, user, order * 100, invoice.id) is None
        escrow.gross_kobo = held * 100 + 1
        db_session.commit()
        assert remaining_collection_kobo(db_session, user, held) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("transfer_only", [False, True])
async def test_start_invoice_payment_populates_plan_columns(db_session, monkeypatch, transfer_only):
    """The PaymentTransaction must set the legacy NOT NULL plan_before/plan_after
    columns; omitting them previously caused a NotNullViolation on commit."""
    issuer, inv = _seed(db_session)

    mock_response = Mock()
    mock_response.raise_for_status = Mock()
    mock_response.json.return_value = {
        "status": True,
        "data": {"authorization_url": "https://paystack.test/pay/xyz"},
    }

    monkeypatch.setattr("app.services.invoice_payment_service.merchant_cards_available", lambda _: True)
    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(return_value=mock_response)
        result = await start_invoice_payment(db_session, inv, issuer, bank_transfer_only=transfer_only)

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
    assert payload["channels"] == (["bank_transfer"] if transfer_only else ["card", "bank_transfer"])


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
    (False, True, "NGN", "whatsapp", True, False, True),
    (True, True, "NGN", "whatsapp", True, True, True),
    (True, False, "NGN", "whatsapp", False, False, False),
    (True, True, "USD", "whatsapp", False, False, True),
    (True, True, "NGN", "storefront", True, False, True),
])
def test_invoice_options_hide_online_bank_details_and_gate_international_claims(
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
    assert result["cards_available"] is international
    assert result["bank_name"] == (None if only else issuer.bank_name)
    assert result["account_name"] == (None if only else issuer.account_name)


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


def _abandoned_checkout(db, *, collector="paystack", minutes_ago=45):
    svc, issuer, invoice = _new_online(db)
    issuer.wallet_balance_kobo = 5_000
    db.add(models.StorefrontOrderEscrow(invoice_id=invoice.id, seller_id=issuer.id, status="pending"))
    txn = PaymentTransaction(
        user_id=issuer.id, reference=f"INVPAY-{invoice.invoice_id}-ABCD1234", amount=150000, currency="NGN",
        plan_before="free", plan_after="free", status=PaymentStatus.PENDING, customer_email="b@example.com",
        created_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago),
        payment_metadata={"payment_type": "invoice_payment", "invoice_id": invoice.invoice_id, "collector": collector},
    )
    db.add(txn)
    db.commit()
    return svc, issuer, invoice, txn


def _provider_says(status=None, raw=None, error=None):
    from app.services.collections import ChargeStatus

    provider = Mock()
    if error:
        provider.verify_charge.side_effect = error
    else:
        provider.verify_charge.return_value = ChargeStatus(status=status, raw=raw)
    return patch("app.services.collections.get_collection_provider_named", return_value=provider)


@pytest.mark.parametrize("collector,verdict", [
    ("paystack", {"status": "failed"}),
    ("flutterwave", {"status": "unknown", "raw": {"status": "error", "message": "No transaction was found"}}),
])
def test_abandoned_checkout_cancel_charges_fee_and_closes_attempt(db_session, collector, verdict):
    from app.api.routes_invoice import _invoice_detail

    svc, issuer, invoice, txn = _abandoned_checkout(db_session, collector=collector)
    assert _invoice_detail(db_session, invoice).cancel_block_reason is None
    with _provider_says(**verdict) as factory:
        cancelled = svc.update_status(issuer.id, invoice.invoice_id, "cancelled")
    factory.assert_called_once_with(collector)
    assert cancelled.status == "cancelled" and cancelled.platform_fee_kobo == 5_000
    assert issuer.wallet_balance_kobo == 0
    assert txn.status == PaymentStatus.FAILED and txn.reference.startswith("INVPAY-")
    assert txn.payment_metadata["collector"] == collector and txn.payment_metadata["closed_on_cancel_at"]
    escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
    assert escrow.status == "canceled"


@pytest.mark.parametrize("provider,message", [
    ({"status": "successful"}, "payment was detected on this invoice. It needs a refund"),
    ({"status": "pending"}, "payment in progress"),
    ({"status": "unknown", "raw": {"status": False, "message": "Invalid key"}}, "couldn't confirm"),
    ({"error": RuntimeError("timeout")}, "couldn't confirm"),
])
def test_unconfirmed_checkout_keeps_cancel_blocked(db_session, provider, message):
    svc, issuer, invoice, txn = _abandoned_checkout(db_session)
    with _provider_says(**provider), pytest.raises(ValueError, match=message):
        svc.update_status(issuer.id, invoice.invoice_id, "cancelled")
    db_session.rollback()
    assert invoice.status == "pending" and txn.status == PaymentStatus.PENDING
    assert invoice.platform_fee_kobo == 0 and issuer.wallet_balance_kobo == 5_000


def test_recent_checkout_and_held_payment_block_without_provider_calls(db_session):
    from app.api.routes_invoice import _invoice_detail

    svc, issuer, invoice, txn = _abandoned_checkout(db_session, minutes_ago=5)
    detail = _invoice_detail(db_session, invoice)
    assert detail.payment_mode == "online" and detail.cancel_block_reason == "checkout_in_progress"
    with _provider_says(status="failed") as factory, pytest.raises(ValueError, match="Try again in 30 minutes"):
        svc.update_status(issuer.id, invoice.invoice_id, "cancelled")
    db_session.rollback()
    escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
    escrow.held_for_review = True
    db_session.commit()
    assert _invoice_detail(db_session, invoice).cancel_block_reason == "held_for_review"
    with _provider_says(status="failed"), pytest.raises(ValueError, match="held for review"):
        svc.update_status(issuer.id, invoice.invoice_id, "cancelled")
    factory.assert_not_called()


def test_online_payments_status_counts_pending_online_invoices(db_session):
    from app.api.routes_invoice import disable_online_payments, get_online_payments_status

    svc, issuer, invoice = _new_online(db_session)
    assert get_online_payments_status(issuer.id, db_session).pending_online_invoices == 1
    out = disable_online_payments.__wrapped__(Mock(), issuer.id, db_session)
    assert out.pending_online_invoices == 1 and not out.enabled


def test_busy_checkout_rows_block_cancel_without_waiting(db_session):
    from sqlalchemy.exc import OperationalError

    from app.services.invoice_components import online_cancel

    svc, issuer, invoice, txn = _abandoned_checkout(db_session)
    busy = OperationalError("SELECT ... FOR UPDATE NOWAIT", {}, Exception("could not obtain lock"))
    with _provider_says(status="failed"), patch.object(online_cancel, "_attempts", side_effect=[[txn], busy]):
        with pytest.raises(ValueError, match="payment in progress"):
            svc.update_status(issuer.id, invoice.invoice_id, "cancelled")
    assert db_session.query(models.Invoice).filter_by(id=invoice.id).one().status == "pending"
    db_session.rollback()
    assert txn.status == PaymentStatus.PENDING and issuer.wallet_balance_kobo == 5_000
