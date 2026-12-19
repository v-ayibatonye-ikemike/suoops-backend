"""Commission billing and backward-compatible feature access utilities.

Every product feature is included. Manual invoices charge commission from the
merchant's prepaid wallet; storefront commission is collected at checkout.
Legacy plan helpers remain only so historical records and webhooks can be read.
"""

import datetime as dt
import logging

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.models import models

logger = logging.getLogger(__name__)

# Invoice pack pricing (invoices only, never expire)
INVOICE_PACK_SIZE = 50
INVOICE_PACK_PRICE = 1250  # ₦1,250

# Pro features grant window (days) — kept for the in-flight subscription webhook
# that honours existing Pro subscribers until their period lapses. Pro is no
# longer sold.
PRO_FEATURES_DAYS = 30
PRO_FEATURES_PRICE = 1500  # ₦1,500/month (legacy recurring plan, not sold)

# ── Commission billing model ──
# The platform takes a percentage per invoice, but the rate/caps differ by
# channel:
#   • Manual invoices     → 0.2%, floor ₦50, cap ₦200.
#     Charged from the business's prepaid wallet at creation (the business pays
#     it), so the rate is kept low.
#   • Storefront → 3%, floor ₦50, higher caps starting at ₦1 million.
#     Passed to Paystack as a commission the customer pays at checkout.

# Storefront commission.
STOREFRONT_FEE_PERCENT = 3
MIN_SALE_NAIRA = 100
MIN_PLATFORM_FEE_KOBO = 5_000
STOREFRONT_MIN_FEE_KOBO = MIN_PLATFORM_FEE_KOBO
STOREFRONT_CAP_BASE_KOBO = 200000  # ₦2,000 cap per ₦500,000 band
STOREFRONT_CAP_TIER_NAIRA = 500000  # storefront cap steps every ₦500,000

HIGH_VALUE_NAIRA = 1_000_000
MANUAL_FEE_PERCENT = 0.2  # 0.2% of the invoice amount
MANUAL_MIN_FEE_KOBO = MIN_PLATFORM_FEE_KOBO
MANUAL_MAX_FEE_KOBO = 20_000
_LEGACY_MANUAL_FEE_CAP_TIERS = (
    (1_000_000, 50_000),
    (5_000_000, 100_000),
    (10_000_000, 200_000),
)

# Storefront resumes the original band count at ₦1 million.
FEE_CAP_TIER_NAIRA = STOREFRONT_CAP_TIER_NAIRA  # storefront tier (₦500,000)

# ── Backward-compatible aliases (existing imports keep working) ──
PLATFORM_FEE_PERCENT = STOREFRONT_FEE_PERCENT
FEE_CAP_BASE_KOBO = STOREFRONT_CAP_BASE_KOBO
# Wallet affordability floor: the smallest wallet balance that can fund one
# manual invoice.
MANUAL_INVOICE_MIN_FEE_KOBO = MANUAL_MIN_FEE_KOBO
MANUAL_INVOICE_MAX_FEE_KOBO = MANUAL_MAX_FEE_KOBO

# Wallet top-up tiers (Naira) sold to fund manual invoicing.
WALLET_TOPUP_TIERS = [1250, 5000, 20000]


def fee_cap_kobo(
    amount,
    base_kobo: int = STOREFRONT_CAP_BASE_KOBO,
    tier_naira: int = FEE_CAP_TIER_NAIRA,
) -> int:
    """Tiered fee cap in kobo for a transaction of ``amount`` Naira.

    One base cap below ₦1m, two at ₦1m, then round up by ₦500k bands.
    """
    from decimal import Decimal
    from math import ceil

    amt = Decimal(str(amount or 0))
    if amt < HIGH_VALUE_NAIRA:
        tiers = 1
    else:
        tiers = max(1, ceil(amt / Decimal(tier_naira)))
    return base_kobo * tiers


def _percentage_fee_kobo(amount, rate_percent: str) -> int:
    from decimal import ROUND_HALF_UP, Decimal

    return int(
        (Decimal(str(amount or 0)) * Decimal(rate_percent)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def legacy_manual_fee_kobo(amount) -> int:
    """Keep the previous schedule for historical estimates and the November cap correction."""
    from decimal import Decimal

    amt = Decimal(str(amount or 0))
    cap_kobo = 40000
    for threshold_naira, tier_cap_kobo in _LEGACY_MANUAL_FEE_CAP_TIERS:
        if amt >= threshold_naira:
            cap_kobo = tier_cap_kobo
    return max(min(_percentage_fee_kobo(amt, "0.5"), cap_kobo), 5_000)


def paid_this_month(db: Session, issuer_id: int, *, now: dt.datetime | None = None) -> int:
    """Count prior cleared sales by payment time, not issue time, for the shared business."""
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(ZoneInfo("Africa/Lagos"))
    start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    invoice = models.Invoice
    escrow = models.StorefrontOrderEscrow
    return db.query(invoice.id).outerjoin(escrow, escrow.invoice_id == invoice.id).filter(
        invoice.issuer_id == issuer_id,
        invoice.invoice_type == "revenue",
        invoice.status == "paid",
        invoice.paid_at >= start.astimezone(dt.timezone.utc),
        invoice.paid_at <= current.astimezone(dt.timezone.utc),
        invoice.channel.is_distinct_from("storefront"),
        invoice.payment_review_status.is_(None) | (invoice.payment_review_status == "approved"),
        escrow.id.is_(None) | (escrow.status.in_(("held", "released")) & escrow.held_for_review.is_(False)),
    ).count()


def platform_fee_kobo(amount, channel: str = "storefront", *, paid_count: int = 0) -> int:
    """Platform commission in kobo for ``amount`` Naira.

    Manual: 0.2% capped at ₦200, half after 15 paid sales, flat ₦50 after 30.
    Storefront: 3%, minimum ₦50, tiered caps starting at ₦2,000.

    Amount is in Naira, so pct% of it in kobo is simply ``amount * pct``.
    """
    if channel == "manual":
        if paid_count >= 30:
            return MANUAL_MIN_FEE_KOBO
        divisor = 2 if paid_count >= 15 else 1
        fee_kobo = _percentage_fee_kobo(amount, str(MANUAL_FEE_PERCENT / divisor))
        return max(min(fee_kobo, MANUAL_MAX_FEE_KOBO // divisor), MANUAL_MIN_FEE_KOBO)

    fee_kobo = _percentage_fee_kobo(amount, str(STOREFRONT_FEE_PERCENT))
    return min(
        max(fee_kobo, STOREFRONT_MIN_FEE_KOBO),
        fee_cap_kobo(amount, STOREFRONT_CAP_BASE_KOBO, STOREFRONT_CAP_TIER_NAIRA),
    )


class FeatureGate:
    """Check if user has access to features and invoice balance."""

    def __init__(self, db: Session, user_id: int):
        self.db = db
        self.user_id = user_id
        self._user = None

    @property
    def user(self) -> models.User:
        """Lazy load the user without applying obsolete plan transitions."""
        if self._user is None:
            self._user = self.db.query(models.User).filter(models.User.id == self.user_id).first()
            if not self._user:
                raise HTTPException(status_code=404, detail="User not found")
        return self._user

    def _check_subscription_expiry(self) -> None:
        """
        Check if user's Pro/Business subscription has expired.

        When expired:
        - Pro/Business → FREE (lose all premium features)
        - Invoice balance is preserved (they paid for those invoices)
        - FREE users can still buy invoice packs as needed
        """
        user = self._user
        now = dt.datetime.now(dt.timezone.utc)

        # Only Pro and Business have monthly subscriptions that can expire
        if not user.plan.has_monthly_subscription:
            return

        if user.subscription_expires_at is None:
            return  # No expiry set (legacy data)

        expiry = user.subscription_expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=dt.timezone.utc)

        if now > expiry:
            # Subscription has expired - downgrade to FREE (basic invoicing only)
            old_plan = user.plan.value
            user.plan = models.SubscriptionPlan.FREE
            user.subscription_expires_at = None
            # Keep invoice_balance - they paid for those!
            self.db.commit()
            logger.info(
                "Subscription expired for user %s: downgraded from %s to FREE (invoice balance: %d)",
                user.id,
                old_plan,
                getattr(user, "invoice_balance", 0),
            )

    def is_free_tier(self) -> bool:
        """Check if user is on free tier (respects pro_override)."""
        return self.user.effective_plan == models.SubscriptionPlan.FREE

    def is_paid_tier(self) -> bool:
        """Check if user has any paid subscription (not FREE, respects pro_override)."""
        return self.user.effective_plan != models.SubscriptionPlan.FREE

    def can_create_invoice(self) -> tuple[bool, str | None]:
        """
        Check if the wallet can cover at least the minimum manual-invoice fee.

        The precise manual invoice fee is charged at creation; this
        is a cheap pre-gate so we fail fast when the wallet is effectively empty.

        Returns:
            (can_create: bool, error_message: str | None)
        """
        wallet = int(getattr(self.user, "wallet_balance_kobo", 0) or 0)

        if wallet < MANUAL_INVOICE_MIN_FEE_KOBO:
            return False, (
                "Your invoice wallet is empty. Top up to keep creating invoices, "
                "or share your storefront link so customers order and pay online."
            )

        return True, None

    def get_monthly_invoice_count(self) -> int:
        """Return count of revenue invoices created in the current month.

        This is primarily used for dashboards/analytics and legacy UI.
        It does not affect invoice balance enforcement (which is balance-based).
        """
        now = dt.datetime.now(dt.timezone.utc)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        count = (
            self.db.query(func.count(models.Invoice.id))
            .filter(
                models.Invoice.issuer_id == self.user_id,
                models.Invoice.invoice_type == "revenue",
                models.Invoice.created_at >= month_start,
            )
            .scalar()
        )
        return int(count or 0)

    def require_paid_plan(self, feature_name: str = "This feature") -> None:
        """No-op: every feature is free under the commission model.

        Premium tiers were removed — the platform monetises via a flat 3% per
        invoice (wallet on manual, commission on storefront), so all features are
        available to all users. Kept as a no-op so existing call sites are
        unchanged.
        """
        return None

    def check_invoice_creation(self) -> None:
        """
        Check if user can create invoice and raise exception if not.

        Raises:
            HTTPException: 403 if no invoice balance
        """
        can_create, error_msg = self.can_create_invoice()
        if not can_create:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "invoice_wallet_empty",
                    "message": error_msg,
                    "wallet_balance_kobo": int(getattr(self.user, "wallet_balance_kobo", 0) or 0),
                    "topup_from": WALLET_TOPUP_TIERS[0],
                    "purchase_url": "/invoices/purchase-pack",
                },
            )

    def get_monthly_voice_count(self) -> int:
        """
        Get number of voice invoices created this month.
        Used for Pro plan quota enforcement.
        """
        # TODO: Track voice invoices separately in database
        # For now, return 0 (will implement proper tracking in next iteration)
        return 0

    def can_use_voice(self) -> tuple[bool, str | None]:
        """Voice invoicing is included for every merchant."""
        _ = self.user
        return True, None

    def check_voice_quota(self) -> None:
        """Voice invoicing has no plan gate under commission billing."""
        _ = self.user


def require_paid_plan(db: Session, user_id: int, feature_name: str = "This feature") -> None:
    """
    Convenience function to check if user has paid plan.

    Args:
        db: Database session
        user_id: User ID to check
        feature_name: Name of feature for error message

    Raises:
        HTTPException: 403 if user is on free tier
    """
    gate = FeatureGate(db, user_id)
    gate.require_paid_plan(feature_name)


def check_invoice_limit(db: Session, user_id: int) -> None:
    """
    Convenience function to check invoice creation limits.

    Args:
        db: Database session
        user_id: User ID to check

    Raises:
        HTTPException: 403 if invoice limit reached
    """
    gate = FeatureGate(db, user_id)
    gate.check_invoice_creation()


def grant_pro_features(user: models.User, days: int) -> None:
    """Grant/extend prepaid (non-recurring) Pro features for ``days`` days.

    Used by Pro Pack / Pro Features pass purchases. Sets the plan to PRO and
    extends ``subscription_expires_at``. If the user still has active Pro time
    the new window is stacked on top of the current expiry; otherwise it starts
    from now. No Paystack subscription code is set, so there is no auto-renew —
    when the window passes the user lapses back to FREE (invoice balance kept).

    The caller is responsible for committing the session.
    """
    if days <= 0:
        return
    now = dt.datetime.now(dt.timezone.utc)
    current = getattr(user, "subscription_expires_at", None)
    if current is not None and current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    base = current if (current is not None and current > now) else now
    user.plan = models.SubscriptionPlan.PRO
    user.subscription_expires_at = base + dt.timedelta(days=days)
    if getattr(user, "subscription_started_at", None) is None:
        user.subscription_started_at = now


def check_voice_ocr_quota(db: Session, user_id: int) -> None:
    """
    Convenience function to check voice quota for Pro plan.

    Note: OCR feature has been removed. This function now only checks voice quota.
    Kept the old name for backward compatibility with existing code.

    Args:
        db: Database session
        user_id: User ID to check

    Raises:
        HTTPException: 403 if quota exceeded or feature not available
    """
    gate = FeatureGate(db, user_id)
    gate.check_voice_quota()


def require_plan_feature(db: Session, user_id: int, feature_key: str, feature_name: str = None) -> None:
    """All features are included; validate the user and preserve old call sites."""
    _ = (feature_key, feature_name)
    _user = FeatureGate(db, user_id).user
