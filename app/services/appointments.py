"""Appointment reminders, confirmations, self-service reschedule/cancel and rebooking nudges
for time-slot bookings (storefront requests with ``duration_minutes``; never Stays).

Timing is in Lagos time. Customers get:
- a day-before reminder in the evening (18:00–21:00) for bookings the next day, and
- a reminder about 2 hours before.
Both ask them to confirm, reschedule or cancel on their private tracking page (or reply
CONFIRM on WhatsApp). The seller gets one heads-up about 3 hours before for bookings with no
reply, so they can call. Nothing is sent to anyone during quiet hours (21:00–07:00).

Each message is claimed with an atomic ``UPDATE ... WHERE sent_at IS NULL`` before it is
sent, so overlapping runs never send twice.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import func, or_, update
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.models.inventory_models import Product
from app.models.models import Invoice, StorefrontRequest, User
from app.services import booking_slots
from app.services import storefront_orders as orders

logger = logging.getLogger(__name__)

LAGOS = ZoneInfo("Africa/Lagos")
QUIET_FROM, QUIET_UNTIL = 21, 7
DAY_BEFORE_FROM = 18
SOON_WINDOW = dt.timedelta(hours=2, minutes=15)
LAST_CALL = dt.timedelta(minutes=30)
SELLER_ALERT_WINDOW = dt.timedelta(hours=3)
REPLY_GRACE = dt.timedelta(minutes=30)
FRESH_BOOKING = dt.timedelta(hours=2)
REBOOK_LOOKBACK = dt.timedelta(days=30)
CONFIRM_WORDS = {"confirm", "confirmed", "yes confirm", "i confirm", "ok confirm"}
# Short replies also confirm, except from business accounts whose bot flows use them.
SOFT_CONFIRM_WORDS = {"yes", "ok", "okay"}
BATCH = 300

ACTIVE_STATUSES = ("pending", "invoiced")


class AppointmentError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def quiet(now: dt.datetime) -> bool:
    hour = now.astimezone(LAGOS).hour
    return hour >= QUIET_FROM or hour < QUIET_UNTIL


def when_text(start: dt.datetime) -> str:
    local = _aware(start).astimezone(LAGOS)
    return f"{local.strftime('%a %d %b')} at {local.strftime('%I:%M %p').lstrip('0')}"


def store_name(owner: User | None) -> str:
    return (owner.business_name or owner.name or "the business") if owner else "the business"


def is_booking(row: StorefrontRequest) -> bool:
    return bool(row.duration_minutes and row.needed_by)


def is_cancelled(row: StorefrontRequest, invoice: Invoice | None) -> bool:
    return orders.stage(row, invoice) in ("cancelled", "declined", "no_show")


def is_open(row: StorefrontRequest, invoice: Invoice | None) -> bool:
    """A booking that still holds its time and hasn't happened or been finished."""
    return (
        is_booking(row)
        and row.status in ACTIVE_STATUSES
        and not is_cancelled(row, invoice)
        and row.fulfilment_status != "completed"
    )


def confirmation(row: StorefrontRequest, invoice: Invoice | None) -> str | None:
    """``confirmed`` / ``no_reply`` (reminded, no answer yet) / ``cancelled`` / ``no_show`` / ``not_sent``.

    None if not a booking.
    """
    if not is_booking(row):
        return None
    if row.appt_no_show_at is not None:
        return "no_show"
    if row.appt_cancelled_at is not None or is_cancelled(row, invoice):
        return "cancelled"
    if row.appt_confirmed_at is not None:
        return "confirmed"
    if row.appt_day_before_sent_at is not None or row.appt_soon_sent_at is not None:
        return "no_reply"
    return "not_sent"


def policy(owner: User) -> dict:
    """The seller's booking terms, shown to customers before they book and on their booking page."""
    cutoff = max(0, owner.reschedule_cutoff_hours or 0)
    limit = max(0, owner.max_reschedules or 0)
    return {
        "reminders": bool(owner.appt_reminders_enabled),
        "reschedule_cutoff_hours": cutoff,
        "max_reschedules": limit,
        "cancellation_policy": (owner.cancellation_policy or "").strip() or None,
        "deposit_kept_on_cancel": bool(owner.cancel_keeps_deposit),
        "summary": policy_summary(owner),
    }


def _hours(value: int) -> str:
    return f"{value} hour{'s' if value != 1 else ''}"


def policy_summary(owner: User) -> str:
    cutoff = max(0, owner.reschedule_cutoff_hours or 0)
    limit = max(0, owner.max_reschedules or 0)
    if limit:
        times = "once" if limit == 1 else f"up to {limit} times"
        notice = f"up to {_hours(cutoff)} before" if cutoff else "any time before"
        reschedule = f"You can change your time yourself {times}, {notice} your booking."
    else:
        reschedule = "To change your time, contact the business."
    deposit = (
        "If you cancel, any deposit you paid is kept by the business."
        if owner.cancel_keeps_deposit
        else "If you cancel, any deposit you paid is refunded."
    )
    return f"{reschedule} {deposit}"


def customer_view(row: StorefrontRequest, invoice: Invoice | None, owner: User, now: dt.datetime) -> dict | None:
    """What the customer's booking page shows and allows. None for orders that aren't slot bookings."""
    if not is_booking(row):
        return None
    start = _aware(row.needed_by)
    status = confirmation(row, invoice)
    upcoming = is_open(row, invoice) and start > now
    terms = policy(owner)
    limit, cutoff = terms["max_reschedules"], terms["reschedule_cutoff_hours"]
    deadline = start - dt.timedelta(hours=cutoff)
    left = max(0, limit - (row.appt_reschedule_count or 0))
    reason = None
    if not upcoming:
        reason = "This booking can no longer be changed."
    elif not limit:
        reason = "This business doesn't allow online changes. Contact them to change your time."
    elif not left:
        reason = "You've already changed this booking. Contact the business to change it again."
    elif now > deadline:
        reason = f"Changes close {_hours(cutoff)} before your booking. Contact the business."
    return {
        "status": status,
        "starts_at": start.isoformat(),
        "duration_minutes": row.duration_minutes,
        "confirmed_at": row.appt_confirmed_at.isoformat() if row.appt_confirmed_at else None,
        "can_confirm": upcoming and row.appt_confirmed_at is None,
        "can_reschedule": reason is None,
        "reschedule_blocked_reason": reason,
        "reschedule_deadline": deadline.isoformat() if limit else None,
        "reschedules_left": left if upcoming else 0,
        "can_cancel": upcoming,
        "policy": terms,
    }


def seller_view(row: StorefrontRequest, invoice: Invoice | None) -> dict | None:
    status = confirmation(row, invoice)
    if status is None:
        return None
    reminded = [t for t in (row.appt_day_before_sent_at, row.appt_soon_sent_at) if t is not None]
    return {
        "confirmation": status,
        "reminded_at": _aware(max(reminded)).isoformat() if reminded else None,
        "confirmed_at": _aware(row.appt_confirmed_at).isoformat() if row.appt_confirmed_at else None,
        "cancelled_by_customer": row.appt_cancelled_at is not None,
        "no_show": row.appt_no_show_at is not None,
        "reschedule_count": row.appt_reschedule_count or 0,
    }


# ── Messaging ──────────────────────────────────────────────────────────────


def _template(phone: str | None, store: str, summary: str, url: str | None) -> bool:
    """Optional approved template for customers outside the free 24-hour WhatsApp window."""
    name = settings.WHATSAPP_TEMPLATE_APPOINTMENT_REMINDER
    if not (name and phone and url and settings.WHATSAPP_API_KEY):
        return False
    try:
        from app.core.whatsapp import get_whatsapp_client
        from app.utils.whatsapp_budget import can_send_whatsapp, record_whatsapp_send

        if not can_send_whatsapp(priority=True):
            return False
        params = [store[:60], summary[:300], url]
        components = [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}]
        ok = bool(
            get_whatsapp_client().send_template(
                phone,
                name,
                settings.WHATSAPP_TEMPLATE_LANGUAGE or "en",
                components,
            )
        )
        if ok:
            record_whatsapp_send(priority=True)
        return ok
    except Exception:  # noqa: BLE001 - fall back to email
        logger.exception("Appointment template send failed")
        return False


def notify_customer(
    row: StorefrontRequest,
    owner: User | None,
    message: str,
    summary: str,
    url: str | None = None,
) -> bool:
    """WhatsApp in the free window → approved template (``summary`` only) → email."""
    store = store_name(owner)
    url = url or orders.tracking_url(row.tracking_token)
    chat = f"{message}\n\n{url}" if url and url not in message else message
    phones = [p for p in dict.fromkeys(orders.buyer_phones(row)) if p]
    if any(orders.whatsapp_if_open(phone, chat) for phone in phones):
        return True
    if any(_template(phone, store, summary, url) for phone in phones[:1]):
        return True
    if not row.customer_email:
        return False
    from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

    try:
        return bool(send_smtp_email(row.customer_email, f"Your booking with {store}", None, chat))
    except EmailOutcomeUnknown:
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Appointment email failed")
        return False


def snapshot(row: StorefrontRequest, owner: User) -> tuple[SimpleNamespace, SimpleNamespace]:
    """Plain copies of what a background notification needs, safe after the session closes."""
    contact = SimpleNamespace(
        tracking_token=row.tracking_token,
        whatsapp_updates_to=row.whatsapp_updates_to,
        customer_phone=row.customer_phone,
        customer_email=row.customer_email,
    )
    business = SimpleNamespace(
        business_name=owner.business_name,
        name=owner.name,
        email=owner.email,
        phone=owner.phone,
        phone_verified=owner.phone_verified,
    )
    return contact, business


def notify_owner(owner: User | None, subject: str, message: str) -> bool:
    if owner is None:
        return False
    return orders.notify_seller(owner.email, owner.phone if owner.phone_verified else None, subject, message)


def _services(row: StorefrontRequest) -> str:
    names = [line.get("description") for line in row.lines or [] if line.get("description")]
    return ", ".join(names[:3]) or "your booking"


def _payment_line(row: StorefrontRequest) -> str:
    """Payment only ever happens on the booking's invoice (online pay link or bank transfer + "I've paid")."""
    due = orders.payable(row, row.invoice)
    if due is None:
        return ""
    return (
        f"\nStill to pay: ₦{due.amount:,.2f} on invoice {due.invoice_id}, including at the appointment. "
        f"Pay or view it here: {settings.FRONTEND_URL.rstrip('/')}/pay/{due.invoice_id}"
    )


def _reminder_text(row: StorefrontRequest, owner: User | None, lead: str) -> str:
    when = when_text(row.needed_by)
    store = store_name(owner)
    if row.appt_confirmed_at is not None:
        text = f"Reminder: {_services(row)} with {store} is {lead}, {when} (Lagos time). See you then!"
        return text + _payment_line(row)
    return (
        f"Reminder: {_services(row)} with {store} is {lead}, {when} (Lagos time).\n"
        "Please tap the link to Confirm, Reschedule or Cancel. You can also reply CONFIRM here."
    ) + _payment_line(row)


# ── Customer and seller actions ────────────────────────────────────────────


def lock_owner(db: Session, owner_id: int) -> User:
    """Serialises booking changes for one business (the same lock new bookings take)."""
    owner = db.query(User).filter(User.id == owner_id).with_for_update().one_or_none()
    if owner is None:
        raise AppointmentError(404, "Booking not found.")
    return owner


def confirm(row: StorefrontRequest, invoice: Invoice | None, now: dt.datetime) -> None:
    if not is_open(row, invoice) or _aware(row.needed_by) <= now:
        raise AppointmentError(409, "This booking can no longer be confirmed.")
    if row.appt_confirmed_at is None:
        row.appt_confirmed_at = now


def _clash(db: Session, owner: User, row: StorefrontRequest, start: dt.datetime) -> bool:
    end = start + dt.timedelta(minutes=row.duration_minutes)
    held = booking_slots._held(db, owner.id, start, end, exclude_id=row.id)
    return sum(1 for begins, ends in held if begins < end and ends > start) >= max(1, owner.booking_capacity or 1)


def reschedule(
    db: Session,
    row: StorefrontRequest,
    invoice: Invoice | None,
    owner: User,
    start: dt.datetime,
    now: dt.datetime,
    *,
    by_seller: bool,
) -> dt.datetime:
    """Move a booking to ``start``. Call with the owner row locked (``lock_owner``). Returns the old time.

    Customers must pick one of the free slots and stay inside the seller's policy; the seller can
    move a booking to any future time that doesn't exceed their capacity. Payments stay on the same
    booking, so a paid deposit carries over.
    """
    if start.tzinfo is None:
        raise AppointmentError(422, "Send the new time with its timezone.")
    if not is_open(row, invoice):
        raise AppointmentError(409, "This booking can no longer be changed.")
    current = _aware(row.needed_by)
    if current <= now and not by_seller:
        raise AppointmentError(409, "This booking can no longer be changed.")
    if start.astimezone(dt.UTC) == current:
        raise AppointmentError(422, "Choose a different time.")
    if by_seller:
        if start <= now:
            raise AppointmentError(422, "Choose a time in the future.")
        if _clash(db, owner, row, start):
            raise AppointmentError(409, "You're fully booked at that time. Choose another time.")
    else:
        view = customer_view(row, invoice, owner, now)
        if not view["can_reschedule"]:
            raise AppointmentError(409, view["reschedule_blocked_reason"])
        if not booking_slots.is_free(db, owner, start, row.duration_minutes, now, exclude_id=row.id):
            raise AppointmentError(409, "That time is no longer available. Choose another time.")
        row.appt_reschedule_count = (row.appt_reschedule_count or 0) + 1
    row.needed_by = start.astimezone(dt.UTC)
    # The new time gets fresh reminders; choosing it yourself counts as confirming it.
    row.appt_day_before_sent_at = row.appt_soon_sent_at = row.appt_seller_alerted_at = None
    row.reminder_sent_at = None
    row.appt_confirmed_at = None if by_seller else now
    return current


def cancel(row: StorefrontRequest, invoice: Invoice | None, now: dt.datetime) -> None:
    """Customer cancels. Unpaid invoices stop being payable; the seller settles any refund."""
    if not is_open(row, invoice) or _aware(row.needed_by) <= now:
        raise AppointmentError(409, "This booking can no longer be cancelled.")
    row.appt_cancelled_at = now
    if row.status == "pending":
        row.status = "cancelled"
    else:
        row.fulfilment_status = "cancelled"
        row.fulfilment_updated_at = now


def mark_no_show(row: StorefrontRequest, invoice: Invoice | None, now: dt.datetime) -> None:
    """Seller marks an invoiced booking whose time has come as missed.

    The invoice is kept (that's the sale record): a paid deposit stays with the seller when their
    policy keeps deposits; anything still unpaid stops being payable, like a cancellation.
    """
    if row.status != "invoiced" or not is_open(row, invoice):
        raise AppointmentError(409, "Only an active, invoiced booking can be marked as a no-show.")
    if _aware(row.needed_by) > now:
        raise AppointmentError(409, "You can mark a no-show once the booking time has started.")
    row.appt_no_show_at = now
    row.fulfilment_status = "cancelled"
    row.fulfilment_updated_at = now


def no_show_messages(row: StorefrontRequest, invoice: Invoice | None, owner: User) -> tuple[str, str]:
    """(seller message, customer message) after a no-show."""
    deposit = row.deposit_amount is not None and bool(invoice and invoice.status == "paid")
    when = when_text(row.needed_by)
    seller = f"Marked {row.customer_name} as a no-show for {when}."
    customer = f"You missed your booking with {store_name(owner)} for {when}."
    if deposit and owner.cancel_keeps_deposit:
        seller += f" Your policy keeps the deposit (₦{row.deposit_amount:,.2f}); its invoice stays paid."
        customer += " As stated in their policy, the deposit is not refunded."
    elif deposit:
        seller += f" Your policy says the deposit (₦{row.deposit_amount:,.2f}) is refunded. Please send it back."
        customer += " As stated in their policy, your deposit will be refunded by the business."
    elif invoice is not None and invoice.status in ("pending", "awaiting_confirmation"):
        seller += (
            f" Their unpaid invoice {invoice.invoice_id} can no longer be paid online;"
            " cancel it in Invoices if you won't collect (the invoice fee isn't refunded)."
        )
    customer += " Contact them to book another time."
    return seller, customer


def cancel_messages(row: StorefrontRequest, invoice: Invoice | None, owner: User) -> tuple[str, str]:
    """(seller message, customer message) after a customer cancels."""
    paid = bool(invoice and invoice.status == "paid")
    deposit = row.deposit_amount is not None and paid
    when = when_text(row.needed_by)
    seller = f"{row.customer_name} cancelled their booking for {when} ({_services(row)}). The time is free again."
    if deposit:
        seller += (
            " Your policy keeps the deposit."
            if owner.cancel_keeps_deposit
            else f" Your policy says the deposit (₦{row.deposit_amount:,.2f}) is refunded. Please send it back."
        )
    elif invoice is not None and invoice.status in ("pending", "awaiting_confirmation"):
        seller += (
            f" You can cancel their unpaid invoice {invoice.invoice_id} in Invoices"
            " (the invoice fee isn't refunded)."
        )
    customer = f"Your booking with {store_name(owner)} for {when} is cancelled."
    if deposit:
        customer += (
            " As stated in their policy, the deposit is not refunded."
            if owner.cancel_keeps_deposit
            else " As stated in their policy, your deposit will be refunded by the business."
        )
    return seller, customer


def reschedule_messages(row: StorefrontRequest, owner: User, old: dt.datetime, *, by_seller: bool) -> tuple[str, str]:
    """(seller message, customer message) after a booking moves."""
    new, before = when_text(row.needed_by), when_text(old)
    carried = " Any deposit already paid still counts." if row.deposit_amount is not None else ""
    seller = f"{row.customer_name} moved their booking from {before} to {new} ({_services(row)}).{carried}"
    if by_seller:
        customer = f"{store_name(owner)} moved your booking from {before} to {new} (Lagos time).{carried}"
        customer += " Please confirm the new time, or reschedule or cancel if it doesn't work for you."
    else:
        customer = f"Your booking with {store_name(owner)} is now {new} (Lagos time).{carried}"
    return seller, customer


def handle_confirm_reply(db: Session, digits: str, text: str, now: dt.datetime | None = None) -> str | None:
    """A WhatsApp CONFIRM/OK reply confirms the customer's reminded, unanswered booking."""
    word = " ".join(text.lower().strip(" .!").split())
    if word not in CONFIRM_WORDS and word not in SOFT_CONFIRM_WORDS:
        return None
    if word in SOFT_CONFIRM_WORDS and db.query(User.id).filter(User.phone.in_((f"+{digits}", digits))).first():
        return None
    now = now or dt.datetime.now(dt.UTC)
    req = StorefrontRequest
    row = (
        db.query(req)
        .filter(
            or_(req.whatsapp_updates_to == digits, req.customer_phone == f"+{digits}"),
            req.duration_minutes.isnot(None),
            req.status.in_(ACTIVE_STATUSES),
            req.needed_by > now,
            req.needed_by <= now + dt.timedelta(hours=30),
            req.appt_confirmed_at.is_(None),
            req.appt_cancelled_at.is_(None),
            or_(req.appt_day_before_sent_at.isnot(None), req.appt_soon_sent_at.isnot(None)),
        )
        .order_by(req.needed_by)
        .with_for_update()
        .first()
    )
    if row is None or not is_open(row, row.invoice):
        return None
    row.appt_confirmed_at = now
    db.commit()
    owner = db.get(User, row.user_id)
    return (
        f"Thanks, you're confirmed for {when_text(row.needed_by)} with {store_name(owner)}.\n"
        f"Need to change it? {orders.tracking_url(row.tracking_token)}"
    )


# ── Scheduled reminders ────────────────────────────────────────────────────


def _claim(db: Session, row_id: int, column: str, now: dt.datetime) -> bool:
    result = db.execute(
        update(StorefrontRequest)
        .where(StorefrontRequest.id == row_id, getattr(StorefrontRequest, column).is_(None))
        .values({column: now})
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return result.rowcount == 1


def _upcoming(db: Session, now: dt.datetime, until: dt.datetime):
    req = StorefrontRequest
    return (
        db.query(req)
        .join(User, User.id == req.user_id)
        .filter(
            User.appt_reminders_enabled.is_(True),
            req.duration_minutes.isnot(None),
            req.needed_by.isnot(None),
            req.status == "invoiced",
            req.appt_cancelled_at.is_(None),
            func.coalesce(req.fulfilment_status, "").notin_(("completed", "cancelled")),
            req.needed_by > now,
            req.needed_by <= until,
        )
        .order_by(req.needed_by)
    )


def send_reminders(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """Day-before and 2-hours-before customer reminders plus the seller's no-reply heads-up."""
    now = now or dt.datetime.now(dt.UTC)
    stats = {"day_before": 0, "soon": 0, "seller_alerts": 0}
    db.expire_all()  # always read the latest confirm/cancel/reschedule state
    if quiet(now):
        return stats
    owners: dict[int, User | None] = {}

    def owner_of(row: StorefrontRequest) -> User | None:
        if row.user_id not in owners:
            owners[row.user_id] = db.get(User, row.user_id)
        return owners[row.user_id]

    local = now.astimezone(LAGOS)
    if local.hour >= DAY_BEFORE_FROM:
        tomorrow = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(), LAGOS)
        rows = (
            _upcoming(db, now, tomorrow + dt.timedelta(days=1))
            .filter(
                StorefrontRequest.needed_by >= tomorrow,
                StorefrontRequest.appt_day_before_sent_at.is_(None),
                StorefrontRequest.created_at <= now - FRESH_BOOKING,
            )
            .limit(BATCH)
            .all()
        )
        for row in rows:
            if not is_open(row, row.invoice) or not _claim(db, row.id, "appt_day_before_sent_at", now):
                continue
            owner = owner_of(row)
            summary = f"Your booking is tomorrow, {when_text(row.needed_by)}. Confirm, reschedule or cancel here."
            notify_customer(row, owner, _reminder_text(row, owner, "tomorrow"), summary)
            stats["day_before"] += 1

    rows = (
        _upcoming(db, now + LAST_CALL, now + SOON_WINDOW)
        .filter(
            StorefrontRequest.appt_soon_sent_at.is_(None),
        )
        .limit(BATCH)
        .all()
    )
    for row in rows:
        if not is_open(row, row.invoice) or not _claim(db, row.id, "appt_soon_sent_at", now):
            continue
        owner = owner_of(row)
        summary = f"Your booking is today at {when_text(row.needed_by)}. Confirm, reschedule or cancel here."
        notify_customer(row, owner, _reminder_text(row, owner, "soon"), summary)
        stats["soon"] += 1

    req = StorefrontRequest
    waiting: dict[int, list[StorefrontRequest]] = defaultdict(list)
    for row in (
        _upcoming(db, now + LAST_CALL, now + SELLER_ALERT_WINDOW)
        .filter(
            req.appt_confirmed_at.is_(None),
            req.appt_seller_alerted_at.is_(None),
            or_(req.appt_day_before_sent_at <= now - REPLY_GRACE, req.appt_soon_sent_at <= now - REPLY_GRACE),
        )
        .limit(BATCH)
        .all()
    ):
        if is_open(row, row.invoice) and _claim(db, row.id, "appt_seller_alerted_at", now):
            waiting[row.user_id].append(row)
    for owner_id, rows in waiting.items():
        lines = [
            f"• {when_text(row.needed_by)}: {row.customer_name}"
            + (f", {row.customer_phone}" if row.customer_phone else "")
            for row in rows
        ]
        message = (
            f"{len(rows)} upcoming booking{'s' if len(rows) != 1 else ''} not confirmed yet. "
            "You may want to call:\n"
            + "\n".join(lines)
            + f"\n\n{settings.FRONTEND_URL.rstrip('/')}/dashboard/storefront/orders"
        )
        if notify_owner(owners.get(owner_id) or db.get(User, owner_id), "Bookings not confirmed yet", message):
            stats["seller_alerts"] += 1
    return stats


def _rebook_weeks(row: StorefrontRequest, weeks_by_product: dict[int, int]) -> int | None:
    weeks = [
        weeks_by_product[line["product_id"]] for line in row.lines or [] if line.get("product_id") in weeks_by_product
    ]
    return min(weeks) if weeks else None


def send_rebook_nudges(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """A friendly "time to rebook?" once per finished booking whose service has a rebook interval.

    Skipped when the customer opted out with this business or already booked again since.
    """
    now = now or dt.datetime.now(dt.UTC)
    stats = {"nudges": 0}
    db.expire_all()
    if quiet(now):
        return stats
    req = StorefrontRequest
    intervals: dict[int, dict[int, int]] = defaultdict(dict)
    for product_id, owner_id, weeks in db.query(Product.id, Product.user_id, Product.rebook_after_weeks).filter(
        Product.rebook_after_weeks.isnot(None),
        Product.fulfilment_type == "service",
    ):
        intervals[owner_id][product_id] = weeks
    for owner_id, weeks_by_product in intervals.items():
        owner = db.get(User, owner_id)
        if owner is None or not owner.storefront_enabled or not owner.storefront_slug:
            continue
        shortest, longest = min(weeks_by_product.values()), max(weeks_by_product.values())
        rows = (
            db.query(req)
            .filter(
                req.user_id == owner_id,
                req.duration_minutes.isnot(None),
                req.status == "invoiced",
                req.rebook_nudge_sent_at.is_(None),
                req.rebook_opt_out.is_(False),
                req.appt_cancelled_at.is_(None),
                req.appt_no_show_at.is_(None),
                req.needed_by <= now - dt.timedelta(weeks=shortest),
                req.needed_by >= now - dt.timedelta(weeks=longest) - REBOOK_LOOKBACK,
            )
            .order_by(req.needed_by)
            .limit(BATCH)
            .all()
        )
        for row in rows:
            weeks = _rebook_weeks(row, weeks_by_product)
            due = _aware(row.needed_by) + dt.timedelta(weeks=weeks or 0)
            if weeks and due > now:
                continue  # Not yet due; checked again on a later run.
            served = row.invoice is not None and (
                row.invoice.status == "paid" or orders.stage(row, row.invoice) == "completed"
            )
            if not weeks or now > due + REBOOK_LOOKBACK or not served or _already_rebooked(db, row):
                _claim(db, row.id, "rebook_nudge_sent_at", now)
                continue
            if not _claim(db, row.id, "rebook_nudge_sent_at", now):
                continue
            store = store_name(owner)
            book = f"{settings.FRONTEND_URL.rstrip('/')}/store/{owner.storefront_slug}?reorder={row.tracking_token}"
            stop = f"{orders.tracking_url(row.tracking_token)}?stop=rebook"
            first = (row.customer_name or "").split(" ")[0] or "there"
            message = (
                f"Hi {first}, it's been a while since your {_services(row)} with {store}. "
                f"Time to book your next visit? Pick a time here: {book}\n\n"
                f"Don't want these reminders? {stop}"
            )
            if notify_customer(row, owner, message, f"Time to book your next visit with {store}?", url=book):
                stats["nudges"] += 1
    return stats


def _already_rebooked(db: Session, row: StorefrontRequest) -> bool:
    """The customer opted out with this business, or has booked/ordered again since."""
    req = StorefrontRequest
    same = [req.customer_phone == row.customer_phone] if row.customer_phone else []
    same += [req.customer_email == row.customer_email] if row.customer_email else []
    if not same:
        return True
    others = db.query(req.id).filter(req.user_id == row.user_id, req.id != row.id, or_(*same))
    return bool(
        others.filter(req.rebook_opt_out.is_(True)).first()
        or others.filter(req.created_at > row.needed_by, req.status.in_(ACTIVE_STATUSES)).first()
    )


def opt_out_of_rebooking(db: Session, row: StorefrontRequest) -> None:
    row.rebook_opt_out = True
