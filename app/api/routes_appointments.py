"""Appointment actions for time-slot bookings.

Customers act through their private tracking token (``/public/orders/{token}/...``): confirm,
pick a new free slot within the seller's policy, cancel, or stop rebooking nudges. The token
only ever reaches its own booking. Sellers can move any of their bookings from the dashboard.
"""

from __future__ import annotations

from datetime import date as date_type
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id
from app.api.rate_limit import limiter
from app.db.session import get_db
from app.models import models
from app.services import appointments, booking_slots
from app.services import storefront_orders as orders

router = APIRouter()
public_router = APIRouter()


class RescheduleIn(BaseModel):
    starts_at: datetime


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _by_token(db: Session, token: str, *, lock: bool = False) -> models.StorefrontRequest:
    if not 20 <= len(token) <= 64:
        raise HTTPException(404, "Booking not found.")
    query = db.query(models.StorefrontRequest).filter_by(tracking_token=token)
    row = (query.with_for_update() if lock else query).one_or_none()
    if row is None or not appointments.is_booking(row):
        raise HTTPException(404, "Booking not found.")
    return row


def _invoice(db: Session, row: models.StorefrontRequest) -> models.Invoice | None:
    return db.get(models.Invoice, row.invoice_id) if row.invoice_id else None


def _out(row: models.StorefrontRequest, invoice: models.Invoice | None, owner: models.User) -> dict:
    return {
        "needed_by": appointments._aware(row.needed_by).isoformat(),
        "appointment": appointments.customer_view(row, invoice, owner, _now()),
    }


def _fail(exc: appointments.AppointmentError):
    raise HTTPException(exc.status_code, exc.message) from exc


def _tell_seller(background_tasks: BackgroundTasks, business, subject: str, message: str) -> None:
    from app.core.config import settings

    link = f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/storefront/orders"
    background_tasks.add_task(
        orders.notify_seller,
        business.email,
        business.phone if business.phone_verified else None,
        subject,
        f"{message}\n\n{link}",
    )


def _slots(db: Session, owner: models.User, row: models.StorefrontRequest, day: date_type) -> dict:
    return {
        "date": day.isoformat(),
        "timezone": "Africa/Lagos",
        "slots": booking_slots.free_slots(db, owner, day, row.duration_minutes, exclude_id=row.id),
    }


@public_router.post("/orders/{token}/appointment/confirm")
@limiter.limit("20/hour")
def confirm_appointment(
    request: Request,
    token: str,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    row = _by_token(db, token, lock=True)
    invoice = _invoice(db, row)
    try:
        appointments.confirm(row, invoice, _now())
    except appointments.AppointmentError as exc:
        _fail(exc)
    db.commit()
    return _out(row, invoice, db.get(models.User, row.user_id))


@public_router.get("/orders/{token}/appointment/slots")
@limiter.limit("120/minute")
def appointment_slots(
    request: Request,
    token: str,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    date: date_type = Query(...),
) -> dict:
    """Free start times for moving this booking (its own time counts as free)."""
    response.headers["Cache-Control"] = "private, no-store"
    row = _by_token(db, token)
    owner = db.get(models.User, row.user_id)
    view = appointments.customer_view(row, _invoice(db, row), owner, _now())
    if not view["can_reschedule"]:
        raise HTTPException(409, view["reschedule_blocked_reason"])
    return _slots(db, owner, row, date)


@public_router.post("/orders/{token}/appointment/reschedule")
@limiter.limit("10/hour")
def reschedule_appointment(
    request: Request,
    token: str,
    payload: RescheduleIn,
    response: Response,
    background_tasks: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    found = _by_token(db, token)
    # The business row lock (also taken by new bookings) stops two people taking the last place.
    owner = appointments.lock_owner(db, found.user_id)
    row = _by_token(db, token, lock=True)
    invoice = _invoice(db, row)
    try:
        old = appointments.reschedule(db, row, invoice, owner, payload.starts_at, _now(), by_seller=False)
    except appointments.AppointmentError as exc:
        _fail(exc)
    seller_text, customer_text = appointments.reschedule_messages(row, owner, old, by_seller=False)
    contact, business = appointments.snapshot(row, owner)
    db.commit()
    _tell_seller(background_tasks, business, "A booking was moved", seller_text)
    background_tasks.add_task(appointments.notify_customer, contact, business, customer_text, customer_text)
    return _out(row, invoice, owner)


@public_router.post("/orders/{token}/appointment/cancel")
@limiter.limit("10/hour")
def cancel_appointment(
    request: Request,
    token: str,
    response: Response,
    background_tasks: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    row = _by_token(db, token, lock=True)
    invoice = _invoice(db, row)
    owner = db.get(models.User, row.user_id)
    try:
        appointments.cancel(row, invoice, _now())
    except appointments.AppointmentError as exc:
        _fail(exc)
    seller_text, customer_text = appointments.cancel_messages(row, invoice, owner)
    contact, business = appointments.snapshot(row, owner)
    db.commit()
    _tell_seller(background_tasks, business, "A booking was cancelled", seller_text)
    background_tasks.add_task(appointments.notify_customer, contact, business, customer_text, customer_text)
    return _out(row, invoice, owner)


@public_router.post("/orders/{token}/rebook-opt-out")
@limiter.limit("20/hour")
def rebook_opt_out(request: Request, token: str, response: Response, db: Annotated[Session, Depends(get_db)]) -> dict:
    """Stop "time to rebook?" messages from this business for this customer."""
    response.headers["Cache-Control"] = "private, no-store"
    row = _by_token(db, token, lock=True)
    appointments.opt_out_of_rebooking(db, row)
    db.commit()
    return {"rebook_opt_out": True}


def _owned(db: Session, request_id: int, owner_id: int, *, lock: bool = False) -> models.StorefrontRequest:
    query = db.query(models.StorefrontRequest).filter_by(id=request_id, user_id=owner_id)
    row = (query.with_for_update() if lock else query).one_or_none()
    if row is None or not appointments.is_booking(row):
        raise HTTPException(404, "Booking not found.")
    return row


@router.get("/storefront/requests/{request_id}/slots")
def seller_booking_slots(
    request_id: int,
    response: Response,
    data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
    date: date_type = Query(...),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    row = _owned(db, request_id, data_owner_id)
    return _slots(db, db.get(models.User, data_owner_id), row, date)


@router.post("/storefront/requests/{request_id}/reschedule")
def seller_reschedule(
    request_id: int,
    payload: RescheduleIn,
    background_tasks: BackgroundTasks,
    data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """The business moves a booking (e.g. after a call). The customer is told and asked to confirm."""
    _owned(db, request_id, data_owner_id)
    owner = appointments.lock_owner(db, data_owner_id)
    row = _owned(db, request_id, data_owner_id, lock=True)
    invoice = _invoice(db, row)
    try:
        old = appointments.reschedule(db, row, invoice, owner, payload.starts_at, _now(), by_seller=True)
    except appointments.AppointmentError as exc:
        _fail(exc)
    _seller_text, customer_text = appointments.reschedule_messages(row, owner, old, by_seller=True)
    contact, business = appointments.snapshot(row, owner)
    db.commit()
    background_tasks.add_task(appointments.notify_customer, contact, business, customer_text, customer_text)
    return {
        "id": row.id,
        "needed_by": appointments._aware(row.needed_by).isoformat(),
        "appointment": appointments.seller_view(row, invoice),
    }


@router.post("/storefront/requests/{request_id}/no-show")
def seller_mark_no_show(
    request_id: int, background_tasks: BackgroundTasks,
    data_owner_id: Annotated[int, Depends(get_data_owner_id)], db: Annotated[Session, Depends(get_db)],
) -> dict:
    """The customer didn't turn up. The invoice stays; any deposit follows the seller's policy."""
    row = _owned(db, request_id, data_owner_id, lock=True)
    invoice = _invoice(db, row)
    owner = db.get(models.User, data_owner_id)
    try:
        appointments.mark_no_show(row, invoice, _now())
    except appointments.AppointmentError as exc:
        _fail(exc)
    seller_text, customer_text = appointments.no_show_messages(row, invoice, owner)
    contact, business = appointments.snapshot(row, owner)
    db.commit()
    background_tasks.add_task(appointments.notify_customer, contact, business, customer_text, customer_text)
    return {"id": row.id, "message": seller_text, "appointment": appointments.seller_view(row, invoice)}
