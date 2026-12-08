"""Durable invoice notification intent and customer-visible delivery evidence."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
from typing import Literal, TypedDict

from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.bot.message_delivery import document_attachments
from app.db.session import SessionLocal
from app.models.models import Invoice
from app.models.whatsapp_models import WhatsAppOutbound

logger = logging.getLogger(__name__)

DeliveryState = Literal[
    "not_requested", "not_confirmed", "queued", "sending", "sent", "delivered", "read", "failed", "uncertain", "test"
]


class InvoiceDeliveryEvidence(TypedDict):
    status: DeliveryState
    pdf_awaiting_reply: bool
    confirmed_at: str | None


def queue_invoice_delivery(db: Session, invoice: Invoice, recipient: str) -> None:
    from app.bot.whatsapp_client import WhatsAppClient

    phone = WhatsAppClient._clean_recipient(recipient)
    if phone is None:
        raise ValueError("Enter a valid WhatsApp phone number, including its country code.")
    key = hashlib.sha256(f"invoice:{invoice.id}:dispatch".encode()).hexdigest()
    if db.get(WhatsAppOutbound, key) is None:
        db.add(
            WhatsAppOutbound(
                key=key,
                invoice_id=invoice.id,
                inbound_key=None,
                purpose="invoice.dispatch",
                payload={"to": phone},
                state="pending",
                created_at=dt.datetime.now(dt.timezone.utc),
            )
        )


def prepare_invoice_delivery(key: str) -> bool:
    from app.services.notification.service import NotificationService

    now = dt.datetime.now(dt.timezone.utc)
    with SessionLocal() as db:
        job = db.get(WhatsAppOutbound, key)
        if job is None:
            return False
        invoice = (
            db.query(Invoice)
            .options(joinedload(Invoice.customer), joinedload(Invoice.issuer), joinedload(Invoice.lines))
            .filter(Invoice.id == job.invoice_id)
            .one_or_none()
        )
        if invoice is None:
            job.state, job.error = "failed", "invoice_not_found"
            db.commit()
            return False
        created_at = job.created_at.replace(tzinfo=dt.timezone.utc) if job.created_at.tzinfo is None else job.created_at
        if not invoice.pdf_url and now - created_at < dt.timedelta(minutes=10):
            job.state, job.error = "pending", "waiting_for_invoice_pdf"
            job.available_at = now + dt.timedelta(seconds=15)
            db.commit()
            return False
        accepted = asyncio.run(NotificationService().send_invoice_whatsapp(invoice, job.payload["to"], invoice.pdf_url))
        job.state = "prepared" if accepted else "failed"
        job.error = None if accepted else "invoice_notification_preparation_failed"
        job.status_at = now
        db.commit()
        if not accepted:
            logger.error("Invoice WhatsApp preparation failed for invoice %s", invoice.invoice_id)
    if not accepted:
        from app.services.support_incidents import capture_outbound_incident

        capture_outbound_incident(key)
    return accepted


def invoice_delivery_evidence(db: Session, invoice: Invoice) -> InvoiceDeliveryEvidence:
    match = WhatsAppOutbound.invoice_id == invoice.id
    if invoice.source_message_key:
        match = or_(
            match,
            (WhatsAppOutbound.invoice_id.is_(None)) & (WhatsAppOutbound.inbound_key == invoice.source_message_key),
        )
    rows = (
        db.query(WhatsAppOutbound)
        .filter(match, WhatsAppOutbound.purpose.in_(["invoice.dispatch", "invoice.customer"]))
        .all()
    )
    messages = [row for row in rows if row.purpose == "invoice.customer"]
    pdf_messages = [row for row in messages if document_attachments(row.payload)]
    if pdf_messages:
        messages = pdf_messages
    states = {row.state for row in messages}
    status: DeliveryState
    if not rows:
        status = "not_confirmed" if invoice.customer and invoice.customer.phone else "not_requested"
    elif "failed" in states or (
        not messages and any(row.state == "failed" for row in rows if row.purpose == "invoice.dispatch")
    ):
        status = "failed"
    elif "uncertain" in states:
        status = "uncertain"
    elif "pending" in states or (not messages and any(row.state == "pending" for row in rows)):
        status = "queued"
    elif "sending" in states or (not messages and any(row.state == "sending" for row in rows)):
        status = "sending"
    elif states == {"read"}:
        status = "read"
    elif states and states <= {"read", "delivered"}:
        status = "delivered"
    elif "test" in states:
        status = "test"
    elif states and states <= {"sent", "delivered", "read"}:
        status = "sent"
    else:
        status = "not_confirmed"
        logger.error(
            "Unexpected WhatsApp invoice delivery states for invoice %s: %s", invoice.invoice_id, sorted(states)
        )
    confirmed = [row.status_at for row in messages if row.status_at and row.state in {"delivered", "read"}]
    return {
        "status": status,
        "pdf_awaiting_reply": invoice.whatsapp_delivery_pending,
        "confirmed_at": max(confirmed).isoformat() if confirmed and status in {"delivered", "read"} else None,
    }
