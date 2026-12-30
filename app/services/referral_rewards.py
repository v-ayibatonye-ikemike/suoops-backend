"""Invoice-fee referral rewards.

SuoOps only earns from invoice fees, so every referral reward is tied to them:

* Influencer codes (``is_influencer`` or a vanity ``custom_slug``) earn CASH:
  - an activation bonus once the referred business issues its Nth invoice on which
    SuoOps actually charged a fee in real money (manual wallet fee not covered by promo
    credit, or the buyer-paid online checkout fee), and
  - a share of the real part of every such fee for ``fee_share_months`` from signup.
  Cash rewards need a verified phone on the referred account and no self-referral;
  refunded fees are reversed (see ``reverse_fee_charged``).
* Every other business earns a one-off WALLET credit (only spendable on invoice fees)
  when the referred business gets its first paid invoice from a real customer. The
  referred business gets the same credit, including when an influencer referred it.

All entry points are idempotent and never raise into the invoice/payment flow.
"""

from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.models import models
from app.models.referral_models import (
    Referral,
    ReferralCode,
    ReferralFeeEvent,
    ReferralReward,
    ReferralStatus,
    ReferralType,
    RewardStatus,
)

logger = logging.getLogger(__name__)

LAGOS = ZoneInfo("Africa/Lagos")
REFERRAL_WALLET_CREDIT_KOBO = 25_000  # ₦250 each to referrer and referred business
REFERRER_MONTHLY_CREDIT_CAP = 20
REFERRAL_CREDIT_KIND = "referral_credit"
DEFAULT_ACTIVATION_BONUS_NAIRA = 300
DEFAULT_ACTIVATION_INVOICE_COUNT = 5
DEFAULT_FEE_SHARE_PCT = 10
DEFAULT_FEE_SHARE_MONTHS = 6
REWARD_EXPIRY_DAYS = 90
# Statuses that still earn rewards; EXPIRED/FRAUDULENT referrals never do.
_LIVE_STATUSES = (ReferralStatus.PENDING, ReferralStatus.COMPLETED)


def is_influencer_code(code: ReferralCode | None) -> bool:
    return bool(code and (code.is_influencer or code.custom_slug))


def reward_amount_kobo(reward: ReferralReward) -> int:
    """Exact amount for new rewards; legacy rows carry whole naira in the description."""
    if reward.amount_kobo is not None:
        return int(reward.amount_kobo)
    import re

    match = re.search(r"[₦N]?([\d,]+)", reward.reward_description or "")
    return int(match.group(1).replace(",", "")) * 100 if match else 0


def _naira(kobo: int) -> str:
    return f"₦{kobo / 100:,.2f}".replace(".00", "")


def _add_months(value: dt.datetime, months: int) -> dt.datetime:
    month_index = value.month - 1 + months
    year, month = value.year + month_index // 12, month_index % 12 + 1
    for day in (value.day, 30, 29, 28):
        try:
            return value.replace(year=year, month=month, day=day)
        except ValueError:
            continue
    raise ValueError("invalid date")


def _aware(value: dt.datetime | None) -> dt.datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value


def _norm_phone(value: str | None) -> str:
    digits = "".join(ch for ch in (value or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


def _norm_email(value: str | None) -> str:
    return (value or "").strip().lower()


def _user_phones(user: models.User) -> set[str]:
    return {p for p in (_norm_phone(user.phone), _norm_phone(user.pending_phone)) if p}


def is_self_referral(referrer: models.User, referred: models.User) -> bool:
    if referrer.id == referred.id:
        return True
    if _user_phones(referrer) & _user_phones(referred):
        return True
    email = _norm_email(referrer.email)
    return bool(email) and email == _norm_email(referred.email)


def _live_referral(db: Session, referred_user_id: int) -> tuple[Referral, ReferralCode] | None:
    referral = (
        db.query(Referral)
        .filter(Referral.referred_id == referred_user_id, Referral.status.in_(_LIVE_STATUSES))
        .one_or_none()
    )
    if referral is None:
        return None
    code = db.get(ReferralCode, referral.referral_code_id)
    if code is None:
        return None
    return referral, code


def _add_reward(
    db: Session, *, referrer_id: int, referred_user_id: int, reward_type: str, amount_kobo: int,
    description: str, key: str,
) -> ReferralReward | None:
    if db.query(ReferralReward.id).filter(ReferralReward.idempotency_key == key).first():
        return None
    reward = ReferralReward(
        user_id=referrer_id,
        referred_user_id=referred_user_id,
        reward_type=reward_type,
        reward_description=description[:255],
        amount_kobo=amount_kobo,
        idempotency_key=key,
        free_referrals_count=0,
        paid_referrals_count=0,
        status=RewardStatus.PENDING,
        expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=REWARD_EXPIRY_DAYS),
    )
    db.add(reward)
    return reward


# ───────────────────────── Fee-charged invoices ─────────────────────────


def record_fee_charged(
    db: Session, issuer_id: int, invoice_ref: str | None, fee_kobo: int, source: str,
    *, now: dt.datetime | None = None, real_fee_kobo: int | None = None,
) -> bool:
    """Record a SuoOps fee charged on a referred business's invoice and pay the influencer.

    ``real_fee_kobo`` is the part paid with real money (wallet fees are paid with promo
    credit first); it defaults to the whole fee (online fees are paid by the buyer).
    Only the real part earns fee share or counts toward activation.

    Runs inside the caller's transaction (no commit) in a savepoint so a failure here
    never breaks invoicing. Returns True when a new fee event was recorded.
    """
    if not invoice_ref or int(fee_kobo or 0) <= 0:
        return False
    real = int(fee_kobo) if real_fee_kobo is None else max(0, min(int(real_fee_kobo), int(fee_kobo)))
    # Flush the caller's pending invoice/ledger rows outside the savepoint so their
    # errors surface to the caller instead of being swallowed here.
    db.flush()
    try:
        with db.begin_nested():
            return _record_fee_charged(db, issuer_id, invoice_ref, int(fee_kobo), real, source, now)
    except IntegrityError:
        return False  # concurrent retry already recorded it
    except Exception:  # noqa: BLE001 — rewards must never block invoicing
        logger.exception("Referral fee reward failed for issuer %s invoice %s", issuer_id, invoice_ref)
        return False


def _real_fee_event_count(db: Session, issuer_id: int) -> int:
    return db.query(func.count(ReferralFeeEvent.id)).filter(
        ReferralFeeEvent.referred_user_id == issuer_id,
        ReferralFeeEvent.real_fee_kobo > 0,
        ReferralFeeEvent.reversed_at.is_(None),
    ).scalar() or 0


def _cash_reward_allowed(db: Session, referral: Referral, referred: models.User | None) -> bool:
    """Re-check abuse rules at reward time; self-referrals are flagged as fraudulent."""
    if referred is None or not referred.phone_verified:
        return False
    referrer = db.get(models.User, referral.referrer_id)
    if referrer is None:
        return False
    if is_self_referral(referrer, referred):
        referral.status = ReferralStatus.FRAUDULENT
        return False
    return True


def _predates_new_rewards(db: Session, referral: Referral) -> bool:
    """Legacy referrals were stamped activated at migration time, before any fee event."""
    if referral.activated_at is None:
        return False
    first_event = db.query(func.min(ReferralFeeEvent.created_at)).filter(
        ReferralFeeEvent.referral_id == referral.id
    ).scalar()
    return first_event is not None and _aware(referral.activated_at) < _aware(first_event)


def _record_fee_charged(
    db: Session, issuer_id: int, invoice_ref: str, fee_kobo: int, real_fee_kobo: int, source: str,
    now: dt.datetime | None,
) -> bool:
    found = _live_referral(db, issuer_id)
    if found is None:
        return False
    referral, code = found
    existing = db.query(ReferralFeeEvent.id).filter(
        ReferralFeeEvent.referred_user_id == issuer_id, ReferralFeeEvent.invoice_ref == invoice_ref,
    ).first()
    if existing:
        return False
    now = now or dt.datetime.now(dt.timezone.utc)
    db.add(ReferralFeeEvent(
        referral_id=referral.id, referred_user_id=issuer_id, invoice_ref=invoice_ref,
        fee_kobo=fee_kobo, real_fee_kobo=real_fee_kobo, source=source, created_at=now,
    ))
    db.flush()
    if real_fee_kobo <= 0:
        return True  # paid entirely with promo credit: SuoOps earned nothing, so nobody does
    if referral.referral_type != ReferralType.PAID_SIGNUP:
        referral.referral_type = ReferralType.PAID_SIGNUP

    referred = db.get(models.User, issuer_id)
    name = (referred.business_name or referred.name) if referred else "a business"
    influencer = is_influencer_code(code) and code.is_active
    cash_ok = influencer and _cash_reward_allowed(db, referral, referred)
    legacy = _predates_new_rewards(db, referral)

    if cash_ok and not legacy:
        months = int(code.fee_share_months if code.fee_share_months is not None else DEFAULT_FEE_SHARE_MONTHS)
        pct = int(code.fee_share_pct if code.fee_share_pct is not None else DEFAULT_FEE_SHARE_PCT)
        signup = _aware((referred.created_at if referred else None) or referral.created_at) or now
        share_kobo = real_fee_kobo * max(pct, 0) // 100
        if share_kobo > 0 and now < _add_months(signup, max(months, 0)):
            _add_reward(
                db, referrer_id=referral.referrer_id, referred_user_id=issuer_id, reward_type="fee_share",
                amount_kobo=share_kobo, key=f"fee_share:{issuer_id}:{invoice_ref}",
                description=(
                    f"{_naira(share_kobo)} fee share ({pct}% of SuoOps' {_naira(real_fee_kobo)} fee on "
                    f"{name}'s invoice {invoice_ref}, user #{issuer_id})"
                ),
            )

    if referral.activated_at is None and referral.status != ReferralStatus.FRAUDULENT:
        needed = int(code.activation_invoice_count or DEFAULT_ACTIVATION_INVOICE_COUNT)
        if _real_fee_event_count(db, issuer_id) >= max(needed, 1):
            referral.activated_at = now
            bonus_naira = int(
                code.activation_bonus_naira if code.activation_bonus_naira is not None
                else DEFAULT_ACTIVATION_BONUS_NAIRA
            )
            if cash_ok and bonus_naira > 0:
                _add_reward(
                    db, referrer_id=referral.referrer_id, referred_user_id=issuer_id,
                    reward_type="activation_bonus", amount_kobo=bonus_naira * 100,
                    key=f"activation:{referral.id}",
                    description=(
                        f"₦{bonus_naira:,} activation bonus — {name} issued {needed} "
                        f"fee-charged invoices (user #{issuer_id})"
                    ),
                )
    db.flush()
    return True


def reverse_fee_charged(
    db: Session, issuer_id: int, invoice_ref: str | None, *, now: dt.datetime | None = None,
) -> bool:
    """Undo referral effects of a refunded fee (e.g. escrow refund of an online payment).

    Marks the fee event reversed, voids its still-pending fee share and, if the business
    drops back below the activation threshold before the bonus was paid out, voids the
    activation bonus too. Runs in a savepoint (no commit) and never raises.
    """
    if not invoice_ref:
        return False
    db.flush()
    try:
        with db.begin_nested():
            return _reverse_fee_charged(db, issuer_id, invoice_ref, now or dt.datetime.now(dt.timezone.utc))
    except Exception:  # noqa: BLE001 — rewards must never block refunds
        logger.exception("Referral fee reversal failed for issuer %s invoice %s", issuer_id, invoice_ref)
        return False


def _reverse_fee_charged(db: Session, issuer_id: int, invoice_ref: str, now: dt.datetime) -> bool:
    event = db.query(ReferralFeeEvent).filter(
        ReferralFeeEvent.referred_user_id == issuer_id,
        ReferralFeeEvent.invoice_ref == invoice_ref,
        ReferralFeeEvent.reversed_at.is_(None),
    ).one_or_none()
    if event is None:
        return False
    event.reversed_at = now
    share = db.query(ReferralReward).filter(
        ReferralReward.idempotency_key == f"fee_share:{issuer_id}:{invoice_ref}",
        ReferralReward.status == RewardStatus.PENDING,
    ).one_or_none()
    if share is not None:
        share.status = RewardStatus.EXPIRED
        share.reward_description = f"[Reversed: fee refunded] {share.reward_description}"[:255]
    db.flush()

    referral = db.get(Referral, event.referral_id)
    code = db.get(ReferralCode, referral.referral_code_id) if referral else None
    if referral is None or code is None or referral.activated_at is None or _predates_new_rewards(db, referral):
        return True
    needed = int(code.activation_invoice_count or DEFAULT_ACTIVATION_INVOICE_COUNT)
    if _real_fee_event_count(db, issuer_id) >= max(needed, 1):
        return True
    bonus = db.query(ReferralReward).filter(ReferralReward.idempotency_key == f"activation:{referral.id}").one_or_none()
    if bonus is not None and bonus.status != RewardStatus.PENDING:
        return True  # already paid out; keep it
    if bonus is not None:
        # Free the idempotency key so the bonus can be earned again on a later real invoice.
        bonus.status = RewardStatus.EXPIRED
        bonus.idempotency_key = f"void:{bonus.idempotency_key}:{event.id}"
        bonus.reward_description = f"[Reversed: fee refunded] {bonus.reward_description}"[:255]
    referral.activated_at = None
    db.flush()
    return True


# ───────────────────────── Two-sided wallet credit ─────────────────────────


def _month_start_utc(now: dt.datetime) -> dt.datetime:
    local = now.astimezone(LAGOS)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)


def referrer_credits_this_month(db: Session, referrer_id: int, *, now: dt.datetime | None = None) -> int:
    from app.models.integrity_models import WalletEntry

    start = _month_start_utc(now or dt.datetime.now(dt.timezone.utc))
    return db.query(func.count(WalletEntry.id)).filter(
        WalletEntry.user_id == referrer_id,
        WalletEntry.kind == REFERRAL_CREDIT_KIND,
        WalletEntry.reference.like("referral:%:referrer"),
        WalletEntry.created_at >= start,
    ).scalar() or 0


def _customer_is_external(invoice: models.Invoice, *owners: models.User) -> bool:
    customer = invoice.customer
    if customer is None:
        return False
    phone, email = _norm_phone(customer.phone), _norm_email(customer.email)
    if not phone and not email:
        return False  # can't prove it's someone else
    for owner in owners:
        if phone and phone in _user_phones(owner):
            return False
        if email and email == _norm_email(owner.email):
            return False
    return True


def on_invoice_paid(db: Session, invoice: models.Invoice, *, now: dt.datetime | None = None) -> bool:
    """Grant the two-sided wallet credit on the referred business's first real paid invoice.

    Commits on success. Never raises. Returns True when credit was granted.
    """
    try:
        granted = _on_invoice_paid(db, invoice, now)
        db.commit()  # persist the grant / release the row locks taken above
        return granted
    except IntegrityError:
        db.rollback()
        return False
    except Exception:  # noqa: BLE001 — rewards must never block payment
        db.rollback()
        logger.exception("Referral wallet credit failed for invoice %s", getattr(invoice, "invoice_id", None))
        return False


def _on_invoice_paid(db: Session, invoice: models.Invoice, now: dt.datetime | None) -> bool:
    if invoice.invoice_type != "revenue" or invoice.status != "paid":
        return False
    if invoice.payment_review_status not in (None, "approved"):
        return False
    found = _live_referral(db, invoice.issuer_id)
    if found is None:
        return False
    referral, code = found
    if referral.first_paid_invoice_at is not None:
        return False
    referral = db.query(Referral).filter(Referral.id == referral.id).with_for_update().one()
    if referral.first_paid_invoice_at is not None:
        return False
    referred = db.query(models.User).filter(models.User.id == invoice.issuer_id).with_for_update().one()
    referrer = db.query(models.User).filter(models.User.id == referral.referrer_id).with_for_update().one()
    if is_self_referral(referrer, referred):
        referral.status = ReferralStatus.FRAUDULENT
        db.commit()
        logger.warning("Self-referral blocked: referrer %s referred %s", referrer.id, referred.id)
        return False
    if not referred.phone_verified:
        return False
    if not _customer_is_external(invoice, referred, referrer):
        return False

    from app.models.integrity_models import adjust

    now = now or dt.datetime.now(dt.timezone.utc)
    referral.first_paid_invoice_at = now
    if referral.status != ReferralStatus.COMPLETED:
        referral.status = ReferralStatus.COMPLETED
        referral.completed_at = referral.completed_at or now

    adjust(
        referred, REFERRAL_WALLET_CREDIT_KOBO, REFERRAL_CREDIT_KIND,
        reference=f"referral:{referral.id}:business", note="Referral welcome credit", promo=True,
    )
    referral.business_credit_kobo = REFERRAL_WALLET_CREDIT_KOBO

    # Influencers earn cash (activation bonus + fee share) instead of wallet credit.
    if not is_influencer_code(code) and code.is_active:
        if referrer_credits_this_month(db, referrer.id, now=now) < REFERRER_MONTHLY_CREDIT_CAP:
            adjust(
                referrer, REFERRAL_WALLET_CREDIT_KOBO, REFERRAL_CREDIT_KIND,
                reference=f"referral:{referral.id}:referrer", note=f"Referred user #{referred.id}", promo=True,
            )
            referral.referrer_credit_kobo = REFERRAL_WALLET_CREDIT_KOBO
        else:
            logger.info("Referrer %s hit the monthly referral credit cap", referrer.id)
    db.flush()
    return True


# ───────────────────────── Signup capture ─────────────────────────


def capture_signup(
    db: Session, user: models.User, code_str: str | None, *, ip: str | None = None, user_agent: str | None = None,
) -> Referral | None:
    """Record who referred a new business and credit any influencer signup bonus. Commits."""
    if not code_str:
        return None
    from app.models.integrity_models import adjust
    from app.services.referral_service import ReferralService
    from app.utils.feature_gate import MIN_PLATFORM_FEE_KOBO

    service = ReferralService(db)
    code = service.get_code_by_string(code_str.strip())
    if code is None:
        return None
    referrer = db.get(models.User, code.user_id)
    if referrer is None or is_self_referral(referrer, user):
        logger.warning("Ignored self/invalid referral code %s for user %s", code_str, user.id)
        return None
    if db.query(Referral.id).filter(Referral.referred_id == user.id).first():
        return None
    now = dt.datetime.now(dt.timezone.utc)
    referral = Referral(
        referral_code_id=code.id,
        referrer_id=code.user_id,
        referred_id=user.id,
        referral_type=ReferralType.FREE_SIGNUP,
        status=ReferralStatus.COMPLETED,
        completed_at=now,
        ip_address=(ip or None) and ip[:45],
        user_agent=user_agent,
    )
    db.add(referral)
    if is_influencer_code(code) and int(code.bonus_invoices or 0) > 0:
        # Each bonus invoice is worth the minimum invoice fee (₦50).
        adjust(
            user, int(code.bonus_invoices) * MIN_PLATFORM_FEE_KOBO, "referral_bonus",
            reference=f"signup_bonus:{user.id}", note=code_str[:255], promo=True,
        )
    db.commit()
    return referral


# ───────────────────────── Referrer dashboard ─────────────────────────


def _mask_name(user: models.User | None) -> str:
    raw = ((user.business_name or user.name) if user else "") or "A business"
    first = raw.strip().split()[0] if raw.strip() else "A"
    return first if len(first) <= 12 else first[:12]


def referral_status(referral: Referral) -> str:
    if referral.activated_at is not None:
        return "activated"
    if referral.first_paid_invoice_at is not None:
        return "first_paid_invoice"
    return "joined"


def refer_summary(db: Session, user_id: int) -> dict:
    from app.services.referral_service import ReferralService

    code = ReferralService(db).get_or_create_referral_code(user_id)
    slug = code.custom_slug or code.code
    referrals = (
        db.query(Referral)
        .filter(Referral.referrer_id == user_id)
        .order_by(Referral.created_at.desc())
        .limit(100)
        .all()
    )
    users = {
        u.id: u for u in db.query(models.User).filter(models.User.id.in_([r.referred_id for r in referrals])).all()
    } if referrals else {}
    credits_kobo = sum(int(r.referrer_credit_kobo or 0) for r in referrals)
    return {
        "code": slug,
        "link": f"https://suoops.com/join/{slug}",
        "is_influencer": is_influencer_code(code),
        "credit_per_referral_naira": REFERRAL_WALLET_CREDIT_KOBO // 100,
        "monthly_cap": REFERRER_MONTHLY_CREDIT_CAP,
        "credits_this_month": referrer_credits_this_month(db, user_id),
        "credits_earned_naira": credits_kobo / 100,
        "referrals": [
            {
                "id": r.id,
                "business_name": _mask_name(users.get(r.referred_id)),
                "joined_at": _aware(r.created_at).isoformat() if r.created_at else None,
                "status": referral_status(r),
                "credit_naira": int(r.referrer_credit_kobo or 0) / 100,
            }
            for r in referrals
            if r.status != ReferralStatus.FRAUDULENT
        ],
    }
