"""New-business lifecycle messages: copy, who may get them, and safe delivery.

Every lifecycle email (welcome, nudges, celebrations, win-back) goes through
``deliver_email`` so it:
- reserves a ``UserEmailLog`` row first (unique per user and type), so retries and
  parallel workers never send the same message twice;
- respects the business-email opt-out (``MerchantLifecycle.email_opted_out``, set by the
  "Stop business emails" link) and the bounce/complaint suppression list;
- carries List-Unsubscribe headers, a "Manage emails" link and the "SuoOps" sender name.

Numbers in the copy come from code constants, never from hand-typed prices.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.models.models import EmailSuppression, User, UserEmailLog
from app.models.retention_models import MerchantLifecycle
from app.models.team_models import TeamMember

logger = logging.getLogger(__name__)

LAGOS = ZoneInfo("Africa/Lagos")
# Lifecycle messages only go out between 08:00 and 20:00 Lagos time.
SEND_START_HOUR = 8
SEND_END_HOUR = 20
SENDER_NAME = "SuoOps"
REPLY_TO = "support@suoops.com"
SITE = "https://suoops.com"
MANAGE_EMAILS_URL = f"{SITE}/dashboard/settings"

STARTER_CREDIT_KOBO = int(User.__table__.c.wallet_balance_kobo.default.arg)

_templates = Environment(
    loader=FileSystemLoader(str(Path(__file__).resolve().parents[2] / "templates" / "email")),
    autoescape=select_autoescape(["html", "xml"]),
)


def naira(kobo: int) -> str:
    return f"₦{kobo // 100:,}"


def referral_credit_kobo() -> int:
    from app.services.referral_rewards import REFERRAL_WALLET_CREDIT_KOBO

    return REFERRAL_WALLET_CREDIT_KOBO


def pricing_line() -> str:
    return (
        f"{naira(STARTER_CREDIT_KOBO)} credit is on us. You pay a small fee only when you send an invoice "
        "— no monthly plans."
    )


def referral_ask() -> str:
    return f"Know another business? Refer them — you both get {naira(referral_credit_kobo())} credit."


def in_send_window(now: dt.datetime) -> bool:
    """True during Lagos daytime, when a lifecycle message is welcome."""
    return SEND_START_HOUR <= now.astimezone(LAGOS).hour < SEND_END_HOUR


def first_name(user: User) -> str:
    parts = (user.name or "").split()
    return parts[0][:40] if parts else "there"


def store_url(user: User) -> str | None:
    slug = (user.storefront_slug or "").strip()
    return f"{settings.FRONTEND_URL.rstrip('/')}/store/{slug}" if slug else None


def store_live(user: User) -> bool:
    return bool(user.storefront_slug and user.storefront_visible)


def referral_link(db: Session, user_id: int) -> str:
    from app.services.referral_service import ReferralService

    code = ReferralService(db).get_or_create_referral_code(user_id)
    return f"{SITE}/join/{code.custom_slug or code.code}"


# ── Niche copy ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class NicheCopy:
    key: str
    label: str  # plural business noun used in "How {label} get their first order"
    bullets: tuple[str, str, str]
    first_order_tips: tuple[str, str]


SHARE_BIO_TIP = "Add the link to your Instagram, TikTok and WhatsApp Business profile so new people can find you."

NICHE_COPY: dict[str, NicheCopy] = {
    c.key: c
    for c in (
        NicheCopy(
            "beauty",
            "salons and beauty businesses",
            (
                "Clients book from your link and pick a free time — no double booking.",
                "Take a deposit to hold the slot, and we remind them before the appointment.",
                "Invoices and receipts in seconds, so you always know who still owes you.",
            ),
            (
                "Post a photo of your best look on WhatsApp Status with your booking link.",
                'Message five regular clients: "You can now book me here" plus your link.',
            ),
        ),
        NicheCopy(
            "food",
            "food and cake businesses",
            (
                "Customers order from your link and choose size, flavour and the message on top.",
                "Track every order on your production board and plan deliveries.",
                "Collect a deposit first, then send the balance — we do the maths.",
            ),
            (
                "Post today's menu or a fresh cake photo on WhatsApp Status with your order link.",
                "Send the link to customers who usually order by chat — they pick everything themselves.",
            ),
        ),
        NicheCopy(
            "fashion",
            "fashion and tailoring businesses",
            (
                "Clients send their style photo and the date they need it.",
                "Measurements stay saved for next time.",
                "Take a deposit and collect the balance on pickup.",
            ),
            (
                "Post a finished outfit on WhatsApp Status with your order link.",
                "Send the link to clients planning an event — owambe season comes fast.",
            ),
        ),
        NicheCopy(
            "photo_events",
            "photographers and event businesses",
            (
                "Clients book a date and pay a deposit to secure it.",
                "Record part payments as they come in.",
                "See every balance at a glance before the big day.",
            ),
            (
                "Share a few recent shots on WhatsApp Status with your booking link.",
                "Send the link to past clients and ask them to pass it on.",
            ),
        ),
        NicheCopy(
            "stays",
            "shortlet hosts",
            (
                "Guests send stay requests with their dates and see the full price.",
                "Booked nights close on your calendar by themselves.",
                "Caution fees are kept separate from the rent.",
            ),
            (
                "Post photos of the apartment on WhatsApp Status with your booking link.",
                "Send the link to past guests and agents you work with.",
            ),
        ),
        NicheCopy(
            "hotel",
            "hotels and guest houses",
            (
                "Run your front desk from your phone: check guests in and out, walk-ins too.",
                "The room board shows which rooms are ready, dirty or being cleaned.",
                "Guests send stay requests from your link.",
            ),
            (
                "Post your best room on WhatsApp Status with your booking link.",
                "Share the link with corporate clients and travel agents you know.",
            ),
        ),
        NicheCopy(
            "events",
            "event organisers",
            (
                "Sell tickets from your link — every ticket gets its own code.",
                "Check guests in at the door so no ticket is used twice.",
                "See sales and who has paid in one place.",
            ),
            (
                "Post your event flyer on WhatsApp Status with your ticket link.",
                "Ask your performers and partners to share the link too.",
            ),
        ),
        NicheCopy(
            "home_services",
            "home service businesses",
            (
                "Customers book a visit within your opening hours.",
                "Take a deposit before you buy parts.",
                "Invoice the balance when the job is done.",
            ),
            (
                "Post a before-and-after photo on WhatsApp Status with your booking link.",
                "Send the link to estate WhatsApp groups and past customers.",
            ),
        ),
        NicheCopy(
            "laundry",
            "laundry businesses",
            (
                "Customers send their order and pickup date from your link.",
                "WhatsApp and call orders stay in one list.",
                'Customers follow their order on a tracking link, so fewer "is it ready?" calls.',
            ),
            (
                "Post your price list on WhatsApp Status with your order link.",
                "Share the link in your estate or office WhatsApp groups.",
            ),
        ),
        NicheCopy(
            "logistics",
            "delivery businesses",
            (
                "Log delivery jobs from WhatsApp and calls in one list.",
                "Your rider shares their location on a private link, so you stop calling.",
                "Track cash on delivery and invoice your merchants.",
            ),
            (
                "Post your routes and prices on WhatsApp Status with your booking link.",
                "Send the link to online sellers who need deliveries this week.",
            ),
        ),
        NicheCopy(
            "retail",
            "online sellers",
            (
                "Put your products in your online store and share one link.",
                "Customers order in a few taps — no more back-and-forth in chat.",
                "We alert you before stock runs out.",
            ),
            (
                "Post your best-selling product on WhatsApp Status with your store link.",
                "Send the link to customers who asked for prices this week.",
            ),
        ),
        NicheCopy(
            "auto_repair",
            "mechanics and auto repair shops",
            (
                "Open a job card for each car: plate number, mileage and the complaint.",
                "Send a quote for parts and labour — the owner approves it on their phone.",
                "Turn the approved quote into an invoice when the car is ready.",
            ),
            (
                "Send your link to car owners you served this month so they can book their next service.",
                "Post a finished job on WhatsApp Status with your link.",
            ),
        ),
        NicheCopy(
            "device_repair",
            "phone and electronics repairers",
            (
                "Tag every phone or laptop with its IMEI or serial — nothing gets mixed up.",
                "Send a quote and start once the customer approves it on their phone.",
                "Customers see the repair status without calling you.",
            ),
            (
                "Post a repaired screen on WhatsApp Status with your link.",
                "Send the link to customers who asked about a repair this week.",
            ),
        ),
        NicheCopy(
            "shoes_leather",
            "shoemakers and leather workers",
            (
                "Tag each pair you collect for repair and note its condition with a photo.",
                "Quote custom orders and take a deposit once the customer agrees.",
                "Invoice the balance on pickup.",
            ),
            (
                "Post a finished pair on WhatsApp Status with your order link.",
                "Send the link to customers who ordered before and ask for referrals.",
            ),
        ),
    )
}

GENERIC_COPY = NicheCopy(
    "other",
    "small businesses",
    (
        "One store link where customers can order or book from you.",
        "Send invoices with your bank details in seconds.",
        "Record payments, issue receipts and see who still owes you.",
    ),
    (
        "Post your store link on WhatsApp Status with a photo of what you sell.",
        "Send the link to five customers who usually buy from you by chat.",
    ),
)


def niche_copy(user: User) -> NicheCopy:
    return NICHE_COPY.get(user.business_niche or "", GENERIC_COPY)


def niche_known(user: User) -> bool:
    return bool(user.business_niche and user.business_niche in NICHE_COPY)


# ── Email content and rendering ──────────────────────────────────────────────


@dataclass
class LifecycleEmail:
    subject: str
    preheader: str
    headline: str
    intro: list[str]
    cta_label: str
    cta_url: str
    box_title: str | None = None
    box_link: str | None = None
    box_note: str | None = None
    bullets_title: str | None = None
    bullets: list[str] = field(default_factory=list)
    outro: list[str] = field(default_factory=list)
    eyebrow: str | None = None


def render(email: LifecycleEmail, name: str, unsubscribe_link: str | None) -> tuple[str, str]:
    """Return (html, plain text) for one lifecycle email."""
    html = _templates.get_template("lifecycle.html").render(
        e=email,
        name=name,
        unsubscribe_url=unsubscribe_link,
        manage_url=MANAGE_EMAILS_URL,
    )
    text = [f"Hi {name},", ""]
    text += [p for para in email.intro for p in (para, "")]
    if email.box_title:
        text += [email.box_title + (f" {email.box_link}" if email.box_link else ""), ""]
        if email.box_note:
            text += [email.box_note, ""]
    if email.bullets:
        if email.bullets_title:
            text.append(email.bullets_title)
        text += [f"- {b}" for b in email.bullets]
        text.append("")
    text += [f"{email.cta_label}: {email.cta_url}", ""]
    text += [p for para in email.outro for p in (para, "")]
    text += ["— The SuoOps team", "", f"Manage emails: {MANAGE_EMAILS_URL}"]
    if unsubscribe_link:
        text.append(f"Stop business emails: {unsubscribe_link}")
    return html, "\n".join(text)


# ── Eligibility ──────────────────────────────────────────────────────────────


def email_opted_out(db: Session, user_id: int) -> bool:
    profile = db.get(MerchantLifecycle, user_id)
    return bool(profile and profile.email_opted_out)


def is_team_member(db: Session, user_id: int) -> bool:
    """Staff logins belong to someone else's business; onboarding and nudges are for owners."""
    return db.query(TeamMember.id).filter(TeamMember.user_id == user_id).first() is not None


def can_email(db: Session, user: User) -> bool:
    """Lifecycle emails only go to reachable, active business owners that haven't opted out."""
    if not user.email or user.flagged_for_review or user.store_status == "suspended":
        return False
    return not email_opted_out(db, user.id) and not is_team_member(db, user.id)


def audience_filters(db: Session) -> tuple:
    """SQL twin of ``can_email`` so sweeps never select (and starve on) businesses they'd skip."""
    return (
        User.email.isnot(None),
        User.flagged_for_review.is_(False),
        or_(User.store_status.is_(None), User.store_status != "suspended"),
        User.id.notin_(db.query(TeamMember.user_id)),
        User.id.notin_(db.query(MerchantLifecycle.user_id).filter(MerchantLifecycle.email_opted_out.is_(True))),
        func.lower(User.email).notin_(db.query(EmailSuppression.email)),
    )


def whatsapp_allowed(db: Session, user: User) -> bool:
    """Only the owner's own verified number, and never after they switched WhatsApp nudges off."""
    if not (user.phone and user.phone_verified) or user.flagged_for_review:
        return False
    profile = db.get(MerchantLifecycle, user.id)
    return not (profile and profile.consent_at and not profile.whatsapp_opted_in)


def was_sent(db: Session, user_id: int, log_type: str) -> bool:
    return (
        db.query(UserEmailLog.id).filter(UserEmailLog.user_id == user_id, UserEmailLog.email_type == log_type).first()
        is not None
    )


def _reserve(db: Session, user_id: int, log_type: str) -> UserEmailLog | None:
    """Claim the (user, type) slot before sending, so no two workers send the same message."""
    if was_sent(db, user_id, log_type):
        return None
    row = UserEmailLog(user_id=user_id, email_type=log_type)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return row


def _release(db: Session, row: UserEmailLog) -> None:
    db.delete(row)
    db.commit()


def deliver_email(db: Session, user: User, log_type: str, email: LifecycleEmail, now: dt.datetime) -> bool:
    """Send one lifecycle email at most once. Returns True when it went out."""
    from app.services.announcements import unsubscribe_url
    from app.utils.smtp import EmailOutcomeUnknown, send_email_with_fallback

    if not can_email(db, user):
        return False
    to_email, user_id = user.email, user.id
    link = unsubscribe_url(user, now)
    html, text = render(email, first_name(user), link)
    row = _reserve(db, user_id, log_type)
    if row is None:
        return False
    try:
        accepted = send_email_with_fallback(
            to_email,
            email.subject,
            html,
            text,
            unsubscribe_url=link,
            from_name=SENDER_NAME,
            reply_to=REPLY_TO,
        )
    except EmailOutcomeUnknown:
        # The provider may have accepted it; keep the log row so a retry can't double-send.
        return True
    except Exception:  # noqa: BLE001 - one bad address must not stop a sweep
        logger.exception("Lifecycle email %s to user %s failed", log_type, user_id)
        accepted = False
    if not accepted:
        _release(db, row)
    return bool(accepted)


def deliver_whatsapp(
    db: Session,
    user: User,
    log_type: str,
    text: str,
    *,
    template: str | None = None,
    template_param: str | None = None,
) -> bool:
    """WhatsApp only where policy allows: free-form inside an open 24h chat window, or an
    approved template (default ``WHATSAPP_TEMPLATE_LIFECYCLE_NUDGE``) when one is configured.
    Otherwise skip quietly. Sent at most once per (user, type)."""
    from app.services.storefront_orders import whatsapp_if_open

    if not whatsapp_allowed(db, user) or was_sent(db, user.id, log_type):
        return False
    phone, user_id = user.phone, user.id
    row = _reserve(db, user_id, log_type)
    if row is None:
        return False
    sent = False
    try:
        sent = whatsapp_if_open(phone, text)
        template = template or settings.WHATSAPP_TEMPLATE_LIFECYCLE_NUDGE
        if not sent and template and template_param is not None:
            from app.utils.whatsapp_budget import can_send_whatsapp, record_whatsapp_send

            if can_send_whatsapp():
                from app.core.whatsapp import get_whatsapp_client

                components = [{"type": "body", "parameters": [{"type": "text", "text": template_param}]}]
                sent = bool(
                    get_whatsapp_client().send_template(
                        phone,
                        template,
                        settings.WHATSAPP_TEMPLATE_LANGUAGE or "en",
                        components,
                    )
                )
                if sent:
                    record_whatsapp_send()
    except Exception:  # noqa: BLE001 - WhatsApp is a bonus channel; never break the run
        logger.exception("Lifecycle WhatsApp %s to user %s failed", log_type, user_id)
        sent = False
    if not sent:
        _release(db, row)
    return sent


# ── Signup campaign tags ─────────────────────────────────────────────────────

UTM_FIELDS: dict[str, int] = {
    "utm_source": 50,
    "utm_medium": 50,
    "utm_campaign": 100,
    "utm_content": 100,
    "utm_term": 100,
}
_UTM_UNSAFE = re.compile(r"[^\w .:/+@\-]", re.UNICODE)


def clean_utm(value: object, max_len: int) -> str | None:
    """Keep campaign tags short and plain: no control characters or markup, lower-cased."""
    if not isinstance(value, str):
        return None
    cleaned = _UTM_UNSAFE.sub("", " ".join(value.split())).strip().lower()[:max_len].strip()
    return cleaned or None


def clean_utms(data: dict) -> dict[str, str | None]:
    return {name: clean_utm(data.get(name), size) for name, size in UTM_FIELDS.items()}
