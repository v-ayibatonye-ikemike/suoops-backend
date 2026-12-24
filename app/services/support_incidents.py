"""Private, bounded incident capture on the existing support queue."""

import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.models.models import User
from app.models.support_models import SupportTicket, TicketCategory, TicketPriority, TicketStatus
from app.services.support_tickets import NO_CONTACT_EMAIL, persist_new_ticket

logger = logging.getLogger(__name__)
ACTIVE = (TicketStatus.OPEN, TicketStatus.IN_PROGRESS, TicketStatus.WAITING)
DELIVERY_CODES = {
    "provider_http_4xx", "provider_outcome_unknown", "provider_not_configured",
    "invoice_notification_preparation_failed", "provider_delivery_failed",
    "provider_rate_limited", "provider_connect_timeout",
}
DELIVERY_CHANNELS = {"whatsapp"}
WHATSAPP_UNDELIVERABLE = "131026"


def lock_support_identity(db: Session, identity: str) -> None:
    if db.get_bind().dialect.name == "postgresql":
        key = int.from_bytes(hashlib.sha256(identity.encode()).digest()[:8], signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def lock_support_owner(db: Session, user_id: int) -> None:
    lock_support_identity(db, f"support-user:{user_id}")


def safe_location(location: str) -> str:
    """Keep only known UI sections, never URLs, IDs, queries or user text."""
    section = location.split("?", 1)[0].strip("/").split("/")
    if section and section[0] == "dashboard":
        name = section[1] if len(section) > 1 else "dashboard"
        if name in {
            "dashboard", "invoices", "billing", "settings", "inventory", "collections",
            "support", "analytics", "expenses", "tax",
        }:
            return f"/dashboard/{name}" if name != "dashboard" else "/dashboard"
    return "/dashboard"


def record_incident(
    db: Session, *, user_id: int, source: str, location: str, correlation_id: str | None = None,
    delivery_code: str | None = None, channel: str | None = None, provider_code: str | None = None,
) -> SupportTicket | None:
    """Deduplicate for 24 hours; at most five new automatic tickets per user/day.

    PostgreSQL transaction locks serialize capture across workers. Call in a
    separate session from failed business transactions. Never pass exceptions,
    headers, customer messages or request bodies here.
    """
    if source not in {"web_error", "api_error", "ai_provider", "assistant_help", "delivery_error"}:
        raise ValueError("Unsupported incident source")
    if source == "delivery_error" and (delivery_code not in DELIVERY_CODES or channel not in DELIVERY_CHANNELS):
        raise ValueError("Unsupported delivery classification")
    if provider_code is not None and not re.fullmatch(r"[0-9]{1,7}", provider_code):
        raise ValueError("Unsupported provider code")
    user = db.get(User, user_id)
    if not user:
        return None
    lock_support_owner(db, user_id)
    location = safe_location(location)
    fingerprint_key = f"{source}:{location}"
    if source == "delivery_error":
        fingerprint_key += f":{channel}:{delivery_code}"
        if provider_code:
            fingerprint_key += f":{provider_code}"
    fingerprint = hashlib.sha256(fingerprint_key.encode()).hexdigest()
    since = datetime.now(timezone.utc) - timedelta(days=1)
    ticket = db.query(SupportTicket).filter(
        SupportTicket.owner_user_id == user_id,
        SupportTicket.fingerprint == fingerprint,
        SupportTicket.status.in_(ACTIVE),
        SupportTicket.created_at >= since,
    ).first()
    cid = correlation_id if correlation_id and re.fullmatch(r"[a-f0-9]{32}", correlation_id) else None
    if ticket:
        ticket.occurrences += 1
        ticket.correlation_id = cid or ticket.correlation_id
        db.commit()
        return ticket
    count = db.query(func.count(SupportTicket.id)).filter(
        SupportTicket.owner_user_id == user_id, SupportTicket.fingerprint.isnot(None),
        SupportTicket.created_at >= since,
    ).scalar()
    if count >= 5:
        logger.warning("Automatic support daily cap reached user_id=%s", user_id)
        return None
    subject = f"Web issue: {source} at {location}"
    message = (
        f"An unexpected {source.replace('_', ' ')} occurred at {location}. "
        "No payment or account change has been confirmed. "
        "Please describe what you were trying to do when contacting support."
    )
    notes = f"Source={source}; section={location}; correlation={cid or 'unavailable'}"
    if source == "delivery_error":
        subject = f"{channel.title()} invoice notification needs review"
        message = (
            f"We could not confirm an invoice notification through {channel}. "
            "The invoice may already exist; do not create a duplicate invoice. "
            "An uncertain delivery outcome does not prove that the recipient did not receive it. "
            "Check its delivery status before retrying and add safe details here for support."
        )
        notes += f"; channel={channel}; code={delivery_code}"
        if provider_code:
            notes += f"; provider_code={provider_code}"
        if delivery_code == "provider_delivery_failed" and provider_code == WHATSAPP_UNDELIVERABLE:
            message = (
                "WhatsApp could not deliver an invoice notification to your customer's number. "
                "The number may be mistyped or may not be on WhatsApp. "
                "Your invoice is saved; do not create a duplicate invoice. "
                "Open the invoice marked as failed in your dashboard, confirm the number with your customer, "
                "and send them the invoice or receipt directly."
            )
            notes += " (undeliverable: check the recipient's number; resending to it is unlikely to help)"
    ticket = SupportTicket(
        owner_user_id=user_id, name=user.name or "SuoOps customer",
        email=user.email or NO_CONTACT_EMAIL,
        subject=subject, message=message, internal_notes=notes,
        fingerprint=fingerprint, correlation_id=cid,
        category=TicketCategory.TECHNICAL, priority=TicketPriority.HIGH,
    )
    persist_new_ticket(db, ticket, reference_prefix="WEB-", automated=True)
    db.refresh(ticket)
    return ticket


def capture_incident(
    *, user_id: int, source: str, location: str, correlation_id: str | None = None,
    delivery_code: str | None = None, channel: str | None = None,
) -> str | None:
    from app.db.session import SessionLocal

    try:
        with SessionLocal() as db:
            ticket = record_incident(
                db, user_id=user_id, source=source, location=location, correlation_id=correlation_id,
                delivery_code=delivery_code, channel=channel,
            )
            return f"WEB-{ticket.id}" if ticket else None
    except Exception:
        logger.exception("Support incident persistence failed correlation=%s", correlation_id)
        return None


def capture_outbound_incident(key: str) -> str | None:
    """Inspect committed delivery evidence; never interfere with a send/receipt."""
    from app.bot.message_delivery import SessionLocal
    from app.models.models import Invoice
    from app.models.whatsapp_models import WhatsAppOutbound
    from app.services.invoice_whatsapp import invoice_delivery_evidence

    try:
        with SessionLocal() as db:
            row = db.get(WhatsAppOutbound, key)
            if (
                row is None or row.invoice_id is None or row.state not in {"failed", "uncertain"}
                or row.purpose not in {"invoice.customer", "invoice.dispatch"}
            ):
                return None
            invoice = db.get(Invoice, row.invoice_id)
            if invoice is None or invoice_delivery_evidence(db, invoice)["status"] not in {"failed", "uncertain"}:
                return None
            code, _, provider_code = (row.error or "").partition(":")
            if re.fullmatch(r"provider_http_4\d\d", code):
                code = "provider_http_4xx"
            elif code in {"sender_interrupted", "delivery_outcome_unknown"}:
                code = "provider_outcome_unknown"
            if code not in DELIVERY_CODES:
                logger.warning("Unclassified invoice delivery failure; ticket not created")
                return None
            ticket = record_incident(
                db, user_id=invoice.issuer_id, source="delivery_error",
                location="/dashboard/invoices", delivery_code=code, channel="whatsapp",
                provider_code=provider_code or None,
            )
            return f"WEB-{ticket.id}" if ticket else None
    except Exception:
        logger.exception("Invoice delivery support incident persistence failed")
        return None
