"""Buyer-visible lifecycle for manual storefront order requests.

Payment state comes from the linked invoice; fulfilment progress is set by the
business. Buyers see the stage through a private tracking link and, when they
gave an email, receive an update at each step.
"""

from __future__ import annotations

import datetime as dt
import logging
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
}
RANK = {None: 0, "preparing": 1, "ready": 2, "out_for_delivery": 2, "completed": 3}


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


def fully_paid(request: StorefrontRequest, invoice: Invoice | None) -> bool:
    if request.deposit_amount is not None:
        balance = balance_invoice(request)
        return bool(balance and balance.status == "paid")
    return bool(invoice and invoice.status == "paid")


def can_send_balance(request: StorefrontRequest, invoice: Invoice | None) -> bool:
    return (
        request.status == "invoiced" and request.deposit_amount is not None
        and invoice is not None and invoice.status == "paid" and balance_invoice(request) is None
    )


def payable(request: StorefrontRequest, invoice: Invoice | None) -> Invoice | None:
    """The invoice the buyer should pay next, if any."""
    for candidate in (balance_invoice(request), invoice):
        if candidate is not None and candidate.status in ("pending", "awaiting_confirmation"):
            return candidate
    return None


def stage(request: StorefrontRequest, invoice: Invoice | None) -> str:
    if request.status == "declined":
        return "declined"
    if request.status == "pending":
        return "received"
    if invoice is None or invoice.status == "cancelled":
        return "cancelled"
    if request.fulfilment_status:
        return request.fulfilment_status
    if fully_paid(request, invoice):
        return "paid"
    if request.deposit_amount is not None and invoice.status == "paid":
        return "deposit_paid"
    return "invoice_sent"


def next_statuses(request: StorefrontRequest, invoice: Invoice | None) -> list[str]:
    if request.status != "invoiced" or invoice is None or invoice.status == "cancelled":
        return []
    handover = "out_for_delivery" if request.fulfilment_method == "delivery" else "ready"
    current = RANK[request.fulfilment_status]
    return [status for status in ("preparing", handover, "completed") if RANK[status] > current]


def steps(request: StorefrontRequest, invoice: Invoice | None) -> list[dict]:
    """Ordered checklist; ``done`` reflects facts, so preparing before payment never shows paid."""
    handover = "out_for_delivery" if request.fulfilment_method == "delivery" else "ready"
    rank = RANK.get(request.fulfilment_status, 0)
    deposit = request.deposit_amount is not None
    done = {
        "received": True,
        "invoice_sent": request.status == "invoiced",
        **({"deposit_paid": bool(invoice and invoice.status == "paid")} if deposit else {}),
        "paid": fully_paid(request, invoice),
        "preparing": rank >= 1,
        handover: rank >= 2,
        "completed": rank >= 3,
    }
    names = {"invoice_sent": "Deposit invoice sent", "paid": "Paid in full"} if deposit else {}
    return [
        {"key": key, "label": names.get(key) or label(key, request.fulfilment_method), "done": value}
        for key, value in done.items()
    ]


def notify_buyer(email: str | None, store_name: str, message: str, url: str | None) -> None:
    """Best-effort email; the tracking link stays the source of truth."""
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


def notify_seller(email: str | None, phone: str | None, subject: str, message: str) -> bool:
    """Email the business, falling back to its verified WhatsApp number."""
    from app.bot.whatsapp_client import WhatsAppClient
    from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

    if email:
        try:
            if send_smtp_email(email, subject, None, message):
                return True
        except EmailOutcomeUnknown:
            return True
        except Exception:  # noqa: BLE001
            logger.exception("Seller email failed")
    if phone and settings.WHATSAPP_API_KEY:
        return bool(WhatsAppClient(settings.WHATSAPP_API_KEY).send_text(phone, message))
    return False


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def send_reminders(db, now: dt.datetime) -> dict[str, int]:
    """One-off nudges that move requests toward invoices and invoices toward payment.

    - Buyer: the order is due within 24 hours.
    - Buyer: an order invoice has been unpaid for 48 hours (once per order).
    - Seller: requests waiting over 12 hours for review (one digest per business).
    """
    from sqlalchemy import func

    from app.models.models import User

    req = StorefrontRequest
    stats = {"due_soon": 0, "unpaid": 0, "seller_digests": 0}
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
        if row.invoice is None or row.invoice.status == "cancelled" or not row.customer_email:
            continue
        when = _aware(row.needed_by).astimezone(_lagos()).strftime("%a %d %b, %I:%M %p")
        notify_buyer(row.customer_email, store_name(row.user_id),
                     f"Reminder: your order with {store_name(row.user_id)} is due {when} (Lagos time).",
                     tracking_url(row.tracking_token))
        stats["due_soon"] += 1

    for row in open_orders.filter(req.followup_sent_at.is_(None)).limit(500).all():
        due = payable(row, row.invoice)
        if due is None or _aware(due.created_at) > now - dt.timedelta(hours=48):
            continue
        row.followup_sent_at = now
        if not row.customer_email:
            continue
        pay = f"{settings.FRONTEND_URL.rstrip('/')}/pay/{due.invoice_id}"
        notify_buyer(row.customer_email, store_name(row.user_id),
                     f"Your invoice from {store_name(row.user_id)} for ₦{due.amount:,.2f} is still unpaid. "
                     f"Pay here: {pay}", tracking_url(row.tracking_token))
        stats["unpaid"] += 1

    waiting: dict[int, list[StorefrontRequest]] = defaultdict(list)
    for row in db.query(req).filter(
        req.status == "pending", req.merchant_reminded_at.is_(None),
        req.created_at <= now - dt.timedelta(hours=12),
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
            f"{'have' if count != 1 else 'has'} waited over 12 hours. "
            "Send invoices so buyers can pay, or decline what you can't fulfil:\n"
            f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/storefront/orders"
        )
        if notify_seller(owner.email, owner.phone if owner.phone_verified else None,
                         "Order requests are waiting", message):
            stats["seller_digests"] += 1
    db.commit()
    return stats


def _lagos():
    from zoneinfo import ZoneInfo

    return ZoneInfo("Africa/Lagos")
