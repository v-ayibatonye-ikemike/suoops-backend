"""
User Engagement Email Tasks.

Hourly lifecycle sweep for businesses (Lagos daytime only):
- New-business steps chosen by hours since signup: verify the WhatsApp number (unverified
  owners only), first-order tips at ~24h, honest pricing at ~3 days, help at 7 and 14 days.
- Milestone celebrations (first invoice, first store order, first payment with a referral ask).
- "Share your store link" once for live stores with no orders, and a gentle 30-day win-back.
- Monetization: nudge to keep the prepaid wallet topped up once value is felt.
The instant welcome (welcome_tasks) is the only welcome; nothing here sends another one.
Opted-out businesses and retention-managed businesses are skipped.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import func, or_

from app.core.config import settings
from app.db.session import session_scope
from app.services.lifecycle_messages import (
    LAGOS,
    audience_filters,
    can_email,
    deliver_email,
    deliver_whatsapp,
    first_name,
    in_send_window,
    referral_link,
)
from app.services.merchant_retention import pilot_protected, pilot_protected_ids
from app.utils.smtp import send_smtp_email as _send_smtp_email
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

# Jinja2 template setup
_template_dir = Path(__file__).parent.parent.parent.parent / "templates" / "email"
_jinja_env = Environment(
    loader=FileSystemLoader(str(_template_dir)),
    autoescape=select_autoescape(["html", "xml"]),
)

# ── Email type constants ─────────────────────────────────────────────
# New-business steps (one-time sends, keyed in UserEmailLog)
STEP_VERIFY_PHONE = "lifecycle_verify_phone"
STEP_FIRST_ORDER = "lifecycle_first_order_24h"
EMAIL_DAILY_HABIT = "activation_day3"  # honest pricing explainer
EMAIL_NUDGE_DAY7 = "activation_day7"
EMAIL_NUDGE_DAY14 = "activation_day14"
STEP_STORE_SHARE = "lifecycle_store_share"
WINBACK_PREFIX = "lifecycle_winback_"  # + Lagos date, so it can repeat (at most every 60 days)

# Celebrations (once per user)
CELEBRATE_FIRST_INVOICE = "email_first_invoice"
CELEBRATE_FIRST_PAID = "celebrate_first_paid"
CELEBRATE_FIRST_STORE_ORDER = "celebrate_first_store_order"
CELEBRATIONS = (CELEBRATE_FIRST_INVOICE, CELEBRATE_FIRST_PAID, CELEBRATE_FIRST_STORE_ORDER)

# Monetization (one-time sends based on behavior)
EMAIL_3_INVOICES_SENT = "monetization_3_invoices"
EMAIL_80PCT_LIMIT = "monetization_80pct_limit"
EMAIL_LIMIT_REACHED = "monetization_limit_reached"


def _was_sent(db, user_id: int, email_type: str) -> bool:
    """Check if this email type was already sent to this user."""
    from app.models.models import UserEmailLog

    return (
        db.query(UserEmailLog.id).filter(UserEmailLog.user_id == user_id, UserEmailLog.email_type == email_type).first()
        is not None
    )


def _record_sent(db, user_id: int, email_type: str) -> None:
    """Record that this email type was sent to this user."""
    from app.models.models import UserEmailLog

    db.add(UserEmailLog(user_id=user_id, email_type=email_type))
    db.flush()


def _get_user_name(user) -> str:
    """Get a display name from user, falling back to 'there'."""
    return user.name.split()[0] if user.name else "there"


# ── WhatsApp template helper ─────────────────────────────────────────


def _send_wa_template(
    phone: str | None,
    template_name: str | None,
    params: list[str],
    wa_type: str,
    db,
    user_id: int,
    priority: bool = False,
) -> bool:
    """Send a WhatsApp template if configured, not yet sent, and within budget.

    Tracks delivery via ``UserEmailLog`` using ``wa_`` prefixed types
    so templates are never sent twice to the same user.
    Returns True if the template was delivered successfully.
    """
    if not phone or not template_name:
        return False

    if _was_sent(db, user_id, wa_type):
        return False

    # Check daily WhatsApp budget before sending
    from app.utils.whatsapp_budget import can_send_whatsapp, record_whatsapp_send

    if not can_send_whatsapp(priority=priority):
        logger.debug("WhatsApp daily budget exceeded, skipping %s for user %s", wa_type, user_id)
        return False

    try:
        from app.core.whatsapp import get_whatsapp_client

        client = get_whatsapp_client()
        lang = settings.WHATSAPP_TEMPLATE_LANGUAGE or "en"
        components = (
            [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": p} for p in params],
                }
            ]
            if params
            else None
        )

        ok = client.send_template(phone, template_name, lang, components)
        if ok:
            _record_sent(db, user_id, wa_type)
            record_whatsapp_send(priority=priority)
        return ok
    except Exception as e:
        logger.warning(
            "WhatsApp template '%s' failed for user %s: %s",
            template_name,
            user_id,
            e,
        )
        return False


# ── Main scheduled task ──────────────────────────────────────────────

# Celebrations are sent at most once per user, and only for a milestone reached in the last
# few days (so a deploy never congratulates long-standing businesses on old milestones).
CELEBRATION_MAX_AGE = timedelta(days=3)
# Never more than one lifecycle message to the same person within this gap.
MIN_GAP = timedelta(hours=20)
# New-business steps only look at signups this recent.
NEW_USER_WINDOW = timedelta(days=17)
STORE_SHARE_MAX_AGE = timedelta(days=60)
STORE_SHARE_AFTER = timedelta(hours=72)
# The owner's own visits count as views, so a handful of views still means "not shared".
STORE_SHARE_MAX_VIEWS = 10
WINBACK_DORMANT = timedelta(days=30)
WINBACK_EVERY = timedelta(days=60)
WINBACK_LOCAL_HOUR = 10  # Lagos time; win-back and wallet emails go out once a day at this hour
MAX_SENDS_PER_RUN = 300


@dataclass(frozen=True)
class Step:
    key: str
    start: timedelta
    end: timedelta
    needs_verified: bool = True
    whatsapp: bool = False


# Elapsed time since signup (not calendar days), so the signup hour never makes anyone miss a step.
# Windows are wide enough that each one contains Lagos daytime hours.
NEW_USER_STEPS: tuple[Step, ...] = (
    Step(STEP_VERIFY_PHONE, timedelta(hours=20), timedelta(days=14), needs_verified=False),
    Step(STEP_FIRST_ORDER, timedelta(hours=24), timedelta(hours=72), whatsapp=True),
    Step(EMAIL_DAILY_HABIT, timedelta(hours=72), timedelta(days=7)),
    Step(EMAIL_NUDGE_DAY7, timedelta(days=7), timedelta(days=10), whatsapp=True),
    Step(EMAIL_NUDGE_DAY14, timedelta(days=14), timedelta(days=17), whatsapp=True),
)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def due_step(
    age: timedelta,
    *,
    phone_verified: bool,
    activated: bool,
    sent: set[str],
) -> Step | None:
    """The single new-business step due now, or None.

    Unverified owners only get the one "verify your WhatsApp number" nudge — every other
    step assumes they can send invoices on WhatsApp. Activated businesses (an invoice or a
    store order) get no activation nudges.
    """
    for step in NEW_USER_STEPS:
        if not step.start <= age < step.end or step.key in sent:
            continue
        if step.key == STEP_VERIFY_PHONE:
            if not phone_verified:
                return step
            continue
        if phone_verified and not activated:
            return step
    return None


def _recently_messaged(sent_at: list[datetime], now: datetime) -> bool:
    return any(now - _aware(at) < MIN_GAP for at in sent_at)


@celery_app.task(
    name="engagement.send_lifecycle_emails",
    autoretry_for=(Exception,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 2},
    soft_time_limit=600,
    time_limit=660,
)
def send_engagement_emails() -> dict[str, Any]:
    """Hourly lifecycle sweep (Beat runs it at :05 every hour).

    Sends only between 08:00 and 20:00 Lagos time:
    1. New-business steps chosen by hours since signup (verify number, first-order tips,
       pricing, day 7 and day 14 help), one message per person per 20 hours.
    2. Milestone celebrations that couldn't go out right away (night-time events, first
       store orders).
    3. "Share your store link" once for live stores without orders.
    4. Once a day at 10:00: wallet emails and the gentle 30-day win-back.
    """
    now = datetime.now(timezone.utc)
    stats: dict[str, int] = {
        "activation_sent": 0,
        "celebrations_sent": 0,
        "store_share_sent": 0,
        "winback_sent": 0,
        "monetization_sent": 0,
        "tips_sent": 0,
        "phone_nudge_sent": 0,
        "whatsapp_sent": 0,
        "skipped": 0,
        "failed": 0,
    }
    if not in_send_window(now):
        return {"success": True, "outside_send_window": True, **stats}

    with session_scope() as db:
        _run_new_user_steps(db, now, stats)
        _run_celebrations(db, now, stats)
        _run_store_share(db, now, stats)
        if now.astimezone(LAGOS).hour == WINBACK_LOCAL_HOUR:
            _run_monetization(db, now, stats)
            _run_winback(db, now, stats)

    logger.info("Lifecycle sweep complete: %s", stats)
    return {"success": True, **stats}


def _sent_by_user(db, user_ids: list[int]) -> dict[int, dict[str, datetime]]:
    from app.models.models import UserEmailLog

    sent: dict[int, dict[str, datetime]] = {uid: {} for uid in user_ids}
    if user_ids:
        for uid, kind, at in db.query(UserEmailLog.user_id, UserEmailLog.email_type, UserEmailLog.sent_at).filter(
            UserEmailLog.user_id.in_(user_ids)
        ):
            sent[uid][kind] = at
    return sent


def _activity_counts(db, user_ids: list[int]) -> tuple[dict[int, int], dict[int, int]]:
    """(revenue invoices, storefront orders incl. logged ones) per user, in two grouped queries."""
    from app.models.models import Invoice, StorefrontRequest

    if not user_ids:
        return {}, {}
    invoices = dict(
        db.query(Invoice.issuer_id, func.count(Invoice.id))
        .filter(Invoice.issuer_id.in_(user_ids), Invoice.invoice_type == "revenue")
        .group_by(Invoice.issuer_id)
        .all()
    )
    orders = dict(
        db.query(StorefrontRequest.user_id, func.count(StorefrontRequest.id))
        .filter(StorefrontRequest.user_id.in_(user_ids))
        .group_by(StorefrontRequest.user_id)
        .all()
    )
    return invoices, orders


def _run_new_user_steps(db, now: datetime, stats: dict[str, int]) -> None:
    from app.models.models import User

    users = (
        db.query(User)
        .filter(
            User.created_at >= now - NEW_USER_WINDOW,
            User.created_at <= now - NEW_USER_STEPS[0].start,
            *audience_filters(db),
        )
        .order_by(User.id)
        .all()
    )
    ids = [u.id for u in users]
    sent = _sent_by_user(db, ids)
    invoices, orders = _activity_counts(db, ids)
    for user in users:
        if _total_sent(stats) >= MAX_SENDS_PER_RUN:
            return
        try:
            _process_user(db, user, now, stats, sent[user.id], invoices.get(user.id, 0) + orders.get(user.id, 0) > 0)
        except Exception:  # noqa: BLE001 - one business must not stop the sweep
            db.rollback()
            logger.exception("Lifecycle step failed for user %s", user.id)
            stats["failed"] += 1


def _total_sent(stats: dict[str, int]) -> int:
    return sum(v for k, v in stats.items() if k.endswith("_sent"))


def _process_user(db, user, now: datetime, stats: dict[str, int], sent: dict[str, datetime], activated: bool) -> None:
    """Send the one new-business step due for this user, if any."""
    step = due_step(
        now - _aware(user.created_at),
        phone_verified=bool(user.phone_verified),
        activated=activated,
        sent=set(sent),
    )
    if step is None:
        stats["skipped"] += 1
        return
    if _recently_messaged(list(sent.values()), now) or pilot_protected(db, user.id, now, respect_global_outreach=False):
        stats["skipped"] += 1
        return
    email = _step_email(user, step.key)
    if deliver_email(db, user, step.key, email, now):
        stats["phone_nudge_sent" if step.key == STEP_VERIFY_PHONE else "activation_sent"] += 1
    if step.whatsapp and _step_whatsapp(db, user, step.key):
        stats["whatsapp_sent"] += 1


def _step_email(user, key: str):
    from app.services import lifecycle_content as content

    return {
        STEP_VERIFY_PHONE: content.verify_phone,
        STEP_FIRST_ORDER: content.first_order,
        EMAIL_DAILY_HABIT: content.pricing,
        EMAIL_NUDGE_DAY7: lambda u: content.week_nudge(u, 7),
        EMAIL_NUDGE_DAY14: lambda u: content.week_nudge(u, 14),
    }[key](user)


def _step_whatsapp(db, user, key: str) -> bool:
    from app.services import lifecycle_content as content

    text = {
        STEP_FIRST_ORDER: content.first_order_whatsapp,
        EMAIL_NUDGE_DAY7: lambda u: content.week_nudge_whatsapp(u, 7),
        EMAIL_NUDGE_DAY14: lambda u: content.week_nudge_whatsapp(u, 14),
    }[key](user)
    return deliver_whatsapp(db, user, f"wa_{key}", text, template_param=first_name(user))


# ── Celebrations ─────────────────────────────────────────────────────


def milestone_at(db, user_id: int, kind: str) -> datetime | None:
    """When the business first reached this milestone (None if it hasn't)."""
    from app.models.models import Invoice, StorefrontRequest

    if kind == CELEBRATE_FIRST_INVOICE:
        return (
            db.query(func.min(Invoice.created_at))
            .filter(
                Invoice.issuer_id == user_id,
                Invoice.invoice_type == "revenue",
                or_(Invoice.channel.is_(None), Invoice.channel != "storefront"),
            )
            .scalar()
        )
    if kind == CELEBRATE_FIRST_PAID:
        return (
            db.query(func.min(func.coalesce(Invoice.paid_at, Invoice.status_updated_at)))
            .filter(
                Invoice.issuer_id == user_id,
                Invoice.invoice_type == "revenue",
                Invoice.status == "paid",
                or_(Invoice.payment_review_status.is_(None), Invoice.payment_review_status == "approved"),
            )
            .scalar()
        )
    if kind == CELEBRATE_FIRST_STORE_ORDER:
        firsts = [
            db.query(func.min(StorefrontRequest.created_at))
            .filter(
                StorefrontRequest.user_id == user_id,
                StorefrontRequest.source == "store",
            )
            .scalar(),
            db.query(func.min(Invoice.created_at))
            .filter(
                Invoice.issuer_id == user_id,
                Invoice.channel == "storefront",
            )
            .scalar(),
        ]
        found = [_aware(at) for at in firsts if at]
        return min(found) if found else None
    raise ValueError(f"Unknown milestone {kind}")


def _celebrate(db, user, kind: str, now: datetime) -> bool:
    from app.services import lifecycle_content as content

    reached = milestone_at(db, user.id, kind)
    if reached is None or now - _aware(reached) > CELEBRATION_MAX_AGE:
        return False
    if kind == CELEBRATE_FIRST_PAID:
        link = referral_link(db, user.id)
        sent = deliver_email(db, user, kind, content.first_paid(user, link), now)
        deliver_whatsapp(db, user, f"wa_{kind}", content.first_paid_whatsapp(user, link))
        return sent
    email = content.first_invoice(user) if kind == CELEBRATE_FIRST_INVOICE else content.first_store_order(user)
    return deliver_email(db, user, kind, email, now)


@celery_app.task(
    name="engagement.celebrate_milestone",
    autoretry_for=(Exception,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 2},
    soft_time_limit=60,
    time_limit=90,
)
def celebrate_milestone(user_id: int, kind: str) -> dict[str, Any]:
    """Congratulate a business right after a milestone (sent once, in Lagos daytime).

    Night-time milestones are picked up by the next daytime sweep instead.
    """
    from app.models.models import User

    now = datetime.now(timezone.utc)
    if kind not in CELEBRATIONS:
        return {"sent": False, "reason": "unknown_kind"}
    if not in_send_window(now):
        return {"sent": False, "reason": "outside_send_window"}
    with session_scope() as db:
        user = db.get(User, user_id)
        if user is None:
            return {"sent": False, "reason": "user_not_found"}
        return {"sent": _celebrate(db, user, kind, now)}


def queue_celebration(user_id: int, kind: str) -> None:
    """Queue a celebration without ever affecting the caller (payment, invoice or order flows)."""
    try:
        celebrate_milestone.delay(user_id, kind)
    except Exception:  # noqa: BLE001 - a queue outage must never break a payment or invoice
        logger.exception("Failed to queue %s celebration for user %s", kind, user_id)


def _run_celebrations(db, now: datetime, stats: dict[str, int]) -> None:
    """Catch up on milestones from the last few days that weren't celebrated yet."""
    from app.models.models import Invoice, StorefrontRequest, User, UserEmailLog

    since = now - CELEBRATION_MAX_AGE
    # Only businesses whose FIRST milestone is recent, so busy businesses aren't re-checked hourly.
    revenue = (Invoice.invoice_type == "revenue",)
    store_requests = (
        db.query(StorefrontRequest.user_id)
        .filter(StorefrontRequest.source == "store")
        .group_by(StorefrontRequest.user_id)
        .having(func.min(StorefrontRequest.created_at) >= since)
    )
    store_invoices = (
        db.query(Invoice.issuer_id)
        .filter(Invoice.channel == "storefront")
        .group_by(Invoice.issuer_id)
        .having(func.min(Invoice.created_at) >= since)
    )
    candidates = {
        CELEBRATE_FIRST_INVOICE: db.query(Invoice.issuer_id)
        .filter(*revenue, or_(Invoice.channel.is_(None), Invoice.channel != "storefront"))
        .group_by(Invoice.issuer_id)
        .having(func.min(Invoice.created_at) >= since),
        CELEBRATE_FIRST_PAID: db.query(Invoice.issuer_id)
        .filter(
            *revenue,
            Invoice.status == "paid",
            or_(Invoice.payment_review_status.is_(None), Invoice.payment_review_status == "approved"),
        )
        .group_by(Invoice.issuer_id)
        .having(func.min(func.coalesce(Invoice.paid_at, Invoice.status_updated_at)) >= since),
        # _celebrate re-checks the earliest of both sources.
        CELEBRATE_FIRST_STORE_ORDER: store_requests.union(store_invoices),
    }
    for kind, query in candidates.items():
        done = db.query(UserEmailLog.user_id).filter(UserEmailLog.email_type == kind)
        eligible = db.query(User.id).filter(User.id.in_(query), User.id.notin_(done), *audience_filters(db))
        user_ids = sorted(uid for (uid,) in eligible.all())
        for user_id in user_ids:
            if _total_sent(stats) >= MAX_SENDS_PER_RUN:
                return
            user = db.get(User, user_id)
            if user is None:
                continue
            try:
                if _celebrate(db, user, kind, now):
                    stats["celebrations_sent"] += 1
            except Exception:  # noqa: BLE001
                db.rollback()
                logger.exception("Celebration %s failed for user %s", kind, user_id)
                stats["failed"] += 1


# ── Store link not shared ────────────────────────────────────────────


def _run_store_share(db, now: datetime, stats: dict[str, int]) -> None:
    from app.models.models import Invoice, StorefrontRequest, User, UserEmailLog

    has_order = (
        db.query(StorefrontRequest.user_id)
        .filter(StorefrontRequest.source == "store")
        .union(db.query(Invoice.issuer_id).filter(Invoice.channel == "storefront"))
    )
    done = db.query(UserEmailLog.user_id).filter(UserEmailLog.email_type == STEP_STORE_SHARE)
    users = (
        db.query(User)
        .filter(
            User.storefront_enabled.is_(True),
            User.storefront_slug.isnot(None),
            or_(User.store_status.is_(None), User.store_status == "active"),
            User.phone_verified.is_(True),
            User.created_at <= now - STORE_SHARE_AFTER,
            User.created_at >= now - STORE_SHARE_MAX_AGE,
            func.coalesce(User.storefront_views, 0) < STORE_SHARE_MAX_VIEWS,
            User.id.notin_(has_order),
            User.id.notin_(done),
            User.id.notin_(pilot_protected_ids(db, now)),
            *audience_filters(db),
        )
        .order_by(User.id)
        .all()
    )
    if not users:
        return
    sent = _sent_by_user(db, [u.id for u in users])
    from app.services import lifecycle_content as content

    for user in users:
        if _total_sent(stats) >= MAX_SENDS_PER_RUN:
            return
        if _recently_messaged(list(sent[user.id].values()), now) or pilot_protected(
            db, user.id, now, respect_global_outreach=False
        ):
            stats["skipped"] += 1
            continue
        if deliver_email(db, user, STEP_STORE_SHARE, content.store_share(user), now):
            stats["store_share_sent"] += 1


# ── Win-back (30+ days quiet) ────────────────────────────────────────


def winback_due(
    *,
    signed_up: datetime,
    last_activity: datetime | None,
    last_winback: datetime | None,
    now: datetime,
) -> bool:
    """Signed up 30+ days ago, nothing in the last 30 days, and no win-back in the last 60."""
    if now - _aware(signed_up) < WINBACK_DORMANT:
        return False
    if last_activity is not None and now - _aware(last_activity) < WINBACK_DORMANT:
        return False
    return last_winback is None or now - _aware(last_winback) >= WINBACK_EVERY


def _run_winback(db, now: datetime, stats: dict[str, int]) -> None:
    from app.models.models import Invoice, StorefrontRequest, User, UserEmailLog

    if settings.RETENTION_OUTREACH_ENABLED:
        return  # the retention pilot owns dormant-merchant outreach while it runs
    quiet_since = now - WINBACK_DORMANT
    recent_invoice = db.query(Invoice.issuer_id).filter(
        Invoice.invoice_type == "revenue",
        Invoice.created_at >= quiet_since,
    )
    recent_order = db.query(StorefrontRequest.user_id).filter(StorefrontRequest.created_at >= quiet_since)
    # Any win-back (this one or the older churn campaign) in the last 60 days counts.
    recent_winback = db.query(UserEmailLog.user_id).filter(
        or_(UserEmailLog.email_type.like(f"{WINBACK_PREFIX}%"), UserEmailLog.email_type.like("churn_winback_%")),
        UserEmailLog.sent_at >= now - WINBACK_EVERY,
    )
    users = (
        db.query(User)
        .filter(
            User.created_at <= quiet_since,
            User.phone_verified.is_(True),
            User.id.notin_(recent_invoice),
            User.id.notin_(recent_order),
            User.id.notin_(recent_winback),
            # Filter blocked businesses here, not after a LIMIT, so they can't starve the queue.
            User.id.notin_(pilot_protected_ids(db, now)),
            *audience_filters(db),
        )
        .order_by(User.id)
        .limit(MAX_SENDS_PER_RUN)
        .all()
    )
    from app.services import lifecycle_content as content

    key = f"{WINBACK_PREFIX}{now.astimezone(LAGOS):%Y%m%d}"
    for user in users:
        if _total_sent(stats) >= MAX_SENDS_PER_RUN:
            return
        if pilot_protected(db, user.id, now):
            stats["skipped"] += 1
            continue
        try:
            if deliver_email(db, user, key, content.winback(user), now):
                stats["winback_sent"] += 1
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("Win-back failed for user %s", user.id)
            stats["failed"] += 1


# ── Wallet emails for active businesses ──────────────────────────────


def _run_monetization(db, now: datetime, stats: dict[str, int]) -> None:
    from app.models.models import Invoice, User

    counts = dict(
        db.query(Invoice.issuer_id, func.count(Invoice.id))
        .filter(Invoice.invoice_type == "revenue")
        .group_by(Invoice.issuer_id)
        .all()
    )
    if not counts:
        return
    users = db.query(User).filter(User.id.in_(list(counts)), *audience_filters(db)).order_by(User.id).all()
    for user in users:
        try:
            if user.plan.value != "free" or not can_email(db, user) or pilot_protected(db, user.id, now):
                continue
            if _send_monetization(db, user, _get_user_name(user), counts[user.id], stats):
                db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("Wallet email failed for user %s", user.id)
            stats["failed"] += 1


def _send_monetization(db, user, name: str, invoice_count: int, stats: dict[str, int]) -> bool:
    """Send monetization email if user hits a threshold. Returns True if sent."""
    wallet_kobo = getattr(user, "wallet_balance_kobo", 0) or 0
    wallet_naira = wallet_kobo // 100

    # Wallet empty
    if wallet_kobo <= 0 and not _was_sent(db, user.id, EMAIL_LIMIT_REACHED):
        subject = "Your invoice wallet is empty"
        headline = "Top up to keep invoicing"
        body = (
            f"You've sent {invoice_count} invoices — that's great progress! "
            "Your invoice wallet is now empty. Top up to keep creating manual "
            "invoices (standard 0.2%, min ₦50, max ₦200, with monthly discounts)."
        )
        tip = "Top up ₦1,250, ₦5,000 or ₦20,000 in Settings → Billing."
        cta_url = "https://suoops.com/dashboard/billing/purchase"
        cta_label = "Top up wallet →"
        email_type = EMAIL_LIMIT_REACHED

    # Wallet low (under ₦50)
    elif 0 < wallet_naira < 50 and not _was_sent(db, user.id, EMAIL_80PCT_LIMIT):
        subject = f"Wallet low: ₦{wallet_naira} left"
        headline = "Almost out — top up soon"
        body = (
            f"You've sent {invoice_count} invoices so far — you're clearly getting value from SuoOps. "
            f"Your wallet is down to ₦{wallet_naira}. Top up so invoicing never pauses "
            "(standard 0.2% per manual invoice, min ₦50, max ₦200, with monthly discounts)."
        )
        tip = "Top up before you run out so there's no interruption."
        cta_url = "https://suoops.com/dashboard/billing/purchase"
        cta_label = "Top up wallet →"
        email_type = EMAIL_80PCT_LIMIT

    # After 3 invoices sent (soft mention)
    elif invoice_count >= 3 and not _was_sent(db, user.id, EMAIL_3_INVOICES_SENT):
        subject = "You've sent 3 invoices — keep going!"
        headline = "You're on a Roll 🎉"
        body = (
            f"You've already sent {invoice_count} invoices through SuoOps. "
            "You're building a real record of your business — and every feature is "
            "included. Manual invoices cost ₦50–₦200, with discounts after 15 paid sales each month."
        )
        tip = None
        cta_url = "https://suoops.com/dashboard"
        cta_label = "Back to Dashboard →"
        email_type = EMAIL_3_INVOICES_SENT

    else:
        return False

    template = _jinja_env.get_template("engagement_tip.html")
    html = template.render(
        name=name,
        headline=headline,
        body_text=body,
        tip_text=tip,
        cta_url=cta_url,
        cta_label=cta_label,
    )
    plain = f"Hi {name},\n\n{body}\n\n{'💡 ' + tip if tip else ''}\n\n{cta_url}\n\n— SuoOps"

    if _send_smtp_email(user.email, subject, html, plain):
        _record_sent(db, user.id, email_type)
        stats["monetization_sent"] += 1
        logger.info("Sent monetization email '%s' to user %s", email_type, user.id)
    else:
        stats["failed"] += 1

    # Email already delivered this nudge — no duplicate WhatsApp send. Owners
    # have an email on file; WhatsApp is reserved for customer-facing collection
    # (which drives payment) so we don't pay for redundant owner nudges.

    return True
