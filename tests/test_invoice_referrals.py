"""Invoice-fee referral rewards: influencer activation/fee share and the two-sided wallet credit."""

from __future__ import annotations

import datetime as dt
import itertools

from app.models import models
from app.models.integrity_models import WalletEntry
from app.models.referral_models import Referral, ReferralCode, ReferralFeeEvent, ReferralReward, ReferralStatus
from app.services import referral_rewards
from app.services.invoice_service import build_invoice_service

_n = itertools.count(1)


def _user(db, **kw):
    n = next(_n)
    kw.setdefault("phone_verified", True)
    user = models.User(
        name=kw.pop("name", f"Owner {n}"),
        email=kw.pop("email", f"owner{n}@example.test"),
        phone=kw.pop("phone", f"+23480{n:08d}"),
        business_name=kw.pop("business_name", f"Shop {n} Ventures"),
        wallet_balance_kobo=kw.pop("wallet_balance_kobo", 1_000_000),
        **kw,
    )
    db.add(user)
    db.commit()
    return user


def _referral(db, *, influencer=False, **code_kw):
    referrer, referred = _user(db), _user(db)
    code = ReferralCode(
        user_id=referrer.id, code=f"C{next(_n):07d}", is_influencer=influencer,
        custom_slug=f"slug{next(_n)}" if influencer else None, **code_kw,
    )
    db.add(code)
    db.commit()
    db.add(Referral(
        referral_code_id=code.id, referrer_id=referrer.id, referred_id=referred.id, status=ReferralStatus.COMPLETED,
    ))
    db.commit()
    return referrer, referred, code


def _invoice(db, user, *, amount=10_000, customer_phone=None, customer_email=None, consume_balance=True):
    n = next(_n)
    return build_invoice_service(db).create_invoice(
        user.id,
        {
            "invoice_type": "revenue",
            "amount": amount + n,
            "currency": "NGN",
            "customer_name": f"Customer {n}",
            "customer_phone": customer_phone,
            "customer_email": customer_email,
            "lines": [{"description": f"Order {n}", "quantity": 1, "unit_price": amount + n}],
        },
        consume_balance=consume_balance,
    )


def _rewards(db, user_id, reward_type):
    return db.query(ReferralReward).filter_by(user_id=user_id, reward_type=reward_type).all()


def test_activation_bonus_paid_once_at_nth_fee_charged_invoice(db_session):
    referrer, referred, _ = _referral(db_session, influencer=True)

    _invoice(db_session, referred, consume_balance=False)  # issued without a SuoOps fee: never counts
    for _ in range(4):
        _invoice(db_session, referred)
    assert _rewards(db_session, referrer.id, "activation_bonus") == []
    assert db_session.query(Referral).one().activated_at is None

    _invoice(db_session, referred)
    _invoice(db_session, referred)

    [bonus] = _rewards(db_session, referrer.id, "activation_bonus")
    assert bonus.amount_kobo == 30_000
    assert db_session.query(ReferralFeeEvent).count() == 6
    assert db_session.query(Referral).one().activated_at is not None


def test_fee_share_within_window_only_and_idempotent(db_session):
    referrer, referred, _ = _referral(db_session, influencer=True)
    invoice = _invoice(db_session, referred)

    [share] = _rewards(db_session, referrer.id, "fee_share")
    assert share.amount_kobo == invoice.platform_fee_kobo * 10 // 100

    # Retrying the same invoice never pays twice.
    fee = invoice.platform_fee_kobo
    referral_rewards.record_fee_charged(db_session, referred.id, invoice.invoice_id, fee, "online")
    db_session.commit()
    assert len(_rewards(db_session, referrer.id, "fee_share")) == 1

    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=200)  # past the default 6 months
    assert referral_rewards.record_fee_charged(db_session, referred.id, "INV-LATE", 20_000, "wallet", now=later)
    db_session.commit()
    assert len(_rewards(db_session, referrer.id, "fee_share")) == 1


def test_non_influencer_referrer_earns_no_cash(db_session):
    referrer, referred, _ = _referral(db_session)
    for _ in range(5):
        _invoice(db_session, referred)
    assert db_session.query(ReferralReward).count() == 0
    assert db_session.query(Referral).one().activated_at is not None


def test_wallet_topup_no_longer_creates_referral_rewards(db_session):
    from unittest.mock import patch

    from app.api.routes_webhooks import _handle_paystack_invoice_pack
    from app.models.payment_models import PaymentProvider, PaymentStatus, PaymentTransaction

    _, referred, _ = _referral(db_session, influencer=True, commission_perpetual_pct=20)
    tx = PaymentTransaction(
        user_id=referred.id,
        reference="INVPACK-REF1",
        amount=500_000,
        currency="NGN",
        provider=PaymentProvider.PAYSTACK,
        status=PaymentStatus.PENDING,
        plan_before=referred.plan,
        plan_after=referred.plan,
        customer_email=referred.email,
        payment_metadata={"payment_type": "invoice_pack", "wallet_credit_kobo": 500_000},
    )
    db_session.add(tx)
    db_session.commit()
    balance = referred.wallet_balance_kobo
    with patch("app.services.collections.get_collection_provider_named") as provider:
        status = provider.return_value.verify_charge.return_value
        status.status, status.currency, status.amount_kobo = "successful", "NGN", 500_000
        status.raw = {"data": {"reference": tx.reference, "requested_amount": 500_000, "fees": 0}}
        event = {"event": "charge.success", "data": {"reference": tx.reference}}
        _handle_paystack_invoice_pack(event, db_session, None)

    db_session.refresh(referred)
    assert referred.wallet_balance_kobo == balance + 500_000
    assert db_session.query(ReferralReward).count() == 0


def _mark_paid(db, invoice):
    build_invoice_service(db).update_status(invoice.issuer_id, invoice.invoice_id, "paid")


def _credits(db, user):
    return db.query(WalletEntry).filter_by(user_id=user.id, kind="referral_credit").all()


def test_two_sided_credit_after_first_paid_invoice_to_other_customer(db_session):
    referrer, referred, _ = _referral(db_session)

    pending = _invoice(db_session, referred, customer_phone="+2348099990001")
    assert _credits(db_session, referred) == []  # issued but not paid

    own = _invoice(db_session, referred, customer_phone=referred.phone)
    _mark_paid(db_session, own)
    assert _credits(db_session, referred) == []  # paid by the business itself

    _mark_paid(db_session, pending)
    _mark_paid(db_session, _invoice(db_session, referred, customer_phone="+2348099990002"))

    assert [e.amount_kobo for e in _credits(db_session, referred)] == [25_000]
    assert [e.amount_kobo for e in _credits(db_session, referrer)] == [25_000]
    assert referral_rewards.refer_summary(db_session, referrer.id)["referrals"][0]["status"] == "first_paid_invoice"


def test_influencer_referrer_gets_cash_not_credit_but_business_gets_credit(db_session):
    referrer, referred, _ = _referral(db_session, influencer=True)
    _mark_paid(db_session, _invoice(db_session, referred, customer_email="buyer@example.test"))
    assert len(_credits(db_session, referred)) == 1
    assert _credits(db_session, referrer) == []


def test_unverified_phone_and_self_referral_get_no_credit(db_session):
    referrer, referred, _ = _referral(db_session)
    referred.phone_verified = False
    db_session.commit()
    _mark_paid(db_session, _invoice(db_session, referred, customer_phone="+2348099990003"))
    assert _credits(db_session, referred) == []

    referred.phone_verified = True
    referred.email = referrer.email.upper()  # same mailbox on both accounts
    db_session.commit()
    _mark_paid(db_session, _invoice(db_session, referred, customer_phone="+2348099990004"))
    assert _credits(db_session, referred) == [] and _credits(db_session, referrer) == []
    assert db_session.query(Referral).one().status == ReferralStatus.FRAUDULENT


def test_signup_capture_blocks_self_referral(db_session):
    referrer = _user(db_session)
    code = ReferralCode(user_id=referrer.id, code="SELFCODE")
    db_session.add(code)
    db_session.commit()
    twin = _user(db_session, email=f"x{referrer.email}", phone=None, pending_phone=referrer.phone)
    assert referral_rewards.capture_signup(db_session, twin, "SELFCODE") is None
    assert db_session.query(Referral).count() == 0


def test_referrer_monthly_credit_cap(db_session):
    referrer, referred, _ = _referral(db_session)
    for i in range(referral_rewards.REFERRER_MONTHLY_CREDIT_CAP):
        db_session.add(WalletEntry(
            user_id=referrer.id, amount_kobo=25_000, kind="referral_credit", reference=f"referral:{9000 + i}:referrer",
        ))
    db_session.commit()

    _mark_paid(db_session, _invoice(db_session, referred, customer_phone="+2348099990005"))

    assert len(_credits(db_session, referred)) == 1
    assert len(_credits(db_session, referrer)) == referral_rewards.REFERRER_MONTHLY_CREDIT_CAP
    assert db_session.query(Referral).one().referrer_credit_kobo == 0


def test_signup_bonus_credits_minimum_fee_per_bonus_invoice(db_session):
    influencer = _user(db_session)
    db_session.add(ReferralCode(user_id=influencer.id, code="INFLU001", is_influencer=True, custom_slug="adaeze",
                                bonus_invoices=3))
    db_session.commit()
    newcomer = _user(db_session, wallet_balance_kobo=10_000)

    referral = referral_rewards.capture_signup(db_session, newcomer, "Adaeze")

    assert referral is not None and referral.referrer_id == influencer.id
    db_session.refresh(newcomer)
    assert newcomer.wallet_balance_kobo == 10_000 + 3 * 5_000
