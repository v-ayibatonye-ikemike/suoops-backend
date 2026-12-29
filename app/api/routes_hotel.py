"""Hotel & shortlet operations: rooms, housekeeping, front desk, guest ID checks,
the guest register, guest flags, price rules and the nightly report.

Roles: the whole team can see the room board and housekeeping and move room statuses
(housekeeping staff are team members). Front-desk actions that change bookings, money or
personal data (check-in/out, walk-in, extend, register, flags, ID review, settings) are
for the owner and team admins only. The guest register and ID files are never on a public page.
"""

from __future__ import annotations

import datetime as dt
import logging
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id, require_admin_role
from app.api.rate_limit import limiter
from app.api.routes_auth import get_current_user_id
from app.api.routes_stays import _booking, _raise, _unit
from app.db.session import get_db
from app.models.hotel_models import StayGuestFlag, StayGuestRegister, StayHousekeepingTask, StayRoom, StayUnitSettings
from app.models.models import StorefrontRequest, User
from app.models.stay_models import StayBooking
from app.services import hotel, stay_pricing, stays

router = APIRouter(prefix="/stays", tags=["stays-hotel"])
public_router = APIRouter(prefix="/public/stays", tags=["stays-hotel"])

OwnerId = Annotated[int, Depends(get_data_owner_id)]
UserId = Annotated[int, Depends(get_current_user_id)]
AdminId = Annotated[int, Depends(require_admin_role)]
Db = Annotated[Session, Depends(get_db)]
PRIVATE = "private, no-store"


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = PRIVATE
    response.headers["X-Content-Type-Options"] = "nosniff"


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except stays.StayError as exc:
        _raise(exc)


def _booking_full(db: Session, owner_id: int, booking: StayBooking) -> dict:
    request = booking.request
    invoice = request.invoice if request is not None else None
    return hotel.enrich(db, owner_id, [stays.booking_out(booking, request, invoice, booking.product)])[0]


def _room(db: Session, owner_id: int, room_id: int) -> StayRoom:
    room = db.query(StayRoom).filter(StayRoom.id == room_id, StayRoom.user_id == owner_id).one_or_none()
    if room is None or not room.is_active:
        raise HTTPException(404, "Room not found.")
    return room


# ── Unit settings: price rules, long-stay discounts, deposit, ID check ────────


class PriceRuleIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    label: str | None = Field(default=None, max_length=60)
    start_date: dt.date
    end_date: dt.date
    nightly_price: Decimal = Field(gt=0, le=100_000_000, decimal_places=2)
    weekend_price: Decimal | None = Field(default=None, gt=0, le=100_000_000, decimal_places=2)


class DiscountIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_nights: int = Field(ge=2, le=365)
    percent: int = Field(ge=1, le=90)


class UnitSettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    price_rules: list[PriceRuleIn] = Field(default_factory=list, max_length=stay_pricing.MAX_RULES)
    long_stay_discounts: list[DiscountIn] = Field(default_factory=list, max_length=stay_pricing.MAX_DISCOUNT_TIERS)
    deposit_percent: int | None = Field(default=None, ge=10, le=90)
    balance_due_hours: int = Field(default=stay_pricing.DEFAULT_BALANCE_HOURS, ge=0, le=336)
    require_guest_id: bool = False


def _settings_out(product, settings: StayUnitSettings | None) -> dict:
    return {
        "product_id": product.id, "price_rules": list(getattr(settings, "price_rules", None) or []),
        "long_stay_discounts": list(getattr(settings, "long_stay_discounts", None) or []),
        "deposit_percent": stay_pricing.deposit_percent(settings),
        "balance_due_hours": stay_pricing.balance_due_hours(settings),
        "require_guest_id": stay_pricing.requires_guest_id(settings),
    }


@router.get("/units/{product_id}/settings")
def get_unit_settings(product_id: int, owner_id: OwnerId, db: Db, response: Response) -> dict:
    response.headers["Cache-Control"] = PRIVATE
    product = _unit(db, owner_id, product_id)
    return _settings_out(product, stay_pricing.unit_settings(product))


@router.put("/units/{product_id}/settings")
def put_unit_settings(product_id: int, payload: UnitSettingsIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    product = _unit(db, owner_id, product_id, lock=True)
    try:
        rules = stay_pricing.validate_rules([r.model_dump() for r in payload.price_rules])
        tiers = stay_pricing.validate_discounts([t.model_dump() for t in payload.long_stay_discounts])
    except stay_pricing.PricingError as exc:
        raise HTTPException(422, str(exc)) from exc
    settings = db.query(StayUnitSettings).filter_by(product_id=product.id).one_or_none()
    if settings is None:
        settings = StayUnitSettings(user_id=owner_id, product_id=product.id)
        db.add(settings)
    settings.price_rules, settings.long_stay_discounts = rules, tiers
    settings.deposit_percent, settings.balance_due_hours = payload.deposit_percent, payload.balance_due_hours
    settings.require_guest_id = payload.require_guest_id
    db.commit()
    db.refresh(product)
    return _settings_out(product, settings)


# ── Rooms & housekeeping ──────────────────────────────────────────────────────


class RoomsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    names: list[Annotated[str, Field(min_length=1, max_length=20)]] = Field(min_length=1, max_length=200)


class RoomPatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=20)
    sort_order: int | None = Field(default=None, ge=0, le=10_000)


class RoomStatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Literal["dirty", "cleaning", "clean", "ready", "out_of_order"]
    reason: str | None = Field(default=None, max_length=200)
    start: dt.date | None = None
    until: dt.date | None = None
    cancel_out_of_order: bool = False


@router.get("/rooms")
def room_board(owner_id: OwnerId, db: Db, response: Response, date: dt.date | None = Query(None)) -> dict:
    response.headers["Cache-Control"] = PRIVATE
    return hotel.room_board(db, owner_id, date or stays.lagos_today())


@router.post("/units/{product_id}/rooms", status_code=201)
def add_rooms(product_id: int, payload: RoomsIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    product = _unit(db, owner_id, product_id, lock=True)
    rooms = _run(hotel.add_rooms, db, product, payload.names)
    db.commit()
    return {"rooms": [hotel.room_out(r) for r in rooms]}


@router.patch("/rooms/{room_id}")
def rename_room(room_id: int, payload: RoomPatchIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    room = _room(db, owner_id, room_id)
    if payload.name and payload.name.lower() != room.name.lower():
        clash = db.query(StayRoom.id).filter(
            StayRoom.product_id == room.product_id, StayRoom.id != room.id,
        ).filter(StayRoom.name.ilike(payload.name)).first()
        if clash:
            raise HTTPException(409, "Another room in this unit has that name.")
    if payload.name:
        room.name = payload.name
    if payload.sort_order is not None:
        room.sort_order = payload.sort_order
    db.commit()
    return hotel.room_out(room)


@router.delete("/rooms/{room_id}", status_code=204)
def delete_room(room_id: int, owner_id: OwnerId, admin_id: AdminId, db: Db) -> Response:
    room = _room(db, owner_id, room_id)
    if hotel.room_bookings(db, [room.id], stays.lagos_today(), stays.lagos_today() + dt.timedelta(days=400)).get(
        room.id,
    ):
        raise HTTPException(409, "A guest is booked in this room. Move them to another room first.")
    hotel.remove_room(db, room)
    db.commit()
    return Response(status_code=204)


@router.patch("/rooms/{room_id}/status")
def update_room_status(room_id: int, payload: RoomStatusIn, owner_id: OwnerId, user_id: UserId, db: Db) -> dict:
    """Any team member (housekeeping) can move a room's status."""
    room = _room(db, owner_id, room_id)
    warnings = _run(
        hotel.set_room_status, db, room, payload.status, user_id, reason=payload.reason,
        start=payload.start, until=payload.until, cancel_out_of_order=payload.cancel_out_of_order,
    )
    db.commit()
    return {"room": hotel.room_out(room), "warnings": warnings}


@router.get("/housekeeping")
def list_housekeeping(owner_id: OwnerId, db: Db, response: Response, include_done: bool = False) -> dict:
    response.headers["Cache-Control"] = PRIVATE
    return {"tasks": hotel.housekeeping(db, owner_id, include_done=include_done)}


@router.post("/housekeeping/{task_id}/done")
def finish_housekeeping(task_id: int, owner_id: OwnerId, user_id: UserId, db: Db) -> dict:
    task = db.query(StayHousekeepingTask).filter(
        StayHousekeepingTask.id == task_id, StayHousekeepingTask.user_id == owner_id,
    ).one_or_none()
    if task is None:
        raise HTTPException(404, "Task not found.")
    hotel.finish_task(db, task, user_id)
    db.commit()
    return {"ok": True}


# ── Front desk ────────────────────────────────────────────────────────────────


class AssignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_ids: list[int] = Field(max_length=50)
    override: bool = False


class CheckInIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_ids: list[int] | None = Field(default=None, max_length=50)
    override: bool = False


class ExtendIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_out: dt.date
    unit_price: Decimal | None = Field(default=None, gt=0, le=100_000_000, decimal_places=2)


class WalkInIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    product_id: int = Field(gt=0)
    customer_name: str = Field(min_length=1, max_length=100)
    customer_phone: str | None = Field(default=None, max_length=24)
    customer_email: EmailStr | None = None
    check_out: dt.date
    guests: int = Field(default=1, ge=1, le=500)
    units: int = Field(default=1, ge=1, le=50)
    unit_price: Decimal | None = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    room_ids: list[int] | None = Field(default=None, max_length=50)
    override: bool = False
    notes: str | None = Field(default=None, max_length=500)
    # How the guest paid at the desk; None sends them the invoice to pay (transfer or pay link).
    paid_via: Literal["cash", "transfer", "pos"] | None = None

    @model_validator(mode="after")
    def need_contact(self) -> WalkInIn:
        if not (self.customer_phone or self.customer_email):
            raise ValueError("Enter the guest's phone number or email.")
        return self


@router.get("/front-desk")
def front_desk(
    owner_id: OwnerId, user_id: UserId, db: Db, response: Response, date: dt.date | None = Query(None),
) -> dict:
    response.headers["Cache-Control"] = PRIVATE
    return hotel.front_desk(db, owner_id, date or stays.lagos_today(),
                            include_flags=not hotel.is_team_member(db, user_id))


@router.post("/bookings/{booking_id}/rooms")
def assign_rooms(booking_id: int, payload: AssignIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    booking = _booking(db, owner_id, booking_id)
    if booking.checked_out_at is not None or booking.status != "active":
        raise HTTPException(409, "This booking is closed.")
    warnings = _run(hotel.assign_rooms, db, owner_id, booking, payload.room_ids, admin_id, override=payload.override)
    db.commit()
    return {**_booking_full(db, owner_id, booking), "warnings": warnings}


@router.post("/bookings/{booking_id}/check-in")
def check_in(booking_id: int, payload: CheckInIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    booking = _booking(db, owner_id, booking_id, lock=True)
    warnings = _run(hotel.check_in, db, owner_id, booking, admin_id, room_ids=payload.room_ids,
                    override=payload.override)
    return {**_booking_full(db, owner_id, booking), "warnings": warnings}


class CheckOutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Leaving early: free the unused nights and take them off the stay's unpaid invoices.
    release_unused_nights: bool = False


@router.post("/bookings/{booking_id}/check-out")
def check_out(
    booking_id: int, owner_id: OwnerId, admin_id: AdminId, db: Db, payload: CheckOutIn | None = None,
) -> dict:
    from app.core.exceptions import InvoiceBalanceExhaustedError

    booking = _booking(db, owner_id, booking_id, lock=True)
    release = bool(payload and payload.release_unused_nights)
    try:
        early = _run(hotel.check_out, db, owner_id, booking, admin_id, release_unused=release)
    except InvoiceBalanceExhaustedError as exc:
        raise HTTPException(402, "Top up your invoice balance to reissue the stay invoice.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    booking = db.get(StayBooking, booking_id)
    return {**_booking_full(db, owner_id, booking), "early_checkout": early}


@router.post("/bookings/{booking_id}/extend")
def extend(booking_id: int, payload: ExtendIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    from app.core.exceptions import InvoiceBalanceExhaustedError
    from app.utils.feature_gate import check_invoice_limit

    owner = db.get(User, owner_id)
    booking = _booking(db, owner_id, booking_id, lock=True)
    check_invoice_limit(db, owner_id)
    try:
        invoice = hotel.extend_stay(db, owner, booking, payload.check_out, payload.unit_price, admin_id)
    except stays.StayError as exc:
        _raise(exc)
    except InvoiceBalanceExhaustedError as exc:
        raise HTTPException(402, "Top up your invoice balance to bill the extra nights.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    booking = db.get(StayBooking, booking_id)
    return {**_booking_full(db, owner_id, booking), "extra_invoice_id": invoice.invoice_id,
            "extra_amount": str(invoice.amount)}


class BalanceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: Decimal | None = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    waive: bool = False

    @model_validator(mode="after")
    def _one(self) -> BalanceIn:
        if self.waive == (self.amount is not None):
            raise ValueError("Send a new amount or waive: true.")
        return self


@router.post("/bookings/{booking_id}/balance")
def change_balance(booking_id: int, payload: BalanceIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    """Edit (reissue) or waive the balance invoice of a deposit stay."""
    from app.core.exceptions import InvoiceBalanceExhaustedError
    from app.utils.feature_gate import check_invoice_limit

    owner = db.get(User, owner_id)
    booking = _booking(db, owner_id, booking_id, lock=True)
    if not payload.waive:
        check_invoice_limit(db, owner_id)
    try:
        invoice = hotel.change_balance(db, owner, booking, amount=payload.amount, waive=payload.waive,
                                       user_id=admin_id)
    except stays.StayError as exc:
        _raise(exc)
    except InvoiceBalanceExhaustedError as exc:
        raise HTTPException(402, "Top up your invoice balance to send the new balance invoice.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    booking = db.get(StayBooking, booking_id)
    return {**_booking_full(db, owner_id, booking), "balance_invoice_id": invoice.invoice_id if invoice else None}


@router.post("/front-desk/walk-in", status_code=201)
def walk_in(payload: WalkInIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    """Book a guest standing at the desk from today and check them straight in.

    The stay is always billed on an invoice sent to the guest: marked paid when they paid at the
    desk (cash / transfer / POS), otherwise left for them to pay by transfer or pay link."""
    from app.api.routes_order_ops import LoggedItem, LogOrderIn, log_order

    product = _unit(db, owner_id, payload.product_id)
    today = stays.lagos_today()
    if payload.check_out <= today:
        raise HTTPException(422, "Choose a check-out date after today.")
    rooms = []
    if payload.room_ids:
        rooms = db.query(StayRoom).filter(
            StayRoom.id.in_(payload.room_ids), StayRoom.user_id == owner_id, StayRoom.product_id == product.id,
            StayRoom.is_active.is_(True),
        ).all()
        if len(rooms) != len(set(payload.room_ids)) or len(rooms) > payload.units:
            raise HTTPException(422, "Choose free rooms from this unit (one per unit booked).")
        now = stays.utcnow()
        problems = [p for r in rooms if (p := hotel._room_problem(db, r, today, payload.check_out, None, now))]
        if problems:
            raise HTTPException(409, problems[0])
        not_ready = [r.name for r in rooms if hotel.effective_status(r, today) != "ready"]
        if not_ready and not payload.override:
            raise HTTPException(412, f"Room {', '.join(not_ready)} isn't ready yet. Assign anyway?")
    unit_price = payload.unit_price
    if unit_price is None:
        priced = _run(stays.quote, product, today, payload.check_out, payload.guests, payload.units,
                      enforce_rules=False)
        unit_price = priced.nights_total
    try:
        order = LogOrderIn(
            customer_name=payload.customer_name, customer_phone=payload.customer_phone,
            customer_email=payload.customer_email,
            items=[LoggedItem(product_id=product.id, quantity=payload.units, unit_price=unit_price)],
            check_in=today, check_out=payload.check_out, guests=payload.guests,
            confirmed=payload.paid_via is not None, paid_via=payload.paid_via,
            notes=payload.notes or "Walk-in guest",
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc).splitlines()[-1]) from exc
    created = log_order(order, owner_id, db)
    booking = db.query(StayBooking).filter(
        StayBooking.request_id == created["id"], StayBooking.user_id == owner_id,
    ).one_or_none()
    if booking is None:
        raise HTTPException(409, "The walk-in couldn't be booked. Try again.")
    warnings = list(created.get("warnings") or [])
    if booking.checked_in_at is None:
        warnings += _run(hotel.check_in, db, owner_id, booking, admin_id,
                         room_ids=[r.id for r in rooms] or None, override=True)
    return {**_booking_full(db, owner_id, booking), "request_id": created["id"], "warnings": warnings}


# ── Guest ID check (shortlets) ────────────────────────────────────────────────


class IdReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    approve: bool
    note: str | None = Field(default=None, max_length=300)


def _queue_pack(booking_id: int) -> None:
    try:
        from app.workers.tasks.stay_tasks import send_checkin_pack

        send_checkin_pack.delay(booking_id)
    except Exception:  # noqa: BLE001 - the automation sweep sends it otherwise
        logging.getLogger(__name__).warning("Could not queue check-in pack for stay booking %s", booking_id)


@router.get("/bookings/{booking_id}/guest-id")
def view_guest_id(booking_id: int, owner_id: OwnerId, admin_id: AdminId, db: Db) -> Response:
    booking = _booking(db, owner_id, booking_id)
    data = hotel.get_private(booking.id_file_key) if booking.id_file_key else None
    if not data:
        raise HTTPException(404, "No ID uploaded.")
    response = Response(content=data, media_type=booking.id_file_type or "application/octet-stream")
    _private(response)
    response.headers["Content-Disposition"] = "inline"
    return response


@router.post("/bookings/{booking_id}/guest-id/review")
def review_guest_id(booking_id: int, payload: IdReviewIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    booking = _booking(db, owner_id, booking_id, lock=True)
    _run(hotel.review_guest_id, db, booking, payload.approve, payload.note)
    from app.services.stay_automation import notify_guest

    owner = db.get(User, owner_id)
    if payload.approve:
        _queue_pack(booking.id)
    else:
        notify_guest(
            booking.request, owner,
            f"We couldn't accept the ID you uploaded: {booking.id_note} Please upload it again on your booking page.",
            "Please upload your ID again on your booking page.",
        )
    return _booking_full(db, owner_id, booking)


@public_router.post("/bookings/{token}/guest-id")
@limiter.limit("10/hour")
def upload_guest_id(request: Request, token: str, db: Db, file: Annotated[UploadFile, File()]) -> dict:
    """Guest: upload an ID from the tracking page. Only the booking's own token works."""
    from app.services.stay_automation import notify_host

    if not 20 <= len(token) <= 64:
        raise HTTPException(404, "Booking not found.")
    row = db.query(StorefrontRequest).filter(StorefrontRequest.tracking_token == token).one_or_none()
    booking = stays.booking_for_request(db, row.id) if row is not None else None
    if booking is None or booking.status != "active":
        raise HTTPException(404, "Booking not found.")
    if booking.id_status not in ("required", "rejected", "submitted"):
        raise HTTPException(409, "This booking doesn't need an ID upload.")
    content = file.file.read(hotel.MAX_ID_FILE + 1)
    try:
        ext = hotel.check_id_file(content, file.content_type)
    except stays.StayError as exc:
        _raise(exc)
    content_type = "image/jpeg" if file.content_type == "image/jpg" else file.content_type
    key = hotel.private_key("stay-guest-ids", booking.user_id, booking.id, ext)
    hotel.put_private(content, key, content_type)
    old = _run(hotel.record_guest_id, db, booking, key, content_type)
    if old and old != key:
        hotel.delete_private(old)
    from app.core.config import settings

    notify_host(
        db.get(User, booking.user_id), "Guest ID to check",
        f"{row.customer_name or 'A guest'} uploaded their ID for {booking.product.name} "
        f"({stays.date_label(booking.check_in, booking.check_out)}). Approve it to send the check-in details:\n"
        f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/stays/bookings/{booking.id}",
    )
    return {"id_check": {"status": booking.id_status, "note": None}}


# ── Guest flags ───────────────────────────────────────────────────────────────


class FlagIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: Literal["late_checkout", "damage", "noise", "unpaid", "other"]
    note: str | None = Field(default=None, max_length=500)


@router.post("/bookings/{booking_id}/flags", status_code=201)
def flag_guest(booking_id: int, payload: FlagIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    booking = _booking(db, owner_id, booking_id)
    flag = _run(hotel.add_flag, db, owner_id, booking, payload.reason, payload.note, admin_id)
    return hotel.flag_out(flag)


@router.get("/flags")
def list_flags(owner_id: OwnerId, admin_id: AdminId, db: Db, response: Response) -> dict:
    response.headers["Cache-Control"] = PRIVATE
    flags = db.query(StayGuestFlag).filter(StayGuestFlag.user_id == owner_id).order_by(
        StayGuestFlag.created_at.desc(),
    ).limit(500).all()
    return {"flags": [hotel.flag_out(f) for f in flags]}


@router.delete("/flags/{flag_id}", status_code=204)
def delete_flag(flag_id: int, owner_id: OwnerId, admin_id: AdminId, db: Db) -> Response:
    deleted = db.query(StayGuestFlag).filter(StayGuestFlag.id == flag_id, StayGuestFlag.user_id == owner_id).delete()
    if not deleted:
        raise HTTPException(404, "Flag not found.")
    db.commit()
    return Response(status_code=204)


# ── Guest register (owner and team admins only) ───────────────────────────────


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    booking_id: int | None = Field(default=None, gt=0)
    room_id: int | None = Field(default=None, gt=0)
    full_name: str = Field(min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=24)
    id_type: Literal["nin", "passport", "drivers_licence", "voters_card", "other"]
    id_number: str | None = Field(default=None, max_length=40)
    nationality: str | None = Field(default=None, max_length=60)
    arriving_from: str | None = Field(default=None, max_length=120)
    next_destination: str | None = Field(default=None, max_length=120)
    guests_count: int = Field(default=1, ge=1, le=50)
    arrival_date: dt.date
    departure_date: dt.date | None = None
    signature_name: str | None = Field(default=None, max_length=120)
    consent: bool

    @model_validator(mode="after")
    def check(self) -> RegisterIn:
        if not self.consent:
            raise ValueError("The guest must agree to the data notice before you save their details.")
        if self.departure_date is not None and self.departure_date < self.arrival_date:
            raise ValueError("Departure can't be before arrival.")
        return self


class PurgeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    older_than_months: int = Field(ge=1, le=120)


def _entry(db: Session, owner_id: int, entry_id: int) -> StayGuestRegister:
    entry = db.query(StayGuestRegister).filter(
        StayGuestRegister.id == entry_id, StayGuestRegister.user_id == owner_id,
    ).one_or_none()
    if entry is None:
        raise HTTPException(404, "Register entry not found.")
    return entry


@router.get("/register")
def list_register(
    owner_id: OwnerId, admin_id: AdminId, db: Db, response: Response,
    start: dt.date | None = Query(None), end: dt.date | None = Query(None),
    q: str | None = Query(None, max_length=60),
) -> dict:
    _private(response)
    query = db.query(StayGuestRegister).filter(StayGuestRegister.user_id == owner_id)
    if start:
        query = query.filter(StayGuestRegister.arrival_date >= start)
    if end:
        query = query.filter(StayGuestRegister.arrival_date < end)
    if q:
        query = query.filter(StayGuestRegister.full_name.ilike(f"%{q.replace('%', '').replace('_', '')}%"))
    entries = query.order_by(StayGuestRegister.arrival_date.desc(), StayGuestRegister.id.desc()).limit(300).all()
    return {"entries": [hotel.register_out(e) for e in entries]}


@router.post("/register", status_code=201)
def create_register(payload: RegisterIn, owner_id: OwnerId, admin_id: AdminId, db: Db, response: Response) -> dict:
    from app.core.encryption import encrypt_value

    _private(response)
    product_id = None
    if payload.booking_id is not None:
        product_id = _booking(db, owner_id, payload.booking_id).product_id
    if payload.room_id is not None:
        _room(db, owner_id, payload.room_id)
    entry = StayGuestRegister(
        user_id=owner_id, booking_id=payload.booking_id, product_id=product_id, room_id=payload.room_id,
        full_name=payload.full_name, phone=payload.phone, id_type=payload.id_type,
        id_number_enc=encrypt_value(payload.id_number) if payload.id_number else None,
        nationality=payload.nationality, arriving_from=payload.arriving_from,
        next_destination=payload.next_destination, guests_count=payload.guests_count,
        arrival_date=payload.arrival_date, departure_date=payload.departure_date,
        signature_name=payload.signature_name, consent_at=stays.utcnow(), created_by=admin_id,
    )
    db.add(entry)
    db.commit()
    return hotel.register_out(entry, full=True)


@router.get("/register/{entry_id}")
def get_register(entry_id: int, owner_id: OwnerId, admin_id: AdminId, db: Db, response: Response) -> dict:
    _private(response)
    return hotel.register_out(_entry(db, owner_id, entry_id), full=True)


@router.post("/register/{entry_id}/photo")
def upload_register_photo(
    entry_id: int, owner_id: OwnerId, admin_id: AdminId, db: Db, file: Annotated[UploadFile, File()],
) -> dict:
    entry = _entry(db, owner_id, entry_id)
    content = file.file.read(hotel.MAX_ID_FILE + 1)
    ext = _run(hotel.check_id_file, content, file.content_type, allow_pdf=False)
    content_type = "image/jpeg" if file.content_type == "image/jpg" else file.content_type
    key = hotel.private_key("stay-register", owner_id, entry.id, ext)
    hotel.put_private(content, key, content_type)
    old, entry.id_photo_key, entry.id_photo_type = entry.id_photo_key, key, content_type
    db.commit()
    hotel.delete_private(old)
    return hotel.register_out(entry, full=True)


@router.get("/register/{entry_id}/photo")
def view_register_photo(entry_id: int, owner_id: OwnerId, admin_id: AdminId, db: Db) -> Response:
    entry = _entry(db, owner_id, entry_id)
    data = hotel.get_private(entry.id_photo_key) if entry.id_photo_key else None
    if not data:
        raise HTTPException(404, "No ID photo.")
    response = Response(content=data, media_type=entry.id_photo_type or "application/octet-stream")
    _private(response)
    return response


@router.delete("/register/{entry_id}", status_code=204)
def delete_register(entry_id: int, owner_id: OwnerId, admin_id: AdminId, db: Db) -> Response:
    entry = _entry(db, owner_id, entry_id)
    key = entry.id_photo_key
    db.delete(entry)
    db.commit()
    hotel.delete_private(key)
    return Response(status_code=204)


@router.post("/register/purge")
def purge_register(payload: PurgeIn, owner_id: OwnerId, admin_id: AdminId, db: Db) -> dict:
    return hotel.purge_register(db, owner_id, payload.older_than_months)


# ── Nightly report ────────────────────────────────────────────────────────────


@router.get("/reports/nightly")
def nightly_report(
    owner_id: OwnerId, admin_id: AdminId, db: Db, response: Response, date: dt.date | None = Query(None),
) -> dict:
    response.headers["Cache-Control"] = PRIVATE
    return hotel.nightly_report(db, owner_id, date or stays.lagos_today())
