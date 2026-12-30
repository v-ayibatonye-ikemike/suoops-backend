"""Stays: owner calendar tools, external calendar sync, and public availability/quotes."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id, require_admin_role
from app.api.rate_limit import limiter
from app.api.routes_auth import get_current_user_id
from app.db.session import get_db
from app.models.inventory_models import Product
from app.models.models import Invoice, StorefrontRequest, User
from app.models.stay_models import StayBlock, StayBooking, StayCalendarSource
from app.services import stay_calendar, stay_pricing, stays

router = APIRouter(prefix="/stays", tags=["stays"])
public_router = APIRouter(prefix="/public/stays", tags=["stays"])

OwnerId = Annotated[int, Depends(get_data_owner_id)]
ViewerId = Annotated[int, Depends(get_current_user_id)]
Db = Annotated[Session, Depends(get_db)]
ADMIN = [Depends(require_admin_role)]
MAX_RANGE_DAYS = 92


def _unit(db: Session, owner_id: int, product_id: int, *, lock: bool = False) -> Product:
    query = db.query(Product).filter(
        Product.id == product_id, Product.user_id == owner_id, Product.fulfilment_type == "stay",
    )
    if lock:
        query = query.populate_existing().with_for_update()
    product = query.one_or_none()
    if product is None:
        raise HTTPException(404, "Unit not found.")
    return product


def _raise(exc: stays.StayError | stay_calendar.CalendarError) -> None:
    status = getattr(exc, "status", 422)
    raise HTTPException(status, str(exc)) from exc


def _source_out(source: StayCalendarSource) -> dict:
    return {
        "id": source.id, "product_id": source.product_id, "label": source.label, "url": source.url,
        "last_synced_at": stays._aware(source.last_synced_at).isoformat() if source.last_synced_at else None,
        "last_error": source.last_error, "event_count": source.event_count or 0,
    }


def _unit_out(db: Session, product: Product) -> dict:
    sources = db.query(StayCalendarSource).filter_by(product_id=product.id).order_by(StayCalendarSource.id).all()
    return {
        "product_id": product.id, "name": product.name, "is_active": product.is_active,
        "nightly_price": str(product.selling_price), "units_available": stays.units_of(product),
        "ical_export_url": stays.ical_url(product), "calendar_sources": [_source_out(s) for s in sources],
    }


# ── Owner: units, calendar, arrivals ──────────────────────────────────────────


@router.get("/units")
def list_units(owner_id: OwnerId, db: Db, response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    products = db.query(Product).filter(
        Product.user_id == owner_id, Product.fulfilment_type == "stay",
    ).order_by(Product.name).all()
    return {"units": [_unit_out(db, p) for p in products]}


def _range(start: dt.date | None, end: dt.date | None) -> tuple[dt.date, dt.date]:
    start = start or stays.lagos_today()
    end = end or start + dt.timedelta(days=31)
    if end <= start or (end - start).days > MAX_RANGE_DAYS:
        raise HTTPException(422, f"Choose an end date after the start, at most {MAX_RANGE_DAYS} days later.")
    return start, end


@router.get("/calendar")
def occupancy_calendar(
    owner_id: OwnerId, viewer_id: ViewerId, db: Db, response: Response,
    start: dt.date | None = Query(None), end: dt.date | None = Query(None),
) -> dict:
    """Bookings (with guest names), blocks and imported events across units for ``[start, end)``."""
    response.headers["Cache-Control"] = "private, no-store"
    from app.services import hotel

    start, end = _range(start, end)
    result = stays.occupancy(db, owner_id, start, end)
    hotel.enrich(db, owner_id, result["bookings"], include_flags=not hotel.is_team_member(db, viewer_id))
    return result


@router.get("/today")
def arrivals_departures(
    owner_id: OwnerId, viewer_id: ViewerId, db: Db, response: Response, date: dt.date | None = Query(None),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    from app.services import hotel

    result = stays.today_moves(db, owner_id, date or stays.lagos_today())
    hotel.enrich(db, owner_id, result["arrivals"] + result["departures"],
                 include_flags=not hotel.is_team_member(db, viewer_id))
    return result


@router.get("/bookings/{booking_id}")
def get_booking(booking_id: int, owner_id: OwnerId, viewer_id: ViewerId, db: Db, response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    booking = _booking(db, owner_id, booking_id)
    request = booking.request
    invoice = request.invoice if request is not None else None
    from app.services import hotel

    return hotel.enrich(db, owner_id, [stays.booking_out(booking, request, invoice, booking.product)],
                        include_flags=not hotel.is_team_member(db, viewer_id))[0]


def _booking(db: Session, owner_id: int, booking_id: int, *, lock: bool = False) -> StayBooking:
    query = db.query(StayBooking).filter(StayBooking.id == booking_id, StayBooking.user_id == owner_id)
    if lock:
        query = query.populate_existing().with_for_update()
    booking = query.one_or_none()
    if booking is None:
        raise HTTPException(404, "Booking not found.")
    return booking


class CautionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Literal["refunded", "partly_refunded", "kept"]
    deducted_amount: Decimal | None = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    reason: str | None = Field(default=None, max_length=300)


@router.post("/bookings/{booking_id}/caution", dependencies=ADMIN)
def settle_caution(booking_id: int, payload: CautionIn, owner_id: OwnerId, db: Db) -> dict:
    """Record the caution fee outcome. Kept or deducted amounts become income; refunds never were."""
    booking = _booking(db, owner_id, booking_id, lock=True)
    try:
        stays.settle_caution(db, booking, payload.status, payload.deducted_amount, payload.reason)
    except stays.StayError as exc:
        db.rollback()
        _raise(exc)
    db.commit()
    request = booking.request
    return stays.booking_out(booking, request, request.invoice if request else None, booking.product)


@router.post("/bookings/{booking_id}/cancel", dependencies=ADMIN)
def cancel_booking(booking_id: int, owner_id: OwnerId, db: Db) -> dict:
    """Release the dates and cancel its unpaid invoices (and an uninvoiced request). Refund payments yourself."""
    booking = _booking(db, owner_id, booking_id, lock=True)
    if booking.status == "cancelled":
        raise HTTPException(409, "This booking is already cancelled.")
    try:
        stays.cancel(db, booking)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    db.commit()
    request = booking.request
    return stays.booking_out(booking, request, request.invoice if request else None, booking.product)


@router.post("/bookings/{booking_id}/resolve-overbooking", dependencies=ADMIN)
def resolve_overbooking(booking_id: int, owner_id: OwnerId, db: Db) -> dict:
    """After freeing the clashing dates, confirm a double-booked stay; the guest then gets the check-in pack."""
    booking = _booking(db, owner_id, booking_id, lock=True)
    try:
        stays.resolve_overbooking(db, booking)
    except stays.StayError as exc:
        db.rollback()
        _raise(exc)
    db.commit()
    try:
        from app.workers.tasks.stay_tasks import send_checkin_pack

        send_checkin_pack.delay(booking.id)
    except Exception:  # noqa: BLE001 - the automation sweep sends it otherwise
        pass
    request = booking.request
    return stays.booking_out(booking, request, request.invoice if request else None, booking.product)


# ── Owner: blocks ─────────────────────────────────────────────────────────────


class BlockIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    start_date: dt.date
    end_date: dt.date
    note: str | None = Field(default=None, max_length=200)
    units: int | None = Field(default=None, ge=1, le=500)

    @model_validator(mode="after")
    def check_range(self) -> BlockIn:
        if self.end_date <= self.start_date:
            raise ValueError("The end date must be after the start date.")
        if (self.end_date - self.start_date).days > 366:
            raise ValueError("Block at most a year at a time.")
        return self


def _block_out(block: StayBlock) -> dict:
    return {
        "id": block.id, "product_id": block.product_id, "start_date": block.start_date.isoformat(),
        "end_date": block.end_date.isoformat(), "note": block.note, "units": block.units,
        "kind": "external" if block.source_id else "blocked", "source_id": block.source_id,
    }


@router.post("/units/{product_id}/blocks", status_code=201, dependencies=ADMIN)
def block_dates(product_id: int, payload: BlockIn, owner_id: OwnerId, db: Db) -> dict:
    """Close nights ``[start_date, end_date)``, e.g. for maintenance. Existing bookings stay."""
    product = _unit(db, owner_id, product_id, lock=True)
    if payload.units and payload.units > stays.units_of(product):
        raise HTTPException(422, f"This unit has only {stays.units_of(product)} available.")
    block = StayBlock(
        user_id=owner_id, product_id=product.id, start_date=payload.start_date, end_date=payload.end_date,
        note=payload.note or None, units=payload.units,
    )
    db.add(block)
    db.commit()
    return _block_out(block)


@router.delete("/blocks/{block_id}", status_code=204, dependencies=ADMIN)
def unblock_dates(block_id: int, owner_id: OwnerId, db: Db) -> Response:
    block = db.query(StayBlock).filter(StayBlock.id == block_id, StayBlock.user_id == owner_id).one_or_none()
    if block is None:
        raise HTTPException(404, "Block not found.")
    if block.source_id is not None:
        raise HTTPException(409, "These dates come from an external calendar. Free them there, or remove the link.")
    db.delete(block)
    db.commit()
    return Response(status_code=204)


# ── Owner: iCal export and imports ────────────────────────────────────────────


@router.post("/units/{product_id}/ical-token", dependencies=ADMIN)
def regenerate_ical_token(product_id: int, owner_id: OwnerId, db: Db) -> dict:
    """Create (or replace) the private export link. The old link stops working immediately."""
    import secrets

    product = _unit(db, owner_id, product_id, lock=True)
    product.stay_ical_token = secrets.token_urlsafe(32)
    db.commit()
    return {"product_id": product.id, "ical_export_url": stays.ical_url(product)}


class SourceIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    url: str = Field(min_length=10, max_length=2000)
    label: str | None = Field(default=None, max_length=60)


@router.get("/units/{product_id}/calendar-sources")
def list_sources(product_id: int, owner_id: OwnerId, db: Db) -> dict:
    product = _unit(db, owner_id, product_id)
    return {"sources": _unit_out(db, product)["calendar_sources"]}


@router.post("/units/{product_id}/calendar-sources", status_code=201, dependencies=ADMIN)
@limiter.limit("20/hour")
def add_source(request: Request, product_id: int, payload: SourceIn, owner_id: OwnerId, db: Db) -> dict:
    """Import an external iCal feed (Airbnb, Booking.com, VRBO...). Synced now, then every 30 minutes."""
    product = _unit(db, owner_id, product_id, lock=True)
    try:
        url = stay_calendar.validate_url(payload.url)
    except stay_calendar.CalendarError as exc:
        _raise(exc)
    existing = db.query(StayCalendarSource).filter_by(product_id=product.id).all()
    if any(s.url == url for s in existing):
        raise HTTPException(409, "This calendar is already linked to this unit.")
    if len(existing) >= stay_calendar.MAX_SOURCES_PER_UNIT:
        raise HTTPException(409, f"A unit can link at most {stay_calendar.MAX_SOURCES_PER_UNIT} calendars.")
    source = StayCalendarSource(user_id=owner_id, product_id=product.id, url=url, label=payload.label or None)
    db.add(source)
    db.commit()
    stay_calendar.sync_source(db, source)
    return _source_out(source)


def _source(db: Session, owner_id: int, source_id: int) -> StayCalendarSource:
    source = db.query(StayCalendarSource).filter(
        StayCalendarSource.id == source_id, StayCalendarSource.user_id == owner_id,
    ).one_or_none()
    if source is None:
        raise HTTPException(404, "Calendar link not found.")
    return source


@router.delete("/calendar-sources/{source_id}", status_code=204, dependencies=ADMIN)
def remove_source(source_id: int, owner_id: OwnerId, db: Db) -> Response:
    source = _source(db, owner_id, source_id)
    db.query(StayBlock).filter(StayBlock.source_id == source.id).delete(synchronize_session=False)
    db.delete(source)
    db.commit()
    return Response(status_code=204)


@router.post("/calendar-sources/{source_id}/sync", dependencies=ADMIN)
@limiter.limit("6/hour")
def sync_now(request: Request, source_id: int, owner_id: OwnerId, db: Db) -> dict:
    source = _source(db, owner_id, source_id)
    ok = stay_calendar.sync_source(db, source)
    return {"synced": ok, **_source_out(source)}


# ── Public ────────────────────────────────────────────────────────────────────


def _public_unit(db: Session, slug: str, product_id: int) -> tuple[User, Product]:
    from app.api.routes_storefront import _listable_product_conditions, _lookup_store

    owner = _lookup_store(db, slug)
    product = db.query(Product).filter(
        Product.id == product_id, Product.user_id == owner.id, Product.fulfilment_type == "stay",
        *_listable_product_conditions(),
    ).one_or_none()
    if product is None:
        raise HTTPException(404, "Unit not found.")
    return owner, product


def public_rules(product: Product) -> dict:
    """Everything a guest may see before booking. Never the address or directions."""
    return {
        "nightly_price": str(stays._discounted(product.selling_price or 0, product)),
        "weekend_price": str(stays._discounted(product.weekend_price, product)) if product.weekend_price else None,
        "units_available": stays.units_of(product), "min_nights": product.min_nights or 1,
        "max_nights": product.max_nights, "max_guests": product.max_guests,
        "check_in_time": product.check_in_time or "14:00", "check_out_time": product.check_out_time or "12:00",
        "cleaning_fee": str(product.cleaning_fee) if product.cleaning_fee else None,
        "caution_fee": str(product.caution_fee) if product.caution_fee else None,
        "house_rules": product.house_rules,
        **stay_pricing.public_terms(product),
    }


@public_router.get("/{slug}/units/{product_id}/calendar")
@limiter.limit("60/minute")
def public_calendar(request: Request, slug: str, product_id: int, db: Db, response: Response) -> dict:
    """Unavailable nights for the next 12 months (dates only, no guest data)."""
    _, product = _public_unit(db, slug, product_id)
    today = stays.lagos_today()
    response.headers["Cache-Control"] = "public, max-age=30"
    return {
        "product_id": product.id, "timezone": "Africa/Lagos", "from": today.isoformat(),
        "to": (today + dt.timedelta(days=stays.CALENDAR_DAYS)).isoformat(),
        "unavailable_dates": [d.isoformat() for d in stays.unavailable_dates(db, product, today)],
        **public_rules(product),
    }


@public_router.get("/{slug}/units/{product_id}/quote")
@limiter.limit("60/minute")
def public_quote(
    request: Request, slug: str, product_id: int, db: Db,
    check_in: dt.date = Query(...), check_out: dt.date = Query(...),
    guests: int = Query(1, ge=1, le=100), units: int = Query(1, ge=1, le=50),
) -> dict:
    """Price a stay and say whether it's free. Send ``total_kobo`` back as ``expected_total_kobo``."""
    _, product = _public_unit(db, slug, product_id)
    try:
        priced = stays.quote(product, check_in, check_out, guests, units)
    except stays.StayError as exc:
        _raise(exc)
    return {**priced.as_dict(), "available": stays.is_available(db, product, check_in, check_out, units)}


@public_router.get("/ical/{token}.ics")
@limiter.limit("30/minute")
def ical_feed(request: Request, token: str, db: Db) -> Response:
    if not 30 <= len(token) <= 64:
        raise HTTPException(404, "Calendar not found.")
    product = db.query(Product).filter(
        Product.stay_ical_token == token, Product.fulfilment_type == "stay",
    ).one_or_none()
    if product is None:
        raise HTTPException(404, "Calendar not found.")
    return Response(
        stay_calendar.export_ics(db, product), media_type="text/calendar; charset=utf-8",
        headers={"Cache-Control": "private, max-age=300", "Content-Disposition": "inline; filename=calendar.ics"},
    )


def booking_out_public(booking: StayBooking, request: StorefrontRequest, invoice: Invoice | None) -> dict:
    """The guest's view on their tracking page; the address appears only once secured."""
    product = booking.product
    state = stays.booking_state(booking, request, invoice)
    overbooked = booking.overbooked_at is not None
    # With an ID check on, the address waits for the host to approve the guest's ID.
    secured = state == "secured" and not overbooked and stays.id_cleared(booking)
    return {
        "unit_name": product.name if product else None, "check_in": booking.check_in.isoformat(),
        "check_out": booking.check_out.isoformat(), "nights": (booking.check_out - booking.check_in).days,
        "guests": booking.guests, "units": booking.units, "state": state,
        # Paid after the hold lapsed and the dates were taken: the host is sorting it out.
        "overbooked": overbooked,
        "hold_expires_at": (
            (stays._aware(booking.held_at) + stays.STAY_HOLD).isoformat() if state == "held" else None
        ),
        "check_in_time": (product.check_in_time if product else None) or "14:00",
        "check_out_time": (product.check_out_time if product else None) or "12:00",
        "house_rules": product.house_rules if product else None,
        "caution_fee": str(booking.caution_fee or 0), "caution_status": booking.caution_status,
        "address": product.stay_address if secured and product else None,
        "directions": product.stay_directions if secured and product else None,
        "id_check": {
            "status": booking.id_status, "note": booking.id_note if booking.id_status == "rejected" else None,
        } if booking.id_status else None,
        "balance": _public_balance(booking, request, invoice, product),
    }


def _public_balance(
    booking: StayBooking, request: StorefrontRequest, invoice: Invoice | None, product: Product | None,
) -> dict | None:
    info = stays.balance_info(booking, request, invoice, product)
    return {k: info[k] for k in ("status", "amount", "due_at")} if info else None
