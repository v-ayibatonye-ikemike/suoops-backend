"""
Instant Welcome Message Task.

Fires immediately when a new user completes signup. This is the ONLY welcome:
the hourly lifecycle sweep (engagement_tasks) starts with later steps.
"""

from __future__ import annotations

import logging

from app.db.session import session_scope
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

WELCOME_BROADCAST_LOG_TYPE = "welcome_broadcast_v1"


@celery_app.task(
    name="welcome.send_instant_welcome",
    autoretry_for=(Exception,),
    retry_backoff=30,
    retry_kwargs={"max_retries": 3},
    soft_time_limit=60,
    time_limit=90,
)
def send_instant_welcome(user_id: int, *, broadcast: bool = False) -> dict:
    """Send THE welcome right after signup (the lifecycle sweep never sends another one).

    Called asynchronously from ``AuthService.complete_signup()`` so the API response
    is not blocked. Centred on the store link, with three tips for the business type.
    Email always (unless opted out); WhatsApp only where policy allows (verified number
    and an open chat window or the approved welcome template).

    Returns:
        dict with keys: email_sent, whatsapp_sent
    """
    from datetime import datetime, timezone

    from app.core.config import settings
    from app.models.models import User
    from app.services import lifecycle_content
    from app.services.lifecycle_messages import deliver_email, deliver_whatsapp, first_name, was_sent

    result = {"email_sent": False, "whatsapp_sent": False}
    log_type = WELCOME_BROADCAST_LOG_TYPE if broadcast else "instant_welcome"

    with session_scope() as db:
        user = db.query(User).filter(User.id == user_id).one_or_none()
        if not user:
            logger.warning("Instant welcome: user %s not found", user_id)
            return result
        if was_sent(db, user_id, log_type):
            logger.info("Instant welcome already sent to user %s", user_id)
            return result

        now = datetime.now(timezone.utc)
        try:
            result["email_sent"] = deliver_email(db, user, log_type, lifecycle_content.welcome(user), now)
        except Exception as e:  # noqa: BLE001 - never retry into a duplicate welcome
            logger.warning("Instant welcome email failed for user %s: %s", user_id, e)
        try:
            result["whatsapp_sent"] = deliver_whatsapp(
                db,
                user,
                f"wa_{log_type}",
                lifecycle_content.welcome_whatsapp(user),
                template=settings.WHATSAPP_TEMPLATE_ACTIVATION_WELCOME,
                template_param=first_name(user),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("Instant welcome WhatsApp failed for user %s: %s", user_id, e)

        logger.info(
            "Instant welcome for user %s: email=%s, wa=%s",
            user_id,
            result["email_sent"],
            result["whatsapp_sent"],
        )

    return result


@celery_app.task(
    name="welcome.broadcast_welcome",
    autoretry_for=(Exception,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 2},
    soft_time_limit=300,
    time_limit=360,
)
def broadcast_welcome() -> dict:
    """Queue the current welcome message once for every reachable account.

    Accounts that already received a welcome (at signup or in an earlier
    broadcast) are skipped, so nobody gets welcomed twice.
    """
    from app.models.models import User, UserEmailLog

    queued = 0
    with session_scope() as db:
        welcomed = db.query(UserEmailLog.user_id).filter(
            UserEmailLog.email_type.in_(("instant_welcome", WELCOME_BROADCAST_LOG_TYPE))
        )
        user_ids = [
            user_id
            for (user_id,) in (
                db.query(User.id)
                .filter((User.email.isnot(None)) | (User.phone.isnot(None)), User.id.notin_(welcomed))
                .order_by(User.id)
                .all()
            )
        ]

    for user_id in user_ids:
        send_instant_welcome.apply_async(
            args=[user_id],
            kwargs={"broadcast": True},
        )
        queued += 1

    logger.info("Welcome broadcast queued for %d accounts", queued)
    return {"success": True, "queued": queued}


# ─────────────────────────────────────────────────────────────────────
# 1-hour activation follow-up
# ─────────────────────────────────────────────────────────────────────
# Scheduled with countdown=3600 from send_instant_welcome. If the user
# still has 0 invoices, send a brief, action-focused WhatsApp nudge
# with a ready-to-copy example they can paste straight back.

FOLLOWUP_LOG_TYPE = "activation_1h_followup"


@celery_app.task(
    name="welcome.send_activation_followup",
    autoretry_for=(Exception,),
    retry_backoff=30,
    retry_kwargs={"max_retries": 2},
    soft_time_limit=30,
    time_limit=45,
)
def send_activation_followup(user_id: int) -> dict:
    """One-hour follow-up for users who didn't create an invoice after signup."""
    # Activation guidance is surfaced in-app; promotional WhatsApp is disabled.
    return {"sent": False, "reason": "in_app_only"}

    from sqlalchemy import func

    from app.models.models import Invoice, User, UserEmailLog

    result = {"sent": False, "reason": ""}

    with session_scope() as db:
        user = db.query(User).filter(User.id == user_id).one_or_none()
        if not user or not user.phone:
            result["reason"] = "user_not_found"
            return result

        # Already created an invoice — no nudge needed
        has_invoice = db.query(func.count(Invoice.id)).filter(Invoice.issuer_id == user_id).scalar()
        if has_invoice:
            result["reason"] = "already_activated"
            return result

        # Already sent this follow-up (idempotent)
        already = (
            db.query(UserEmailLog.id)
            .filter(
                UserEmailLog.user_id == user_id,
                UserEmailLog.email_type == FOLLOWUP_LOG_TYPE,
            )
            .first()
        )
        if already:
            result["reason"] = "already_sent"
            return result

        name = (user.name or "").split()[0] or "there"

        msg = (
            f"Hey {name} 👋\n\n"
            f"You're one message away from your first invoice!\n\n"
            f"Just copy and paste this _(edit the details)_:\n\n"
            f"*invoice Chidi 08012345678, 5000 wig*\n\n"
            f"That's it — I'll create a professional PDF and send it "
            f"to your customer instantly.\n\n"
            f"Try it now 👇"
        )

        try:
            from app.core.whatsapp import get_whatsapp_client
            from app.utils.whatsapp_budget import can_send_whatsapp, record_whatsapp_send

            if not can_send_whatsapp(priority=False):
                result["reason"] = "daily_budget_exhausted"
                return result

            client = get_whatsapp_client()
            if client.send_text(user.phone, msg):
                record_whatsapp_send(priority=False)
                db.add(UserEmailLog(user_id=user_id, email_type=FOLLOWUP_LOG_TYPE))
                db.commit()
                result["sent"] = True
                logger.info("Sent 1-hour follow-up to user %s", user_id)
            else:
                # Outside 24h window — use template fallback
                from app.core.config import settings as _settings

                tpl = _settings.WHATSAPP_TEMPLATE_WIN_BACK
                if tpl:
                    lang = _settings.WHATSAPP_TEMPLATE_LANGUAGE or "en"
                    components = [{"type": "body", "parameters": [{"type": "text", "text": name}]}]
                    if client.send_template(user.phone, tpl, lang, components):
                        record_whatsapp_send(priority=False)
                        db.add(UserEmailLog(user_id=user_id, email_type=FOLLOWUP_LOG_TYPE))
                        db.commit()
                        result["sent"] = True
        except Exception as e:
            logger.warning("1-hour follow-up failed for user %s: %s", user_id, e)
            result["reason"] = str(e)

    return result


# ─────────────────────────────────────────────────────────────────────
# First-paid-invoice referral nudge
# ─────────────────────────────────────────────────────────────────────
# Trigger: dispatched from InvoiceStatusMixin.update_status when an invoice
# transitions to "paid". We only actually message the user when this is
# their FIRST paid invoice — that's the moment of peak motivation
# ("SuoOps got me paid!") so the referral ask lands well.
def _valid_wa_phone(phone: str | None) -> bool:
    digits = (phone or "").strip().lstrip("+")
    return digits.isdigit() and len(digits) >= 10


def _professionalism_score_message(db, user_id: int, first_name: str, *, paid: bool) -> str:
    """Build the WhatsApp professionalism-score nudge."""
    from app.services.analytics_service import calculate_professionalism_score

    score = calculate_professionalism_score(db, user_id)
    pct = int(score.get("score", 0) or 0)
    level = score.get("level", "")
    tips = [t for t in (score.get("tips") or []) if t][:3]

    header = f"🎉 *You just got paid, {first_name}!*" if paid else f"🧾 *Nice — invoice created, {first_name}!*"
    lines = [
        header,
        "",
        f"📊 Your *professionalism score* is *{pct}%*" + (f" ({level})" if level else "") + ".",
        "A complete profile builds trust — businesses that look professional " "get paid faster.",
    ]
    if pct < 100 and tips:
        lines.append("")
        lines.append("*Quick wins:*")
        lines.extend(f"• {t}" for t in tips)
    lines.append("")
    lines.append("👉 Finish setup: suoops.com/dashboard/settings")
    return "\n".join(lines)


def _score_sent_today(db, user_id: int) -> bool:
    from datetime import datetime, timezone

    from app.models.models import UserEmailLog

    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    return (
        db.query(UserEmailLog.id)
        .filter(
            UserEmailLog.user_id == user_id,
            UserEmailLog.email_type == f"wa_proscore_{today}",
        )
        .first()
        is not None
    )


def _record_score_today(db, user_id: int) -> None:
    from datetime import datetime, timezone

    from app.models.models import UserEmailLog

    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    db.add(UserEmailLog(user_id=user_id, email_type=f"wa_proscore_{today}"))
    db.flush()


@celery_app.task(
    name="engagement.send_daily_professionalism_score",
    autoretry_for=(Exception,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 2},
    soft_time_limit=30,
    time_limit=45,
)
def send_daily_professionalism_score(user_id: int) -> dict:
    """WhatsApp professionalism-score nudge, at most once per calendar day.

    Dispatched whenever a business creates a revenue invoice. Deduped to once a
    day per user and capped by the daily WhatsApp marketing budget.
    """
    # Profile guidance is surfaced in-app; promotional WhatsApp is disabled.
    return {"sent": False, "skipped_reason": "in_app_only"}

    from app.models.models import User

    result: dict = {"sent": False, "skipped_reason": None}
    with session_scope() as db:
        user = db.query(User).filter(User.id == user_id).one_or_none()
        if not user or not _valid_wa_phone(user.phone):
            result["skipped_reason"] = "no_user_or_phone"
            return result
        if _score_sent_today(db, user.id):
            result["skipped_reason"] = "already_today"
            return result

        from app.utils.whatsapp_budget import can_send_whatsapp, record_whatsapp_send

        if not can_send_whatsapp():
            result["skipped_reason"] = "budget"
            return result

        try:
            from app.core.whatsapp import get_whatsapp_client

            first_name = (user.name or "there").split()[0]
            msg = _professionalism_score_message(db, user.id, first_name, paid=False)
            get_whatsapp_client().send_text(user.phone, msg)
            record_whatsapp_send()
            _record_score_today(db, user.id)
            result["sent"] = True
            logger.info("Daily professionalism nudge sent to user %s", user_id)
        except Exception as e:
            logger.warning("Daily professionalism nudge failed for user %s: %s", user_id, e)
            result["skipped_reason"] = f"error: {e}"
    return result


FIRST_PAID_REFERRAL_LOG_TYPE = "first_paid_referral_nudge"


@celery_app.task(
    name="referral.send_first_paid_nudge",
    autoretry_for=(Exception,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 2},
    soft_time_limit=30,
    time_limit=45,
)
def send_first_paid_referral_nudge(user_id: int) -> dict:
    """Send a one-time referral nudge after the user's first paid invoice.

    Idempotent — guarded by ``UserEmailLog`` so retries / repeated paid
    transitions don't spam the user.
    """
    # Referral/profile guidance is surfaced in-app; promotional WhatsApp is disabled.
    return {"sent": False, "skipped_reason": "in_app_only"}

    from sqlalchemy import func

    from app.models import models
    from app.models.models import User, UserEmailLog

    result = {"sent": False, "skipped_reason": None}

    with session_scope() as db:
        user = db.query(User).filter(User.id == user_id).one_or_none()
        if not user or not user.phone:
            result["skipped_reason"] = "no_user_or_phone"
            return result

        # Dedup: only ever send this nudge once per user
        already = (
            db.query(UserEmailLog.id)
            .filter(
                UserEmailLog.user_id == user_id,
                UserEmailLog.email_type == FIRST_PAID_REFERRAL_LOG_TYPE,
            )
            .first()
        )
        if already:
            result["skipped_reason"] = "already_sent"
            return result

        # Confirm this really is the first paid invoice — guards against
        # races where status.py dispatches before checking, or back-fills.
        paid_count = (
            db.query(func.count(models.Invoice.id))
            .filter(
                models.Invoice.issuer_id == user_id,
                models.Invoice.status == "paid",
            )
            .scalar()
            or 0
        )
        if paid_count > 1:
            result["skipped_reason"] = "not_first_paid"
            db.add(UserEmailLog(user_id=user_id, email_type=FIRST_PAID_REFERRAL_LOG_TYPE))
            db.flush()
            return result

        try:
            from app.core.whatsapp import get_whatsapp_client

            first_name = (user.name or "there").split()[0]
            msg = _professionalism_score_message(db, user_id, first_name, paid=True)

            get_whatsapp_client().send_text(user.phone, msg)

            # Also mark the daily key so the creation-triggered nudge doesn't
            # double up on the same day.
            _record_score_today(db, user_id)
            db.add(UserEmailLog(user_id=user_id, email_type=FIRST_PAID_REFERRAL_LOG_TYPE))
            db.flush()
            result["sent"] = True
            logger.info("First-paid professionalism nudge sent to user %s", user_id)
        except Exception as e:
            logger.warning("First-paid professionalism nudge failed for user %s: %s", user_id, e)
            result["skipped_reason"] = f"error: {e}"

    return result
