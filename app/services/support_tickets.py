"""Persist new support tickets before attempting their creation emails."""

import logging
from email.mime.text import MIMEText

from email_validator import EmailNotValidError, validate_email
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.support_models import SupportTicket
from app.utils.smtp import email_api_enabled, email_is_configured, get_smtp_config, send_email_message

logger = logging.getLogger(__name__)

NO_CONTACT_EMAIL = "noreply@suoops.com"


def persist_new_ticket(
    db: Session, ticket: SupportTicket, *, reference_prefix: str, automated: bool = False,
) -> int:
    db.add(ticket)
    db.flush()
    ticket_id = ticket.id
    name, email = ticket.name, ticket.email
    category, subject = ticket.category.value, " ".join(ticket.subject.splitlines())
    message = None if automated else ticket.message
    db.commit()

    # Do not hold the transaction's deduplication lock during email I/O, or
    # report an email failure as a failed ticket after the commit succeeds.
    try:
        if not email_is_configured():
            logger.warning("Creation emails not sent for ticket #%d: email transport is not configured", ticket_id)
            return ticket_id
        from_email = (settings.FROM_EMAIL or NO_CONTACT_EMAIL) if email_api_enabled() else get_smtp_config()[4]
        _notify(ticket_id, f"{reference_prefix}{ticket_id}", from_email, name, email, category, subject, message)
    except Exception:
        logger.warning("Could not prepare creation emails for ticket #%d", ticket_id)
    return ticket_id


def _notify(
    ticket_id: int, reference: str, from_email: str, name: str, email: str, category: str,
    subject: str, message: str | None,
) -> None:
    requester = _valid_email(email)
    if requester and requester.casefold() == NO_CONTACT_EMAIL:
        requester = None
    support_recipient = _valid_email(settings.SUPPORT_EMAIL)
    summary = f"Category: {category}\nSubject: {subject}"
    alert = (
        f"A new SuoOps support ticket ({reference}) was created.\n\n"
        f"From: {name}\nEmail: {requester or 'Unavailable'}\n{summary}\n\n"
    )
    if message is not None:
        alert += f"Message:\n{message}\n\n"
    alert += f"View in the admin dashboard: https://support.suoops.com/admin/tickets/{ticket_id}\n"
    if support_recipient:
        _send_creation_email(
            ticket_id, "support alert", from_email, support_recipient,
            f"[Ticket {reference}] [{category.upper()}] {subject}", alert, reply_to=requester,
        )
    else:
        logger.warning("Support alert not sent for ticket #%d: invalid SUPPORT_EMAIL", ticket_id)

    if requester:
        if message is None:
            title = "We opened a support ticket"
            body = "We opened a support ticket after an issue on our side. Our support team will look into it."
        else:
            title = "We received your message"
            body = "Thank you for contacting SuoOps Support. Our team will look into your request."
        body = f"Hello {name},\n\n{body}\n\nYour ticket reference: {reference}\n"
        if message is not None:
            body += f"\n{summary}\n\nYour message:\n{message}\n"
        body += "\nThe SuoOps Support Team\n\nFor help, visit https://support.suoops.com\n"
        _send_creation_email(
            ticket_id, "customer confirmation", from_email, requester, f"[Ticket {reference}] {title}", body
        )


def _valid_email(email: str) -> str | None:
    try:
        return validate_email(email.strip(), check_deliverability=False).normalized
    except EmailNotValidError:
        return None


def _send_creation_email(
    ticket_id: int, purpose: str, from_email: str, to_email: str, subject: str, body: str,
    *, reply_to: str | None = None,
) -> None:
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["From"] = from_email
        msg["To"] = to_email
        msg["Subject"] = subject
        if reply_to:
            msg["Reply-To"] = reply_to
        if not send_email_message(msg):
            logger.warning("Failed to send %s for ticket #%d", purpose, ticket_id)
    except Exception:
        logger.warning("Could not confirm %s delivery for ticket #%d", purpose, ticket_id)
