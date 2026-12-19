"""Authenticated customer support; email alone never grants ticket access."""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.dependencies import CurrentUserDep, DbDep
from app.api.rate_limit import limiter
from app.models.models import User
from app.models.support_models import SupportTicket, TicketCategory, TicketStatus
from app.services.support_incidents import lock_support_owner, record_incident
from app.services.support_tickets import NO_CONTACT_EMAIL, persist_new_ticket

router = APIRouter()


class CustomerTicketIn(BaseModel):
    subject: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=5000)
    category: TicketCategory = TicketCategory.GENERAL


class IncidentIn(BaseModel):
    location: str = Field(default="/dashboard", max_length=200)
    # Browser exceptions only; API failures are reported by the server, not twice.
    source: str = Field(default="web_error", pattern="^web_error$")


class TicketDetailsIn(BaseModel):
    message: str = Field(min_length=1, max_length=5000)


def customer_ticket(ticket: SupportTicket) -> dict:
    return {
        "id": ticket.id, "reference": f"WEB-{ticket.id}", "subject": ticket.subject,
        "message": ticket.message, "status": ticket.status.value,
        "response": ticket.response, "created_at": ticket.created_at,
    }


@router.get("/tickets")
@limiter.limit("30/minute")
def my_tickets(request: Request, current_user_id: CurrentUserDep, db: DbDep):
    tickets = db.query(SupportTicket).filter(SupportTicket.owner_user_id == current_user_id).order_by(
        SupportTicket.created_at.desc()
    ).limit(50).all()
    return [customer_ticket(ticket) for ticket in tickets]


@router.post("/tickets", status_code=201)
@limiter.limit("5/minute")
def create_ticket(request: Request, payload: CustomerTicketIn, current_user_id: CurrentUserDep, db: DbDep):
    user = db.get(User, current_user_id)
    if not user:
        raise HTTPException(401, "Account unavailable")
    if not payload.subject.strip() or not payload.message.strip():
        raise HTTPException(422, "Subject and message are required")
    lock_support_owner(db, current_user_id)
    # Double taps and transport retries return the already-persisted ticket.
    ticket = db.query(SupportTicket).filter(
        SupportTicket.owner_user_id == current_user_id,
        SupportTicket.subject == payload.subject.strip(),
        SupportTicket.message == payload.message.strip(),
        SupportTicket.created_at >= datetime.now(timezone.utc) - timedelta(minutes=10),
    ).first()
    if not ticket:
        ticket = SupportTicket(
            owner_user_id=current_user_id, name=user.name or "SuoOps customer",
            email=user.email or NO_CONTACT_EMAIL, subject=payload.subject.strip(),
            message=payload.message.strip(), category=payload.category,
        )
        persist_new_ticket(db, ticket, reference_prefix="WEB-")
        db.refresh(ticket)
    return customer_ticket(ticket)


@router.post("/tickets/{ticket_id}/details")
@limiter.limit("5/minute")
def add_details(
    request: Request, ticket_id: int, payload: TicketDetailsIn, current_user_id: CurrentUserDep, db: DbDep,
):
    lock_support_owner(db, current_user_id)
    ticket = db.query(SupportTicket).filter(
        SupportTicket.id == ticket_id, SupportTicket.owner_user_id == current_user_id,
    ).first()
    if not ticket:
        raise HTTPException(404, "Ticket not found")
    message = payload.message.strip()
    if not message:
        raise HTTPException(422, "Details are required")
    addition = f"\n\nCustomer follow-up:\n{message}"
    if not ticket.message.endswith(addition):
        if len(ticket.message) + len(addition) > 20000:
            raise HTTPException(422, "This ticket has reached its detail limit. Contact support with its reference.")
        ticket.message += addition
        ticket.status = TicketStatus.OPEN
        db.commit()
        db.refresh(ticket)
    return customer_ticket(ticket)


@router.post("/incidents")
@limiter.limit("5/minute")
def report_incident(request: Request, payload: IncidentIn, current_user_id: CurrentUserDep, db: DbDep):
    ticket = record_incident(
        db, user_id=current_user_id, source=payload.source, location=payload.location,
    )
    if not ticket:
        raise HTTPException(429, "Automatic reporting unavailable. Contact support with what you were doing.")
    return {"reference": f"WEB-{ticket.id}"}
