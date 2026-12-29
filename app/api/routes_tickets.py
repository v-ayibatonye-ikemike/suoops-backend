"""Event tickets: sellers set up events and check attendees in; buyers open their tickets."""

from __future__ import annotations

import csv
import datetime as dt
import io
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id, require_admin_role
from app.api.rate_limit import limiter
from app.api.routes_auth import get_current_user_id
from app.db.session import get_db
from app.models.inventory_models import Product
from app.models.inventory_schemas import StockAdjustmentCreate
from app.models.models import Invoice, User
from app.models.ticket_models import EventTicket, TicketEvent
from app.services import tickets

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tickets", tags=["tickets"])
public_router = APIRouter(prefix="/public/tickets", tags=["tickets"])

OwnerId = Annotated[int, Depends(get_data_owner_id)]
UserId = Annotated[int, Depends(get_current_user_id)]
Db = Annotated[Session, Depends(get_db)]


class EventIn(BaseModel):
    starts_at: dt.datetime
    ends_at: dt.datetime | None = None
    venue: str | None = Field(default=None, max_length=200)
    online_url: str | None = Field(default=None, max_length=500)
    # Remaining seats; sets the product's stock (recorded as a stock adjustment).
    capacity: int | None = Field(default=None, ge=0, le=100_000)

    @field_validator("venue", "online_url")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        return (value or "").strip() or None

    @model_validator(mode="after")
    def _check(self) -> EventIn:
        if self.starts_at.tzinfo is None or (self.ends_at and self.ends_at.tzinfo is None):
            raise ValueError("Send event times with their timezone.")
        if self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("The event must end after it starts.")
        if not (self.venue or self.online_url):
            raise ValueError("Add a venue or an online link.")
        if self.online_url and not self.online_url.lower().startswith("https://"):
            raise ValueError("The online link must start with https://")
        return self


def _event_out(db: Session, event: TicketEvent, product: Product) -> dict:
    from sqlalchemy import func

    sold, checked_in = db.query(
        func.count(EventTicket.id), func.count(EventTicket.checked_in_at),
    ).filter(EventTicket.event_id == event.id).one()
    return {
        "product_id": product.id,
        "name": product.name,
        "price": str(product.selling_price),
        "starts_at": tickets._aware(event.starts_at).isoformat(),
        "ends_at": tickets._aware(event.ends_at).isoformat() if event.ends_at else None,
        "starts_label": tickets.lagos_label(event.starts_at),
        "venue": event.venue,
        "online_url": event.online_url,
        "remaining": product.quantity_in_stock if product.track_stock else None,
        "sale_state": tickets.sale_state(event, product),
        "sold": sold,
        "checked_in": checked_in,
    }


def _owned_product(db: Session, owner_id: int, product_id: int) -> Product:
    product = db.query(Product).filter(Product.id == product_id, Product.user_id == owner_id).one_or_none()
    if product is None:
        raise HTTPException(404, "Product not found")
    return product


def _owned_event(db: Session, owner_id: int, product_id: int) -> tuple[TicketEvent, Product]:
    product = _owned_product(db, owner_id, product_id)
    event = db.query(TicketEvent).filter_by(product_id=product.id, user_id=owner_id).one_or_none()
    if event is None:
        raise HTTPException(404, "This product is not an event ticket")
    return event, product


@router.get("/events")
def list_events(owner_id: OwnerId, db: Db) -> dict:
    rows = (
        db.query(TicketEvent, Product).join(Product, Product.id == TicketEvent.product_id)
        .filter(TicketEvent.user_id == owner_id, Product.user_id == owner_id)
        .order_by(TicketEvent.starts_at.desc()).all()
    )
    return {"items": [_event_out(db, event, product) for event, product in rows]}


@router.get("/events/{product_id}")
def get_event(product_id: int, owner_id: OwnerId, db: Db) -> dict:
    event, product = _owned_event(db, owner_id, product_id)
    return _event_out(db, event, product)


@router.put("/events/{product_id}", dependencies=[Depends(require_admin_role)])
def save_event(product_id: int, payload: EventIn, owner_id: OwnerId, db: Db) -> dict:
    product = _owned_product(db, owner_id, product_id)
    if not product.is_active:
        raise HTTPException(409, "Activate this product before selling tickets for it.")
    event = db.query(TicketEvent).filter_by(product_id=product.id).one_or_none()
    if event is None:
        if payload.starts_at <= dt.datetime.now(dt.UTC):
            raise HTTPException(422, "Choose a start time in the future.")
        event = TicketEvent(user_id=owner_id, product_id=product.id, starts_at=payload.starts_at)
        db.add(event)
    event.starts_at = payload.starts_at.astimezone(dt.UTC)
    event.ends_at = payload.ends_at.astimezone(dt.UTC) if payload.ends_at else None
    event.venue, event.online_url = payload.venue, payload.online_url
    # Tickets need no delivery or booking slot, and stock is the seat count.
    product.fulfilment_type = "digital"
    product.track_stock = True
    db.commit()
    if payload.capacity is not None and payload.capacity != product.quantity_in_stock:
        from app.services.inventory import build_inventory_service

        build_inventory_service(db, owner_id).adjust_stock(StockAdjustmentCreate(
            product_id=product.id, quantity=payload.capacity - product.quantity_in_stock,
            reason="Event capacity",
        ))
        db.commit()
        db.refresh(product)
    return _event_out(db, event, product)


@router.delete("/events/{product_id}", status_code=204, dependencies=[Depends(require_admin_role)])
def remove_event(product_id: int, owner_id: OwnerId, db: Db) -> Response:
    event, _ = _owned_event(db, owner_id, product_id)
    if db.query(EventTicket.id).filter_by(event_id=event.id).first():
        raise HTTPException(409, "Tickets were already issued for this event. Deactivate the product instead.")
    db.delete(event)
    db.commit()
    return Response(status_code=204)


@router.get("/events/{product_id}/attendees")
def list_attendees(product_id: int, owner_id: OwnerId, db: Db) -> dict:
    event, product = _owned_event(db, owner_id, product_id)
    tickets.sync_event(db, event)
    return {"event": _event_out(db, event, product), "items": tickets.attendees(db, event)}


def _csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    # Stop spreadsheet apps from running buyer-supplied names as formulas, even
    # behind leading whitespace or newlines (which spreadsheets skip).
    risky = text[:1] in ("\t", "\r") or text.lstrip()[:1] in ("=", "+", "-", "@")
    return f"'{text}" if risky else text


@router.get("/events/{product_id}/attendees.csv")
def attendees_csv(product_id: int, owner_id: OwnerId, db: Db) -> Response:
    event, product = _owned_event(db, owner_id, product_id)
    tickets.sync_event(db, event)
    out = io.StringIO()
    writer = csv.writer(out)
    columns = ["code", "holder_name", "phone", "email", "invoice_id", "status", "issued_at", "checked_in_at"]
    writer.writerow(columns)
    for row in tickets.attendees(db, event):
        writer.writerow([_csv_cell(row[c]) for c in columns])
    return Response(
        out.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="attendees-{product.id}.csv"'},
    )


class CheckInIn(BaseModel):
    code: str = Field(min_length=1, max_length=300)


@router.post("/events/{product_id}/check-in")
@limiter.limit("120/minute")
def check_in(
    request: Request, product_id: int, payload: CheckInIn, owner_id: OwnerId, user_id: UserId, db: Db,
) -> dict:
    event, _ = _owned_event(db, owner_id, product_id)
    return tickets.check_in(db, owner_id, user_id, event, payload.code)


@router.post("/events/{product_id}/check-in/undo")
@limiter.limit("60/minute")
def undo_check_in(request: Request, product_id: int, payload: CheckInIn, owner_id: OwnerId, db: Db) -> dict:
    event, _ = _owned_event(db, owner_id, product_id)
    return tickets.undo_check_in(db, owner_id, event, payload.code)


# ── Public ────────────────────────────────────────────────────────────────────


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"


@public_router.get("/invoice/{invoice_id}", dependencies=[Depends(_no_store)])
@limiter.limit("30/minute")
def invoice_tickets(request: Request, invoice_id: str, db: Db) -> dict:
    """Ticket links for a paid invoice. The invoice ID is the buyer's private payment link."""
    invoice = db.query(Invoice).filter(Invoice.invoice_id == invoice_id.upper()[:40]).one_or_none()
    if invoice is None or invoice.status != "paid":
        return {"items": []}
    return {"items": [
        {"code": t.code, "display_code": tickets.display_code(t.code), "event_name": t.event.product.name,
         "starts_label": tickets.lagos_label(t.event.starts_at), "seq": t.seq}
        for t in tickets.tickets_for_invoice(db, invoice)
    ]}


@public_router.get("/{code}", dependencies=[Depends(_no_store)])
@limiter.limit("30/minute")
def public_ticket(request: Request, code: str, db: Db) -> dict:
    """A buyer's ticket. Shows only the holder's first name — no contact details."""
    normalized = tickets.normalize_code(code)
    ticket = db.query(EventTicket).filter_by(code=normalized).one_or_none() if normalized else None
    if ticket is None:
        raise HTTPException(404, "Ticket not found")
    event = ticket.event
    owner = db.get(User, ticket.user_id)
    status = tickets.ticket_status(db, ticket)
    from app.api.routes_storefront import _qr_data_url

    return {
        "code": ticket.code,
        "display_code": tickets.display_code(ticket.code),
        "status": status,
        "checked_in_at": tickets._iso(ticket.checked_in_at),
        "holder_first_name": tickets.first_name(ticket.holder_name),
        "seq": ticket.seq,
        "event_name": event.product.name,
        "starts_at": tickets._iso(event.starts_at),
        "ends_at": tickets._iso(event.ends_at),
        "starts_label": tickets.lagos_label(event.starts_at),
        "venue": event.venue,
        # The online link is for ticket holders only; hidden once the ticket is void.
        "online_url": event.online_url if status != "void" else None,
        "organiser": (owner.business_name or owner.name) if owner else None,
        "store_slug": owner.storefront_slug if owner and owner.storefront_enabled else None,
        "qr_png": _qr_data_url(tickets.ticket_url(ticket.code)) if status != "void" else None,
    }
