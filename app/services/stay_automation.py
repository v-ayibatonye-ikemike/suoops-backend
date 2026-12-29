"""Automated stay messages. Each message is claimed with a sent-at timestamp before it is
sent (an atomic ``UPDATE ... WHERE sent_at IS NULL``), so overlapping runs never send twice.

Guests get WhatsApp inside their free 24-hour window, else the optional
``WHATSAPP_TEMPLATE_STAY_UPDATE`` template (no address in it), else email. The address and
directions only ever go out after the booking is secured (paid / deposit paid).
"""

from __future__ import annotations

import datetime as dt
import logging
from decimal import Decimal

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.inventory_models import Product
from app.models.models import Invoice, StorefrontRequest, User
from app.models.stay_models import StayBooking
from app.services import stays
from app.services import storefront_orders as orders

logger = logging.getLogger(__name__)

PRE_ARRIVAL_HOUR = 10
CHECKOUT_REMINDER_HOUR = 8
CAUTION_REMINDER_DAYS = 3
BATCH = 300


def _claim(db: Session, booking_id: int, column: str, now: dt.datetime) -> bool:
    result = db.execute(
        update(StayBooking)
        .where(StayBooking.id == booking_id, getattr(StayBooking, column).is_(None))
        .values({column: now})
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return result.rowcount == 1


def _store_name(owner: User | None) -> str:
    return (owner.business_name or owner.name or "your host") if owner else "your host"


def _pay_url(invoice: Invoice) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/pay/{invoice.invoice_id}"


def _template(phone: str | None, store: str, summary: str, url: str | None) -> bool:
    name = settings.WHATSAPP_TEMPLATE_STAY_UPDATE
    if not (name and phone and url and settings.WHATSAPP_API_KEY):
        return False
    try:
        from app.core.whatsapp import get_whatsapp_client
        from app.utils.whatsapp_budget import can_send_whatsapp, record_whatsapp_send

        if not can_send_whatsapp(priority=True):
            return False
        params = [store[:60], summary[:300], url]
        components = [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}]
        ok = bool(get_whatsapp_client().send_template(
            phone, name, settings.WHATSAPP_TEMPLATE_LANGUAGE or "en", components,
        ))
        if ok:
            record_whatsapp_send(priority=True)
        return ok
    except Exception:  # noqa: BLE001 - fall back to email
        logger.exception("Stay template send failed")
        return False


def notify_guest(request: StorefrontRequest | None, owner: User | None, message: str, summary: str) -> bool:
    """Window WhatsApp → template (``summary`` only, never private details) → email."""
    if request is None:
        return False
    store = _store_name(owner)
    url = orders.tracking_url(request.tracking_token)
    chat = f"{message}\n\nYour booking: {url}" if url else message
    phones = [p for p in dict.fromkeys(orders.buyer_phones(request)) if p]
    if any(orders.whatsapp_if_open(phone, chat) for phone in phones):
        return True
    if any(_template(phone, store, summary, url) for phone in phones[:1]):
        return True
    if not request.customer_email:
        return False
    from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

    try:
        return bool(send_smtp_email(request.customer_email, f"Your booking with {store}", None, chat))
    except EmailOutcomeUnknown:
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Stay guest email failed")
        return False


def send_invoice(db: Session, invoice: Invoice) -> dict[str, bool]:
    """Send a stay invoice to the guest through the normal invoice flow. Commits.

    Every stay sale is billed on an invoice the guest actually receives: the WhatsApp
    invoice (durable outbox: PDF, the lines, bank details or the pay link) and the invoice
    email. Never raises: a delivery problem must not undo the sale.
    """
    from app.services.invoice_whatsapp import queue_invoice_delivery
    from app.services.notification.service import NotificationService
    from app.utils.async_utils import run_async

    sent = {"whatsapp": False, "email": False}
    customer = invoice.customer
    phone = getattr(customer, "phone", None)
    email = getattr(customer, "email", None)
    if phone:
        try:
            queue_invoice_delivery(db, invoice, phone)
            db.commit()
            sent["whatsapp"] = True
        except Exception:  # noqa: BLE001 - a bad number must not undo the sale
            db.rollback()
            logger.warning("Could not queue WhatsApp invoice %s", invoice.invoice_id, exc_info=True)
        if sent["whatsapp"]:
            try:
                from app.bot.message_delivery import flush_replies

                flush_replies(invoice_id=invoice.id)
            except Exception:  # noqa: BLE001 - the outbox recovery task retries it
                logger.warning("WhatsApp invoice %s left queued", invoice.invoice_id, exc_info=True)
    if email:
        try:
            sent["email"] = bool(run_async(NotificationService().send_invoice_email(invoice, email, invoice.pdf_url)))
        except Exception:  # noqa: BLE001
            logger.warning("Could not email invoice %s", invoice.invoice_id, exc_info=True)
    return sent


def notify_host(owner: User | None, subject: str, message: str) -> bool:
    if owner is None:
        return False
    return orders.notify_seller(owner.email, owner.phone if owner.phone_verified else None, subject, message)


def _host_contact(owner: User | None) -> str | None:
    if owner is None:
        return None
    phone = owner.phone if owner.phone_verified else None
    return phone or owner.email


def _stay_line(booking: StayBooking, product: Product) -> str:
    nights = (booking.check_out - booking.check_in).days
    return (
        f"{product.name}: check in {stays.long_date(booking.check_in)} from {product.check_in_time or '14:00'}, "
        f"check out {stays.long_date(booking.check_out)} by {product.check_out_time or '12:00'} "
        f"({nights} night{'s' if nights != 1 else ''}, {booking.guests} guest{'s' if booking.guests != 1 else ''})"
    )


def _balance_line(request: StorefrontRequest | None, booking: StayBooking | None = None) -> str:
    if request is None:
        return ""
    due = orders.payable(request, request.invoice)
    if due is None:
        return ""
    when = f" by {_balance_due_text(booking)}" if booking is not None and request.deposit_amount is not None else ""
    return f"\n\nBalance due{when}: ₦{Decimal(due.amount):,.2f}. Pay before arrival: {_pay_url(due)}"


def checkin_pack(booking: StayBooking, request: StorefrontRequest | None, owner: User | None) -> str:
    product = booking.product
    parts = [f"Your booking with {_store_name(owner)} is confirmed 🎉", _stay_line(booking, product)]
    if product.stay_address:
        parts.append(f"Address: {product.stay_address}")
    if product.stay_directions:
        parts.append(f"Directions: {product.stay_directions}")
    if product.house_rules:
        parts.append(f"House rules: {product.house_rules}")
    if booking.caution_fee:
        parts.append(f"Refundable caution fee: ₦{Decimal(booking.caution_fee):,.2f}, returned after check-out.")
    if contact := _host_contact(owner):
        parts.append(f"Host contact: {contact}")
    return "\n\n".join(parts) + _balance_line(request, booking)


def send_checkin_pack(db: Session, booking_id: int, now: dt.datetime | None = None) -> bool:
    """Send the check-in pack once, only for a secured booking."""
    now = now or stays.utcnow()
    booking = db.get(StayBooking, booking_id)
    if booking is None or booking.status != "active" or booking.secured_at is None or booking.overbooked_at:
        return False
    if booking.check_out < stays.lagos_today(now):
        return False
    # The check-in pack carries the balance pay link; only message separately if the pack waits.
    pack_now = stays.id_cleared(booking) and booking.checkin_pack_sent_at is None
    if create_balance_invoice(db, booking.id, now, notify=not pack_now) is not None:
        db.refresh(booking)
    if not stays.id_cleared(booking):
        # The host wants to see the guest's ID before the address goes out: ask for it once.
        if booking.id_status == "required" and _claim(db, booking.id, "id_request_sent_at", now):
            db.refresh(booking)
            owner = db.get(User, booking.user_id)
            notify_guest(
                booking.request, owner,
                f"Your booking with {_store_name(owner)} is confirmed 🎉 {_stay_line(booking, booking.product)}.\n\n"
                "Before we share the address and check-in details, please upload a photo of your ID "
                "(NIN, passport, driver's licence or voter's card) on your booking page.",
                "Your booking is confirmed. Upload your ID on your booking page to get the check-in details.",
            )
        return False
    if not _claim(db, booking.id, "checkin_pack_sent_at", now):
        return False
    db.refresh(booking)
    owner = db.get(User, booking.user_id)
    request = booking.request
    # Booked the day before arrival or later: the pack already covers the pre-arrival reminder.
    if booking.check_in <= stays.lagos_today(now) + dt.timedelta(days=1):
        _claim(db, booking.id, "pre_arrival_sent_at", now)
    notify_guest(request, owner, checkin_pack(booking, request, owner),
                 "Your booking is confirmed. Open your booking link for check-in details.")
    return True


def _candidates(db: Session, *conditions):
    return (
        db.query(StayBooking, StorefrontRequest, Invoice)
        .outerjoin(StorefrontRequest, StorefrontRequest.id == StayBooking.request_id)
        .outerjoin(Invoice, Invoice.id == StorefrontRequest.invoice_id)
        .filter(StayBooking.status == "active", *conditions)
        .order_by(StayBooking.id)
        .limit(BATCH)
        .all()
    )


def run(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """One automation sweep (every 15 minutes)."""
    now = now or stays.utcnow()
    local = stays.lagos_now(now)
    today = local.date()
    stats = dict.fromkeys(
        ("hold_reminders", "checkin_packs", "pre_arrival", "checkout", "thanks", "caution_reminders",
         "balance_invoices", "balance_nudges", "balance_reminders", "balance_overdue", "cleaning_tasks"), 0,
    )
    owners: dict[int, User | None] = {}

    def owner_of(booking: StayBooking) -> User | None:
        if booking.user_id not in owners:
            owners[booking.user_id] = db.get(User, booking.user_id)
        return owners[booking.user_id]

    def secured(booking, request, invoice) -> bool:
        return booking.overbooked_at is None and stays.booking_state(booking, request, invoice, now) == "secured"

    stays.close_abandoned(db, now)

    # Unpaid hold about to lapse: one reminder with the pay link.
    lapse_from = now - stays.STAY_HOLD
    for booking, request, invoice in _candidates(
        db, StayBooking.secured_at.is_(None), StayBooking.hold_reminder_sent_at.is_(None),
        StayBooking.held_at > lapse_from, StayBooking.held_at <= lapse_from + stays.HOLD_REMINDER_LEAD,
    ):
        if invoice is None or invoice.status != "pending" or stays.booking_state(
            booking, request, invoice, now,
        ) != "held":
            continue
        if not _claim(db, booking.id, "hold_reminder_sent_at", now):
            continue
        expires = stays.lagos_now(stays._aware(booking.held_at) + stays.STAY_HOLD).strftime("%I:%M %p")
        notify_guest(
            request, owner_of(booking),
            f"Your dates at {_store_name(owner_of(booking))} ({stays.date_label(booking.check_in, booking.check_out)}) "
            f"are held until {expires} (Lagos time). Pay now to secure them: {_pay_url(invoice)}",
            f"Your booking hold ends at {expires}. Pay now to keep your dates.",
        )
        stats["hold_reminders"] += 1

    # Secured but the pack wasn't sent (e.g. the queue was down at payment time).
    # Narrowed in SQL to secured or paid bookings so unpaid ones can never fill the batch.
    for booking, request, invoice in _candidates(
        db, StayBooking.checkin_pack_sent_at.is_(None), StayBooking.overbooked_at.is_(None),
        StayBooking.check_out >= today,
        or_(StayBooking.secured_at.isnot(None), Invoice.status == "paid"),
        or_(StorefrontRequest.id.is_(None), StorefrontRequest.status.in_(("pending", "invoiced"))),
        # Waiting on the guest's ID: only the one-off ID request is due, never the pack.
        or_(
            StayBooking.id_status.is_(None), StayBooking.id_status == "approved",
            (StayBooking.id_status == "required") & StayBooking.id_request_sent_at.is_(None),
        ),
    ):
        if secured(booking, request, invoice):
            if booking.secured_at is None and invoice is not None:
                stays.secure(db, invoice, now)
            if send_checkin_pack(db, booking.id, now):
                stats["checkin_packs"] += 1

    if local.hour >= PRE_ARRIVAL_HOUR:
        for booking, request, invoice in _candidates(
            db, StayBooking.pre_arrival_sent_at.is_(None), StayBooking.checkin_pack_sent_at.isnot(None),
            StayBooking.check_in == today + dt.timedelta(days=1),
        ):
            if not secured(booking, request, invoice) or not _claim(db, booking.id, "pre_arrival_sent_at", now):
                continue
            product = booking.product
            address = f"\nAddress: {product.stay_address}" if product.stay_address else ""
            notify_guest(
                request, owner_of(booking),
                f"See you tomorrow! {_stay_line(booking, product)}.{address}{_balance_line(request, booking)}",
                "Your stay starts tomorrow. Open your booking link for the address and check-in time.",
            )
            stats["pre_arrival"] += 1

    if local.hour >= CHECKOUT_REMINDER_HOUR:
        for booking, request, invoice in _candidates(
            db, StayBooking.checkout_reminder_sent_at.is_(None), StayBooking.check_out == today,
        ):
            if not secured(booking, request, invoice) or not _claim(db, booking.id, "checkout_reminder_sent_at", now):
                continue
            time = booking.product.check_out_time or "12:00"
            notify_guest(
                request, owner_of(booking),
                f"Good morning! A reminder that check-out from {booking.product.name} is today by {time}. "
                "Thank you for staying with us.",
                f"Check-out is today by {time}.",
            )
            stats["checkout"] += 1

    for booking, request, invoice in _candidates(
        db, StayBooking.thanks_sent_at.is_(None), StayBooking.check_out <= today,
        StayBooking.check_out >= today - dt.timedelta(days=2),
    ):
        if not secured(booking, request, invoice):
            continue
        if booking.check_out == today and local.strftime("%H:%M") < (booking.product.check_out_time or "12:00"):
            continue
        if not _claim(db, booking.id, "thanks_sent_at", now):
            continue
        owner = owner_of(booking)
        review = f"{settings.FRONTEND_URL.rstrip('/')}/store/{owner.storefront_slug}?review=1" if (
            owner and owner.storefront_slug
        ) else None
        ask = f"\n\nHow was your stay? Leave a review: {review}" if review else ""
        caution = (
            f"\n\nYour ₦{Decimal(booking.caution_fee):,.2f} caution fee will be settled by the host."
            if booking.caution_status == "held" else ""
        )
        notify_guest(
            request, owner, f"Thank you for staying at {booking.product.name}!{caution}{ask}",
            "Thank you for staying with us. Tap the link to leave a review.",
        )
        if booking.caution_status == "held":
            notify_host(
                owner, "Settle the caution fee",
                f"{request.customer_name if request else 'Your guest'} checked out of {booking.product.name}. "
                f"Refund the ₦{Decimal(booking.caution_fee):,.2f} caution fee (or record a deduction):\n"
                f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/stays/bookings/{booking.id}",
            )
        stats["thanks"] += 1

    for booking, request, _invoice in _candidates(
        db, StayBooking.caution_status == "held", StayBooking.caution_reminder_sent_at.is_(None),
        StayBooking.check_out <= today - dt.timedelta(days=CAUTION_REMINDER_DAYS),
    ):
        if not _claim(db, booking.id, "caution_reminder_sent_at", now):
            continue
        notify_host(
            owner_of(booking), "Caution fee still held",
            f"The ₦{Decimal(booking.caution_fee):,.2f} caution fee for "
            f"{request.customer_name if request else 'a guest'} ({booking.product.name}, checked out "
            f"{stays.long_date(booking.check_out)}) is still held. Refund it or record a deduction:\n"
            f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/stays/bookings/{booking.id}",
        )
        stats["caution_reminders"] += 1

    _balance_sweep(db, now, today, owner_of, stats)
    _cleaning_sweep(db, now, local, today, stats)
    return stats


BALANCE_REMINDER_LEAD = dt.timedelta(hours=24)
MAX_BALANCE_DAYS = 15


def _balance_due_text(booking: StayBooking) -> str:
    return stays.lagos_now(stays.balance_due_at(booking.product, booking.check_in)).strftime("%a %d %b, %I:%M %p")


def create_balance_invoice(
    db: Session, booking_id: int, now: dt.datetime | None = None, *, notify: bool = True,
) -> Invoice | None:
    """Deposit stays: once the deposit is paid, invoice the balance automatically. Commits.

    Claimed once (``balance_auto_at``): if the host later cancels or waives it, it is never
    recreated behind their back. Reuses the storefront balance invoice, so the amount is
    computed server-side (total − deposit) and the caution-fee split is unchanged. When
    it can't be created (no bank details, invoice limit, online-only shop) the host gets
    the usual "send the balance" nudge instead.
    """
    from app.services.invoice_service import build_invoice_service
    from app.utils.feature_gate import check_invoice_limit

    now = now or stays.utcnow()
    booking = db.get(StayBooking, booking_id)
    request = booking.request if booking is not None else None
    if (
        booking is None or request is None or booking.status != "active" or booking.secured_at is None
        or booking.overbooked_at is not None or booking.balance_waived_at is not None
        or booking.balance_auto_at is not None or booking.checked_out_at is not None
        or booking.check_out <= stays.lagos_today(now)
        or not orders.can_send_balance(request, request.invoice)
        or not (request.customer_phone or request.customer_email)
    ):
        return None
    owner = db.get(User, booking.user_id)
    if owner is None or (not owner.online_payments_active and not (owner.bank_name and owner.account_number)):
        return None
    if not _claim(db, booking.id, "balance_auto_at", now):
        return None
    try:
        check_invoice_limit(db, owner.id)
        invoice = build_invoice_service(db).create_invoice(
            owner.id,
            {
                "invoice_type": "revenue", "currency": "NGN", "storefront_request_id": request.id,
                "request_balance": True,
                "amount": Decimal(request.order_total) - Decimal(request.deposit_amount),
                "customer_name": request.customer_name or "Guest",
                "customer_phone": request.customer_phone, "customer_email": request.customer_email,
            },
            async_pdf=False, created_by_user_id=owner.id,
        )
    except Exception:  # noqa: BLE001 - the host is nudged to send it by hand
        db.rollback()
        logger.warning("Could not auto-create the balance invoice for stay booking %s", booking_id, exc_info=True)
        return None
    send_invoice(db, invoice)
    db.refresh(booking)
    if not notify:
        return invoice
    amount = f"₦{Decimal(invoice.amount):,.2f}"
    when = _balance_due_text(booking)
    notify_guest(
        request, owner,
        f"Thanks, your deposit for {booking.product.name} ({stays.date_label(booking.check_in, booking.check_out)}) "
        f"is received. The {amount} balance is due by {when}. Pay here: {_pay_url(invoice)}",
        f"Your deposit is received. The balance is due by {when}. Open your booking link to pay.",
    )
    # Booked inside the reminder window: this message already is the reminder.
    if now >= stays.balance_due_at(booking.product, booking.check_in) - BALANCE_REMINDER_LEAD:
        _claim(db, booking.id, "balance_reminder_sent_at", now)
    return invoice


def _balance_sweep(db: Session, now: dt.datetime, today: dt.date, owner_of, stats: dict[str, int]) -> None:
    """Deposit stays: nudge the host to send the balance invoice, remind the guest a day before
    it's due, then tell both once it's overdue. Each message is claimed once."""
    for booking, request, invoice in _candidates(
        db, StorefrontRequest.deposit_amount.isnot(None), Invoice.status == "paid",
        StayBooking.overbooked_at.is_(None), StayBooking.check_in >= today,
        StayBooking.check_in <= today + dt.timedelta(days=MAX_BALANCE_DAYS),
        # The overdue notice is the last balance message; after it the booking leaves this sweep.
        StayBooking.balance_overdue_sent_at.is_(None),
    ):
        info = stays.balance_info(booking, request, invoice, booking.product, now)
        if info is not None and info["status"] == "not_sent" and booking.balance_auto_at is None:
            if create_balance_invoice(db, booking.id, now) is not None:
                stats["balance_invoices"] += 1
                continue
            db.refresh(booking)
        if info is None or info["status"] in ("paid", "waived"):
            continue
        due_at = dt.datetime.fromisoformat(info["due_at"])
        owner = owner_of(booking)
        guest = request.customer_name or "Your guest"
        amount = f"₦{Decimal(info['amount']):,.2f}"
        when = stays.lagos_now(due_at).strftime("%a %d %b, %I:%M %p")
        link = f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/stays/bookings/{booking.id}"
        if now >= due_at - BALANCE_REMINDER_LEAD and info["status"] == "not_sent" and _claim(
            db, booking.id, "balance_nudge_sent_at", now,
        ):
            notify_host(
                owner, "Send the stay balance",
                f"{guest} paid the deposit for {booking.product.name} "
                f"({stays.date_label(booking.check_in, booking.check_out)}). The {amount} balance is due by "
                f"{when}. Send the balance invoice:\n{link}",
            )
            stats["balance_nudges"] += 1
        if now >= due_at:
            if _claim(db, booking.id, "balance_overdue_sent_at", now):
                due = orders.payable(request, invoice)
                pay = f" Pay here: {_pay_url(due)}" if due is not None and due is not invoice else ""
                notify_guest(
                    request, owner,
                    f"Your {amount} balance for {booking.product.name} was due by {when}.{pay} "
                    "Please pay before arrival to keep your booking.",
                    "Your stay balance is overdue. Open your booking link to pay.",
                )
                notify_host(owner, "Stay balance overdue",
                            f"{guest}'s {amount} balance for {booking.product.name} is overdue.\n{link}")
                stats["balance_overdue"] += 1
        elif info["status"] == "due" and now >= due_at - BALANCE_REMINDER_LEAD and _claim(
            db, booking.id, "balance_reminder_sent_at", now,
        ):
            due = orders.payable(request, invoice)
            pay = f" Pay here: {_pay_url(due)}" if due is not None else ""
            notify_guest(
                request, owner,
                f"A reminder: your {amount} balance for {booking.product.name} is due by {when}.{pay}",
                f"Your stay balance is due by {when}. Open your booking link to pay.",
            )
            stats["balance_reminders"] += 1


def _cleaning_sweep(db: Session, now: dt.datetime, local: dt.datetime, today: dt.date, stats: dict[str, int]) -> None:
    """After check-out time, create a cleaning task (and mark rooms dirty) for stays the front desk
    didn't check out by hand. Front-desk check-ins are left to the manual check-out."""
    from sqlalchemy import exists

    from app.models.hotel_models import StayHousekeepingTask
    from app.services import hotel

    for booking, request, invoice in _candidates(
        db, StayBooking.check_out <= today, StayBooking.check_out >= today - dt.timedelta(days=2),
        StayBooking.checked_out_at.is_(None), StayBooking.checked_in_at.is_(None),
        ~exists().where(StayHousekeepingTask.booking_id == StayBooking.id),
    ):
        if booking.overbooked_at is not None or stays.booking_state(booking, request, invoice, now) != "secured":
            continue
        if booking.check_out == today and local.strftime("%H:%M") < (booking.product.check_out_time or "12:00"):
            continue
        if hotel.ensure_cleaning_task(db, booking, now):
            stats["cleaning_tasks"] += 1


def _digest_once(owner_id: int, day: dt.date) -> bool:
    try:
        from app.db.redis_client import get_redis_client

        return bool(get_redis_client().set(f"stays:digest:{owner_id}:{day.isoformat()}", "1", nx=True, ex=2 * 86400))
    except Exception:  # noqa: BLE001 - beat runs this once a day; a rare duplicate beats silence
        return True


def morning_summary(db: Session, now: dt.datetime | None = None) -> int:
    """Each host's arrivals and departures today, once per day."""
    now = now or stays.utcnow()
    today = stays.lagos_today(now)
    owner_ids = [
        uid for (uid,) in db.query(StayBooking.user_id).filter(
            StayBooking.status == "active", (StayBooking.check_in == today) | (StayBooking.check_out == today),
        ).distinct().limit(5000)
    ]
    sent = 0
    for owner_id in owner_ids:
        moves = stays.today_moves(db, owner_id, today, now)
        if not (moves["arrivals"] or moves["departures"]) or not _digest_once(owner_id, today):
            continue

        def describe(rows: list[dict]) -> str:
            return "\n".join(
                f"• {r['guest_name'] or 'Guest'} — {r['unit_name']} ({r['nights']} night"
                f"{'s' if r['nights'] != 1 else ''}, {r['payment_status'].replace('_', ' ')})"
                for r in rows
            ) or "• None"

        message = (
            f"Today's stays ({stays.long_date(today)}):\n\nArrivals:\n{describe(moves['arrivals'])}"
            f"\n\nDepartures:\n{describe(moves['departures'])}\n\n"
            f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/stays"
        )
        if notify_host(db.get(User, owner_id), "Today's arrivals and departures", message):
            sent += 1
    return sent
