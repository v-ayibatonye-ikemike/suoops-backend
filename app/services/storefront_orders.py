"""Buyer-visible lifecycle for manual storefront order requests.

Payment state comes from the linked invoice; fulfilment progress is set by the
business. Buyers see the stage through a private tracking link and, when they
gave an email, receive an update at each step.
"""

from __future__ import annotations

import logging
import secrets

from app.core.config import settings
from app.models.models import Invoice, StorefrontRequest

logger = logging.getLogger(__name__)

LABELS = {
    "received": "Request received",
    "invoice_sent": "Invoice sent",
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


def stage(request: StorefrontRequest, invoice: Invoice | None) -> str:
    if request.status == "declined":
        return "declined"
    if request.status == "pending":
        return "received"
    if invoice is None or invoice.status == "cancelled":
        return "cancelled"
    if request.fulfilment_status:
        return request.fulfilment_status
    return "paid" if invoice.status == "paid" else "invoice_sent"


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
    done = {
        "received": True,
        "invoice_sent": request.status == "invoiced",
        "paid": bool(invoice and invoice.status == "paid"),
        "preparing": rank >= 1,
        handover: rank >= 2,
        "completed": rank >= 3,
    }
    return [{"key": key, "label": label(key, request.fulfilment_method), "done": value} for key, value in done.items()]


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
