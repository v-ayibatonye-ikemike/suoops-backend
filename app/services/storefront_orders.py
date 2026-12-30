"""Buyer-visible lifecycle for manual storefront order requests.

Payment state comes from the linked invoice; fulfilment progress is set by the
business. Buyers see the stage through a private tracking link and, when they
gave an email, receive an update at each step.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import secrets
from collections import defaultdict

from app.core.config import settings
from app.models.models import Invoice, StorefrontRequest

logger = logging.getLogger(__name__)

LABELS = {
    "received": "Request received",
    "invoice_sent": "Invoice sent",
    "deposit_paid": "Deposit received",
    "paid": "Payment received",
    "preparing": "Being prepared",
    "ready": "Ready",
    "out_for_delivery": "Out for delivery",
    "completed": "Completed",
    "declined": "Declined by the seller",
    "cancelled": "Cancelled",
    "no_show": "Missed appointment",
}
RANK = {None: 0, "preparing": 1, "ready": 2, "out_for_delivery": 2, "completed": 3}


# A request the seller hasn't invoiced lapses; a stay request lapses with its 2-hour date hold.
REQUEST_TTL = dt.timedelta(hours=72)
REQUEST_REMINDER_AFTER = dt.timedelta(hours=12)
STAY_REQUEST_REMINDER_AFTER = dt.timedelta(hours=1)


def draft_invoice(lines: list[dict], amount) -> dict:
    """The seller's draft invoice for a request. Drafts cost nothing; the fee is charged on issue."""
    return {"amount": str(amount), "lines": [{**line, "unit_price": str(line["unit_price"])} for line in lines]}


def draft_out(request: StorefrontRequest, paid_count: int) -> dict | None:
    """The draft with the fee issuing it will charge, for the review-and-send screen."""
    from decimal import Decimal

    from app.utils.feature_gate import platform_fee_kobo

    draft = request.draft_invoice
    if not draft or request.status != "pending":
        return None
    return {
        "amount": draft["amount"],
        "lines": [{**line, "unit_price": float(line["unit_price"])} for line in draft["lines"]],
        "fee_kobo": platform_fee_kobo(Decimal(draft["amount"]), channel="manual", paid_count=paid_count),
    }


def close_request(request: StorefrontRequest, status: str) -> None:
    """Decline or expire an uninvoiced request: drop its draft and keep only what the tracking page shows."""
    request.status = status
    request.draft_invoice = None
    request.customer_phone = request.customer_email = request.delivery_address = request.reference_photo = None


def new_token() -> str:
    return secrets.token_urlsafe(24)


def tracking_url(token: str | None) -> str | None:
    return f"{settings.FRONTEND_URL.rstrip('/')}/track/{token}" if token else None


def label(stage: str, method: str | None) -> str:
    return "Ready for pickup" if stage == "ready" and method == "pickup" else LABELS[stage]


def balance_invoice(request: StorefrontRequest) -> Invoice | None:
    """The live balance invoice of a deposit order; a cancelled one can be reissued."""
    balance = request.balance_invoice
    return balance if balance is not None and balance.status != "cancelled" else None


def is_merchant_job(request: StorefrontRequest) -> bool:
    """A delivery a dispatch business runs for a merchant: no per-job invoice; fees go on a statement."""
    return request.source == "merchant" and request.status == "invoiced" and request.invoice_id is None


def fully_paid(request: StorefrontRequest, invoice: Invoice | None) -> bool:
    if is_merchant_job(request):
        return True
    if request.deposit_amount is not None:
        balance = balance_invoice(request)
        return bool(balance and balance.status == "paid")
    return bool(invoice and invoice.status == "paid")


def can_send_balance(request: StorefrontRequest, invoice: Invoice | None) -> bool:
    return (
        request.status == "invoiced" and request.deposit_amount is not None
        and request.fulfilment_status != "cancelled"
        and invoice is not None and invoice.status == "paid" and balance_invoice(request) is None
    )


def payable(request: StorefrontRequest, invoice: Invoice | None) -> Invoice | None:
    """The invoice the buyer should pay next, if any (none once the buyer cancelled)."""
    if request.status == "cancelled" or request.fulfilment_status == "cancelled":
        return None
    for candidate in (balance_invoice(request), invoice):
        if candidate is not None and candidate.status in ("pending", "awaiting_confirmation"):
            return candidate
    return None


def stage(request: StorefrontRequest, invoice: Invoice | None) -> str:
    if request.status == "declined":
        return "declined"
    if request.status == "cancelled":
        return "cancelled"
    if request.status == "pending":
        return "received"
    if is_merchant_job(request):
        return request.fulfilment_status or "received"
    if invoice is None or invoice.status == "cancelled":
        return "cancelled"
    if request.appt_no_show_at is not None:
        return "no_show"
    if request.fulfilment_status:
        return request.fulfilment_status
    if fully_paid(request, invoice):
        return "paid"
    if request.deposit_amount is not None and invoice.status == "paid":
        return "deposit_paid"
    return "invoice_sent"


def next_statuses(request: StorefrontRequest, invoice: Invoice | None) -> list[str]:
    open_job = is_merchant_job(request) or (
        request.status == "invoiced" and invoice is not None and invoice.status != "cancelled"
    )
    if not open_job or request.fulfilment_status == "cancelled":
        return []
    handover = "out_for_delivery" if request.fulfilment_method == "delivery" else "ready"
    current = RANK[request.fulfilment_status]
    # A deposit invoice covers only part of the order: the rest must be invoiced before it's handed over.
    stages = ("preparing",) if request.deposit_amount is not None and balance_invoice(request) is None else (
        "preparing", handover, "completed",
    )
    return [status for status in stages if RANK[status] > current]


def steps(request: StorefrontRequest, invoice: Invoice | None) -> list[dict]:
    """Ordered checklist; ``done`` reflects facts, so preparing before payment never shows paid."""
    handover = "out_for_delivery" if request.fulfilment_method == "delivery" else "ready"
    rank = RANK.get(request.fulfilment_status, 0)
    deposit = request.deposit_amount is not None
    merchant = is_merchant_job(request)
    done = {
        "received": True,
        **({} if merchant else {"invoice_sent": request.status == "invoiced"}),
        **({"deposit_paid": bool(invoice and invoice.status == "paid")} if deposit else {}),
        **({} if merchant else {"paid": fully_paid(request, invoice)}),
        "preparing": rank >= 1,
        handover: rank >= 2,
        "completed": rank >= 3,
    }
    names = {"invoice_sent": "Deposit invoice sent", "paid": "Paid in full"} if deposit else {}
    return [
        {"key": key, "label": names.get(key) or label(key, request.fulfilment_method), "done": value}
        for key, value in done.items()
    ]


TRACK_CODE = re.compile(r"\bTRK-([A-Za-z0-9_-]{20,64})")
TRACK_WORDS = {"track", "track order", "my order", "order status"}


def whatsapp_if_open(phone: str | None, text: str) -> bool:
    """Send a free-form WhatsApp message only inside the free 24-hour window."""
    from app.bot.conversation_window import is_window_open
    from app.bot.whatsapp_client import WhatsAppClient

    digits = WhatsAppClient._clean_recipient(phone) if phone else None
    if not digits or not settings.WHATSAPP_API_KEY:
        return False
    if not (is_window_open(digits) or is_window_open(f"+{digits}")):
        return False
    try:
        return bool(WhatsAppClient(settings.WHATSAPP_API_KEY).send_text(digits, text))
    except Exception:  # noqa: BLE001 - a failed chat message falls back to email
        logger.exception("Order WhatsApp update failed")
        return False


def buyer_phones(request: StorefrontRequest) -> tuple[str | None, ...]:
    return (request.whatsapp_updates_to, request.customer_phone)


def notify_buyer(
    email: str | None, store_name: str, message: str, url: str | None, phones: tuple[str | None, ...] = (),
) -> None:
    """WhatsApp when the buyer's free window is open, otherwise best-effort email."""
    chat = f"{message}\n\nTrack your order: {url}\nReply TRACK anytime for an update." if url else message
    if any(whatsapp_if_open(phone, chat) for phone in dict.fromkeys(p for p in phones if p)):
        return
    if not email:
        return
    from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

    body = f"{message}\n\nTrack your order: {url}" if url else message
    try:
        send_smtp_email(email, f"Your order with {store_name}", None, body)
    except EmailOutcomeUnknown:
        logger.warning("Order update email outcome unknown")
    except Exception:  # noqa: BLE001 - never fail the seller's action over a buyer email
        logger.exception("Order update email failed")


def _status_line(db, request: StorefrontRequest) -> str:
    from app.models.models import User

    owner = db.get(User, request.user_id)
    name = (owner.business_name or owner.name) if owner else "the seller"
    current = stage(request, request.invoice)
    due = payable(request, request.invoice)
    line = f"*{name}*: {label(current, request.fulfilment_method)}"
    if due is not None:
        line += f"\nPay: {settings.FRONTEND_URL.rstrip('/')}/pay/{due.invoice_id}"
    return f"{line}\nTrack: {tracking_url(request.tracking_token)}"


def handle_buyer_message(db, sender: str, text: str) -> str | None:
    """Reply to a buyer's tracking code or TRACK request; ``None`` lets the normal bot handle it."""
    from sqlalchemy import func, or_

    from app.bot.whatsapp_client import WhatsAppClient

    digits = WhatsAppClient._clean_recipient(sender)
    if not digits:
        return None
    from app.services.appointments import handle_confirm_reply

    if (confirmed := handle_confirm_reply(db, digits, text)) is not None:
        return confirmed
    match = TRACK_CODE.search(text)
    if match:
        request = db.query(StorefrontRequest).filter_by(tracking_token=match.group(1)).one_or_none()
        if request is None:
            return "We couldn't find that order. Open the tracking link from the store and try again."
        request.whatsapp_updates_to = digits
        db.commit()
        return (
            "You'll get updates for this order here while we're chatting.\n\n"
            f"{_status_line(db, request)}\n\nReply TRACK anytime for an update."
        )
    if " ".join(text.lower().split()) not in TRACK_WORDS:
        return None
    req = StorefrontRequest
    rows = (
        db.query(req).filter(
            or_(req.whatsapp_updates_to == digits, req.customer_phone == f"+{digits}"),
            req.status != "declined", func.coalesce(req.fulfilment_status, "") != "completed",
        ).order_by(req.id.desc()).limit(3).all()
    )
    if not rows:
        return None
    return "\n\n".join(_status_line(db, row) for row in rows) + "\n\nReply TRACK anytime for an update."



def notify_seller(email: str | None, phone: str | None, subject: str, message: str) -> bool:
    """WhatsApp the business inside its free 24-hour window, otherwise email it."""
    from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

    if whatsapp_if_open(phone, message):
        return True
    if email:
        try:
            if send_smtp_email(email, subject, None, message):
                return True
        except EmailOutcomeUnknown:
            return True
        except Exception:  # noqa: BLE001
            logger.exception("Seller email failed")
    return False


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def send_reminders(db, now: dt.datetime) -> dict[str, int]:
    """One-off nudges that move requests toward invoices and invoices toward payment.

    - Buyer: the order is due within 24 hours.
    - Buyer: an order invoice has been unpaid for 48 hours (once per order).
    - Seller: requests waiting over 12 hours (1 hour for stays) for their draft invoice to be issued.
    - Requests never invoiced expire after 72 hours (stays: when the 2-hour date hold lapses).
    """
    from sqlalchemy import func

    from app.models.models import User

    req = StorefrontRequest
    stats = {"due_soon": 0, "unpaid": 0, "seller_digests": 0, "expired": 0}
    names: dict[int, str] = {}

    def store_name(owner_id: int) -> str:
        if owner_id not in names:
            owner = db.get(User, owner_id)
            names[owner_id] = (owner.business_name or owner.name) if owner else "the seller"
        return names[owner_id]

    open_orders = db.query(req).filter(
        req.status == "invoiced", func.coalesce(req.fulfilment_status, "") != "completed",
    )
    due_soon = open_orders.filter(
        req.reminder_sent_at.is_(None), req.needed_by.isnot(None),
        req.needed_by > now, req.needed_by <= now + dt.timedelta(hours=24),
    ).limit(200).all()
    for row in due_soon:
        row.reminder_sent_at = now
        if row.invoice is None or row.invoice.status == "cancelled" or row.fulfilment_status == "cancelled":
            continue
        if row.duration_minutes and getattr(db.get(User, row.user_id), "appt_reminders_enabled", False):
            continue  # Slot bookings get the appointment reminders instead.
        when = _aware(row.needed_by).astimezone(_lagos()).strftime("%a %d %b, %I:%M %p")
        notify_buyer(row.customer_email, store_name(row.user_id),
                     f"Reminder: your order with {store_name(row.user_id)} is due {when} (Lagos time).",
                     tracking_url(row.tracking_token), buyer_phones(row))
        stats["due_soon"] += 1

    for row in open_orders.filter(req.followup_sent_at.is_(None)).limit(500).all():
        due = payable(row, row.invoice)
        if due is None or _aware(due.created_at) > now - dt.timedelta(hours=48):
            continue
        row.followup_sent_at = now
        pay = f"{settings.FRONTEND_URL.rstrip('/')}/pay/{due.invoice_id}"
        notify_buyer(row.customer_email, store_name(row.user_id),
                     f"Your invoice from {store_name(row.user_id)} for ₦{due.amount:,.2f} is still unpaid. "
                     f"Pay here: {pay}", tracking_url(row.tracking_token), buyer_phones(row))
        stats["unpaid"] += 1

    from sqlalchemy import and_, exists, or_

    from app.models.stay_models import StayBooking

    is_stay = exists().where(StayBooking.request_id == req.id)
    stay_ttl = _stay_hold()
    for row in db.query(req).filter(
        req.status == "pending",
        or_(req.created_at <= now - REQUEST_TTL, and_(is_stay, req.created_at <= now - stay_ttl)),
    ).limit(500).all():
        email, phones = row.customer_email, buyer_phones(row)
        close_request(row, "expired")
        if row.repeat_order_id is not None:
            from app.services import repeat_orders

            repeat_orders.on_request_closed(db, row)
        notify_buyer(email, store_name(row.user_id),
                     f"{store_name(row.user_id)} didn't send an invoice in time, so this order request has expired. "
                     "You haven't been charged.", tracking_url(row.tracking_token), phones)
        stats["expired"] += 1

    waiting: dict[int, list[StorefrontRequest]] = defaultdict(list)
    for row in db.query(req).filter(
        req.status == "pending", req.merchant_reminded_at.is_(None),
        or_(
            req.created_at <= now - REQUEST_REMINDER_AFTER,
            and_(is_stay, req.created_at <= now - STAY_REQUEST_REMINDER_AFTER),
        ),
    ).limit(500).all():
        waiting[row.user_id].append(row)
    for owner_id, rows in waiting.items():
        for row in rows:
            row.merchant_reminded_at = now
        owner = db.get(User, owner_id)
        if owner is None:
            continue
        count = len(rows)
        message = (
            f"{count} storefront order request{'s' if count != 1 else ''} "
            f"{'are' if count != 1 else 'is'} waiting with a draft invoice ready. "
            "Issue the invoice or the order expires (booking requests within 2 hours, other orders after "
            "72 hours). Decline what you can't fulfil:\n"
            f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/storefront/orders"
        )
        if notify_seller(owner.email, owner.phone if owner.phone_verified else None,
                         "Issue the invoice or this order expires", message):
            stats["seller_digests"] += 1
    db.commit()
    return stats


def _stay_hold() -> dt.timedelta:
    from app.services.stays import STAY_HOLD

    return STAY_HOLD


def _lagos():
    from zoneinfo import ZoneInfo

    return ZoneInfo("Africa/Lagos")
