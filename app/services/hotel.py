"""Hotel and shortlet operations: rooms, housekeeping, front desk, guest ID checks,
the guest register, guest flags and the nightly report.

Rooms are optional. A unit type with ``units_available`` N may name up to N rooms.
Availability stays unit-count based (``stays.taken_nights``); an out-of-order room
takes one unit off sale for its nights. A room is never given to two bookings that
share a night, and assignment runs under the unit's row lock.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import re
import secrets
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.hotel_models import (
    StayBookingRoom,
    StayGuestFlag,
    StayGuestRegister,
    StayHousekeepingTask,
    StayNightlyReport,
    StayRoom,
)
from app.models.inventory_models import Product
from app.models.models import Invoice, StorefrontRequest, User
from app.models.stay_models import StayBooking
from app.services import stays
from app.services.stays import StayError

logger = logging.getLogger(__name__)

STATUS_ORDER = {"ready": 0, "clean": 1, "cleaning": 2, "dirty": 3}
STATUS_LABELS = {
    "dirty": "Dirty", "cleaning": "Cleaning", "clean": "Clean", "ready": "Inspected / ready",
    "out_of_order": "Out of order",
}
FLAG_REASONS = ("late_checkout", "damage", "noise", "unpaid", "other")
ID_TYPES = ("nin", "passport", "drivers_licence", "voters_card", "other")
ID_FILE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "application/pdf": "pdf"}
MAX_ID_FILE = 5 * 1024 * 1024
MAX_ROOMS_PER_UNIT = 200


# ── Small helpers ─────────────────────────────────────────────────────────────


def phone_digits(phone: str | None) -> str | None:
    """Last 10 digits, so 0803…, 234803… and +234 803… all match."""
    digits = re.sub(r"\D", "", phone or "")
    return digits[-10:] if len(digits) >= 7 else None


def _email(value: str | None) -> str | None:
    value = (value or "").strip().lower()
    return value or None


def _iso(value: dt.datetime | None) -> str | None:
    return stays._aware(value).isoformat() if value else None


def _holding(booking: StayBooking, now: dt.datetime | None = None) -> bool:
    request = booking.request
    invoice = request.invoice if request is not None else None
    return booking.status == "active" and stays.booking_state(booking, request, invoice, now) in stays.HOLDING_STATES


# ── Private file storage (guest IDs, register photos) ─────────────────────────


def check_id_file(content: bytes, content_type: str | None, *, allow_pdf: bool = True) -> str:
    """Validate an ID image/PDF; return its extension. Raises ``StayError``."""
    from app.utils.file_validation import validate_file_magic_bytes

    content_type = "image/jpeg" if content_type == "image/jpg" else content_type
    allowed = ID_FILE_TYPES if allow_pdf else {k: v for k, v in ID_FILE_TYPES.items() if k != "application/pdf"}
    if content_type not in allowed:
        raise StayError("Upload a photo (JPG, PNG or WEBP)" + (" or a PDF." if allow_pdf else "."), 400)
    if not content:
        raise StayError("The file is empty.", 400)
    if len(content) > MAX_ID_FILE:
        raise StayError("The file is bigger than 5MB. Take a smaller photo and try again.", 400)
    if not validate_file_magic_bytes(content, content_type):
        raise StayError("That file doesn't look like the type it says it is.", 400)
    return allowed[content_type]


def put_private(content: bytes, key: str, content_type: str) -> None:
    from app.storage.s3_client import s3_client

    s3_client.upload_bytes(content, key, content_type=content_type)


def get_private(key: str) -> bytes | None:
    from app.storage.s3_client import s3_client

    return s3_client.download_bytes(key)


def delete_private(key: str | None) -> None:
    if not key:
        return
    from app.storage.s3_client import s3_client

    try:
        if s3_client._client is not None:
            s3_client._client.delete_object(Bucket=s3_client.bucket, Key=key)
            return
        root = os.path.realpath(s3_client._filesystem_root or Path("storage") / s3_client.bucket)
        path = os.path.realpath(os.path.join(root, key))
        if path.startswith(root + os.sep) and os.path.isfile(path):
            os.remove(path)
    except Exception:  # noqa: BLE001 - a leftover private file is logged, not fatal
        logger.exception("Could not delete private stay file %s", key)


def private_key(folder: str, owner_id: int, ref: int, ext: str) -> str:
    return f"{folder}/{owner_id}/{ref}-{secrets.token_hex(8)}.{ext}"


# ── Rooms ─────────────────────────────────────────────────────────────────────


def rooms_of(db: Session, product_ids: list[int], *, active_only: bool = True) -> list[StayRoom]:
    if not product_ids:
        return []
    query = db.query(StayRoom).filter(StayRoom.product_id.in_(product_ids))
    if active_only:
        query = query.filter(StayRoom.is_active.is_(True))
    return query.order_by(StayRoom.product_id, StayRoom.sort_order, StayRoom.name).all()


def add_rooms(db: Session, product: Product, names: list[str]) -> list[StayRoom]:
    names = [n.strip() for n in names if n and n.strip()]
    if not names:
        raise StayError("Add at least one room name or number.")
    if len({n.lower() for n in names}) != len(names):
        raise StayError("Each room needs a different name.")
    existing = rooms_of(db, [product.id], active_only=False)
    by_name = {r.name.lower(): r for r in existing}
    active = [r for r in existing if r.is_active]
    revived = [by_name[n.lower()] for n in names if n.lower() in by_name and not by_name[n.lower()].is_active]
    if any(n.lower() in by_name and by_name[n.lower()].is_active for n in names):
        raise StayError("A room with that name already exists in this unit.")
    if len(active) + len(names) > min(stays.units_of(product), MAX_ROOMS_PER_UNIT):
        raise StayError(
            f"{product.name} has {stays.units_of(product)} unit(s) for sale, so it can have at most that many rooms. "
            "Raise 'units available' first.",
        )
    order = max((r.sort_order for r in existing), default=0)
    added = []
    for name in names:
        if len(name) > 20:
            raise StayError("Keep room names to 20 characters (e.g. 101 or Ocean View).")
        room = by_name.get(name.lower())
        if room is not None and room in revived:
            room.is_active = True
        else:
            order += 1
            room = StayRoom(user_id=product.user_id, product_id=product.id, name=name, sort_order=order, status="ready")
            db.add(room)
        added.append(room)
    db.flush()
    return added


def room_out_of_order_on(room: StayRoom, start: dt.date, end: dt.date) -> bool:
    """The out-of-order period (``from`` inclusive, ``until`` exclusive) touches ``[start, end)``."""
    return bool(
        room.out_of_order_from is not None
        and room.out_of_order_from < end and (room.out_of_order_until is None or room.out_of_order_until > start)
    )


def effective_status(room: StayRoom, day: dt.date) -> str:
    """What the room is on ``day``: out of order only during its period. A planned period
    leaves the housekeeping status alone; a room whose period has ended needs a check first."""
    if room_out_of_order_on(room, day, day + dt.timedelta(days=1)):
        return "out_of_order"
    return "dirty" if room.status == "out_of_order" else room.status


def room_bookings(
    db: Session, room_ids: list[int], start: dt.date, end: dt.date, *, exclude_booking_id: int | None = None,
    now: dt.datetime | None = None,
) -> dict[int, list[StayBooking]]:
    """Live bookings (holding, not checked out) that hold each room on any night of ``[start, end)``."""
    if not room_ids:
        return {}
    query = (
        db.query(StayBookingRoom.room_id, StayBooking)
        .join(StayBooking, StayBooking.id == StayBookingRoom.booking_id)
        .filter(
            StayBookingRoom.room_id.in_(room_ids), StayBooking.status == "active",
            StayBooking.checked_out_at.is_(None), StayBooking.check_in < end, StayBooking.check_out > start,
        )
    )
    if exclude_booking_id is not None:
        query = query.filter(StayBooking.id != exclude_booking_id)
    out: dict[int, list[StayBooking]] = defaultdict(list)
    for room_id, booking in query.all():
        if _holding(booking, now):
            out[room_id].append(booking)
    return out


def assigned_rooms(db: Session, booking_ids: list[int]) -> dict[int, list[StayRoom]]:
    if not booking_ids:
        return {}
    out: dict[int, list[StayRoom]] = defaultdict(list)
    rows = (
        db.query(StayBookingRoom.booking_id, StayRoom)
        .join(StayRoom, StayRoom.id == StayBookingRoom.room_id)
        .filter(StayBookingRoom.booking_id.in_(booking_ids))
        .order_by(StayRoom.sort_order, StayRoom.name)
        .all()
    )
    for booking_id, room in rows:
        out[booking_id].append(room)
    return out


def _room_problem(
    db: Session, room: StayRoom, start: dt.date, end: dt.date, booking_id: int | None, now: dt.datetime,
) -> str | None:
    if not room.is_active:
        return f"Room {room.name} has been removed."
    if room_out_of_order_on(room, start, end):
        return f"Room {room.name} is out of order on these nights."
    if room_bookings(db, [room.id], start, end, exclude_booking_id=booking_id, now=now).get(room.id):
        return f"Room {room.name} is already given to another guest on these nights."
    return None


def assign_rooms(
    db: Session, owner_id: int, booking: StayBooking, room_ids: list[int], user_id: int | None, *,
    override: bool = False, now: dt.datetime | None = None,
) -> list[str]:
    """Put a booking in specific rooms (replacing its current rooms). Flushes, doesn't commit.

    Never double-assigns: runs under the unit's row lock and re-checks every room.
    A room that isn't ready on/after arrival day needs ``override`` (HTTP 412 otherwise).
    """
    now = now or stays.utcnow()
    if stays.lock_product(db, owner_id, booking.product_id) is None:
        raise StayError("Unit not found.", 404)
    room_ids = list(dict.fromkeys(room_ids))
    if len(room_ids) > (booking.units or 1):
        raise StayError(f"This booking is for {booking.units} unit(s); choose at most that many rooms.")
    rooms = db.query(StayRoom).filter(
        StayRoom.id.in_(room_ids), StayRoom.user_id == owner_id, StayRoom.product_id == booking.product_id,
    ).all() if room_ids else []
    if len(rooms) != len(room_ids):
        raise StayError("Choose rooms from this booking's unit.", 404)
    for room in rooms:
        problem = _room_problem(db, room, booking.check_in, booking.check_out, booking.id, now)
        if problem:
            raise StayError(problem, 409)
    warnings = []
    today = stays.lagos_today(now)
    not_ready = [r for r in rooms if effective_status(r, today) != "ready"]
    if not_ready and booking.check_in <= today:
        names = ", ".join(f"{r.name} ({STATUS_LABELS[effective_status(r, today)].lower()})" for r in not_ready)
        if not override:
            raise StayError(f"Room {names} isn't ready yet. Assign anyway?", 412)
        warnings.append(f"Room {names} wasn't ready when assigned.")
    keep = set(room_ids)
    for link in list(booking.rooms):
        if link.room_id not in keep:
            booking.rooms.remove(link)
    have = {link.room_id for link in booking.rooms}
    for room_id in room_ids:
        if room_id not in have:
            booking.rooms.append(
                StayBookingRoom(user_id=owner_id, room_id=room_id, assigned_at=now, assigned_by=user_id),
            )
    db.flush()
    return warnings


def auto_assign(db: Session, owner_id: int, booking: StayBooking, user_id: int | None,
                now: dt.datetime | None = None) -> list[StayRoom]:
    """Fill the booking's missing rooms with free ones, best-prepared first. Flushes."""
    now = now or stays.utcnow()
    if stays.lock_product(db, owner_id, booking.product_id) is None:
        return []
    have = {link.room_id for link in booking.rooms}
    need = (booking.units or 1) - len(have)
    if need <= 0:
        return []
    candidates = [r for r in rooms_of(db, [booking.product_id]) if r.id not in have]
    busy = room_bookings(db, [r.id for r in candidates], booking.check_in, booking.check_out,
                         exclude_booking_id=booking.id, now=now)
    free = [
        r for r in candidates
        if not busy.get(r.id) and not room_out_of_order_on(r, booking.check_in, booking.check_out)
    ]
    today = stays.lagos_today(now)
    free.sort(key=lambda r: (STATUS_ORDER.get(effective_status(r, today), 9), r.sort_order, r.name))
    chosen = free[:need]
    for room in chosen:
        booking.rooms.append(StayBookingRoom(user_id=owner_id, room_id=room.id, assigned_at=now, assigned_by=user_id))
    db.flush()
    return chosen


def set_room_status(
    db: Session, room: StayRoom, status: str, user_id: int | None, *, reason: str | None = None,
    start: dt.date | None = None, until: dt.date | None = None, now: dt.datetime | None = None,
    cancel_out_of_order: bool = False,
) -> list[str]:
    """Move a room along dirty → cleaning → clean → ready, or take it out of order. Flushes.

    Out of order is a date period. A period starting later is only planned: the room keeps
    its housekeeping status (and stays bookable) until then. Updating the housekeeping status
    keeps a planned period unless ``cancel_out_of_order``; a current period ends."""
    now = now or stays.utcnow()
    if status not in STATUS_LABELS:
        raise StayError("Unknown room status.")
    warnings: list[str] = []
    if status == "out_of_order":
        reason = (reason or "").strip()
        if not reason:
            raise StayError("Say why the room is out of order (e.g. AC broken).")
        start = start or stays.lagos_today(now)
        if until is not None and until <= start:
            raise StayError("The 'back in service' date must be after the start date.")
        if stays.lock_product(db, room.user_id, room.product_id) is None:
            raise StayError("Unit not found.", 404)
        room.out_of_order_reason, room.out_of_order_from, room.out_of_order_until = reason[:200], start, until
        horizon = until or start + dt.timedelta(days=stays.MAX_AHEAD_DAYS)
        for booking in room_bookings(db, [room.id], start, horizon, now=now).get(room.id, []):
            warnings.append(
                f"A guest is booked in room {room.name} ({stays.date_label(booking.check_in, booking.check_out)}). "
                "Move them to another room.",
            )
        product = db.get(Product, room.product_id)
        if start <= stays.lagos_today(now):
            room.status = status
        db.flush()
        taken = stays.taken_nights(db, [room.product_id], start, horizon, now)[room.product_id]
        over = sorted(night for night, count in taken.items() if count > stays.units_of(product))
        if over:
            warnings.append(
                f"{product.name} is now overbooked on {stays.long_date(over[0])}"
                + (f" and {len(over) - 1} more night(s)" if len(over) > 1 else "")
                + ". Existing bookings are kept; move a guest or fix the room sooner.",
            )
    else:
        today = stays.lagos_today(now)
        planned = room.out_of_order_from is not None and room.out_of_order_from > today
        room.status = status
        if cancel_out_of_order or not planned:
            room.out_of_order_reason = room.out_of_order_from = room.out_of_order_until = None
        if status in ("clean", "ready"):
            db.query(StayHousekeepingTask).filter(
                StayHousekeepingTask.room_id == room.id, StayHousekeepingTask.status == "open",
            ).update({"status": "done", "done_at": now, "done_by": user_id}, synchronize_session=False)
    room.status_updated_at, room.status_updated_by = now, user_id
    db.flush()
    return warnings


def room_out(room: StayRoom, occupant: dict | None = None, day: dt.date | None = None) -> dict:
    status = effective_status(room, day or stays.lagos_today())
    return {
        "id": room.id, "product_id": room.product_id, "name": room.name, "status": status,
        "status_label": STATUS_LABELS.get(status, status), "sort_order": room.sort_order,
        "out_of_order_planned": bool(room.out_of_order_from and room.out_of_order_from > (day or stays.lagos_today())),
        "out_of_order_reason": room.out_of_order_reason,
        "out_of_order_from": room.out_of_order_from.isoformat() if room.out_of_order_from else None,
        "out_of_order_until": room.out_of_order_until.isoformat() if room.out_of_order_until else None,
        "status_updated_at": _iso(room.status_updated_at), "occupant": occupant,
    }


def room_board(db: Session, owner_id: int, day: dt.date, now: dt.datetime | None = None) -> dict:
    products = db.query(Product).filter(
        Product.user_id == owner_id, Product.fulfilment_type == "stay", Product.is_active.is_(True),
    ).order_by(Product.name).all()
    rooms = rooms_of(db, [p.id for p in products])
    held = room_bookings(db, [r.id for r in rooms], day, day + dt.timedelta(days=1), now=now)
    names = _guest_names(db, [b.request_id for bs in held.values() for b in bs if b.request_id])
    board = []
    for room in rooms:
        guest = next(iter(held.get(room.id, [])), None)
        occupant = {
            "booking_id": guest.id, "guest_name": names.get(guest.request_id) or "Guest",
            "check_out": guest.check_out.isoformat(), "checked_in": guest.checked_in_at is not None,
        } if guest is not None else None
        board.append(room_out(room, occupant, day))
    return {
        "date": day.isoformat(),
        "units": [{"product_id": p.id, "name": p.name, "units_available": stays.units_of(p)} for p in products],
        "rooms": board, "counts": dict(Counter(r["status"] for r in board)),
    }


def _guest_names(db: Session, request_ids: list[int]) -> dict[int, str]:
    if not request_ids:
        return {}
    return dict(db.query(StorefrontRequest.id, StorefrontRequest.customer_name).filter(
        StorefrontRequest.id.in_(request_ids),
    ).all())


def remove_room(db: Session, room: StayRoom) -> None:
    """Soft-delete a room that has history; otherwise delete it."""
    has_history = db.query(StayBookingRoom.id).filter(StayBookingRoom.room_id == room.id).first() is not None
    if has_history:
        room.is_active = False
    else:
        db.delete(room)
    db.flush()


# ── Housekeeping ──────────────────────────────────────────────────────────────


def ensure_cleaning_task(db: Session, booking: StayBooking, now: dt.datetime | None = None) -> bool:
    """Create the booking's cleaning task once and mark its rooms dirty. Commits."""
    now = now or stays.utcnow()
    if db.query(StayHousekeepingTask.id).filter(StayHousekeepingTask.booking_id == booking.id).first():
        return False
    rooms = [link.room for link in booking.rooms]
    try:
        with db.begin_nested():
            db.add(StayHousekeepingTask(
                user_id=booking.user_id, product_id=booking.product_id,
                room_id=rooms[0].id if rooms else None, booking_id=booking.id, status="open", created_at=now,
            ))
            today = stays.lagos_today(now)
            for room in rooms:
                if effective_status(room, today) != "out_of_order":
                    room.status, room.status_updated_at = "dirty", now
    except IntegrityError:
        db.rollback()
        return False
    db.commit()
    return True


def housekeeping(db: Session, owner_id: int, *, include_done: bool = False) -> list[dict]:
    query = db.query(StayHousekeepingTask, Product.name, StayRoom.name).join(
        Product, Product.id == StayHousekeepingTask.product_id,
    ).outerjoin(StayRoom, StayRoom.id == StayHousekeepingTask.room_id).filter(
        StayHousekeepingTask.user_id == owner_id,
    )
    if not include_done:
        query = query.filter(StayHousekeepingTask.status == "open")
    rows = query.order_by(StayHousekeepingTask.created_at.desc()).limit(200).all()
    return [
        {
            "id": task.id, "product_id": task.product_id, "unit_name": unit, "room_id": task.room_id,
            "room_name": room, "booking_id": task.booking_id, "status": task.status,
            "created_at": _iso(task.created_at), "done_at": _iso(task.done_at),
        }
        for task, unit, room in rows
    ]


def finish_task(db: Session, task: StayHousekeepingTask, user_id: int | None, now: dt.datetime | None = None) -> None:
    now = now or stays.utcnow()
    task.status, task.done_at, task.done_by = "done", now, user_id
    room_ids = {task.room_id} if task.room_id else set()
    if task.booking_id:
        room_ids |= {rid for (rid,) in db.query(StayBookingRoom.room_id).filter(
            StayBookingRoom.booking_id == task.booking_id)}
    for room in db.query(StayRoom).filter(StayRoom.id.in_(room_ids)).all() if room_ids else []:
        if effective_status(room, stays.lagos_today(now)) in ("dirty", "cleaning"):
            room.status, room.status_updated_at, room.status_updated_by = "clean", now, user_id
    db.flush()


# ── Front desk ────────────────────────────────────────────────────────────────


PAYMENT_METHODS = ("cash", "transfer", "pos")


def can_invoice_unpaid(owner: User) -> bool:
    """An unpaid invoice must tell the guest where to pay."""
    return bool(owner.online_payments_active or (owner.bank_name and owner.account_number))


def invoice_booking(
    db: Session, owner: User, booking: StayBooking, user_id: int | None, *, paid_via: str | None = None,
    notify: bool = True,
) -> Invoice:
    """Every stay sale goes through a SuoOps invoice. Commits.

    Creates the booking's invoice through the normal order-request path when it has none
    (re-checking the dates and recording the caution fee), and when the host says the guest
    already paid, marks it paid (cash / transfer / POS). Paying the invoice is what secures
    the booking and sends the check-in pack.
    """
    from app.services import stay_automation
    from app.services.invoice_service import build_invoice_service
    from app.utils.feature_gate import check_invoice_limit

    request = booking.request
    if request is None:
        raise StayError("This booking has no order to invoice.", 409)
    if paid_via is not None and paid_via not in PAYMENT_METHODS:
        raise StayError("Choose cash, transfer or POS.")
    svc = build_invoice_service(db)
    invoice = request.invoice
    if invoice is not None and invoice.status == "cancelled":
        raise StayError("This booking's invoice was cancelled.", 409)
    created = invoice is None
    if paid_via is not None and owner.online_payments_active and (invoice is None or invoice.status != "paid"):
        raise StayError(
            "Online payments are on, so the guest pays through the invoice link and it confirms itself. "
            "Send the invoice instead of recording a payment.", 409,
        )
    if invoice is None:
        if request.status != "pending":
            raise StayError("This booking's order was declined.", 409)
        if paid_via is None and not can_invoice_unpaid(owner):
            raise StayError(
                "Add your bank details in Settings so the guest knows where to pay, or record the payment.", 400,
            )
        check_invoice_limit(db, owner.id)
        lines = [
            {"description": line["description"], "quantity": int(line.get("quantity") or 1),
             "unit_price": Decimal(str(line["unit_price"])), "product_id": line.get("product_id")}
            for line in (request.lines or [])
        ]
        total = sum((line["unit_price"] * line["quantity"] for line in lines), Decimal("0"))
        try:
            invoice = svc.create_invoice(
                owner.id,
                {
                    "invoice_type": "revenue", "currency": "NGN", "storefront_request_id": request.id,
                    "amount": total, "lines": lines, "customer_name": request.customer_name or "Guest",
                    "customer_phone": request.customer_phone, "customer_email": request.customer_email,
                    "payment_method": paid_via,
                },
                async_pdf=False, created_by_user_id=user_id or owner.id,
            )
        except ValueError as exc:
            db.rollback()
            raise StayError(str(exc), 409) from exc
    if created and notify:
        # The guest always receives the invoice (lines, PDF, bank details or pay link), paid or not.
        stay_automation.send_invoice(db, invoice)
    if paid_via is not None and invoice.status != "paid":
        invoice = db.get(Invoice, invoice.id)
        invoice.payment_method = paid_via
        db.flush()
        try:
            invoice = svc.update_status(owner.id, invoice.invoice_id, "paid", updated_by_user_id=user_id or owner.id)
        except ValueError as exc:
            db.rollback()
            raise StayError(str(exc), 409) from exc
    return invoice


def check_in(
    db: Session, owner_id: int, booking: StayBooking, user_id: int | None, *, room_ids: list[int] | None = None,
    override: bool = False, now: dt.datetime | None = None,
) -> list[str]:
    now = now or stays.utcnow()
    today = stays.lagos_today(now)
    if booking.checked_in_at is not None:
        raise StayError("This guest is already checked in.", 409)
    if not _holding(booking, now) or booking.overbooked_at is not None:
        raise StayError("Only a live booking can be checked in.", 409)
    if not booking.check_in <= today < booking.check_out:
        raise StayError(f"Check-in is for {stays.long_date(booking.check_in)}.", 409)
    warnings: list[str] = []
    if room_ids:
        warnings += assign_rooms(db, owner_id, booking, room_ids, user_id, override=override, now=now)
    elif rooms_of(db, [booking.product_id]):
        chosen = auto_assign(db, owner_id, booking, user_id, now)
        not_ready = [r.name for r in chosen if effective_status(r, today) != "ready"]
        if not_ready:
            warnings.append(f"Room {', '.join(not_ready)} isn't marked ready yet.")
        if len(booking.rooms) < (booking.units or 1):
            warnings.append("No free room to assign. Pick one on the room board.")
    request = booking.request
    if request is None or request.invoice is None:
        # No stay without an invoice: bill it now and send it (the rooms chosen above commit with it).
        booking_id = booking.id
        invoice_booking(db, db.get(User, owner_id), booking, user_id)
        booking = db.get(StayBooking, booking_id)
        warnings.append("An invoice was created and sent to the guest. It's confirmed once they pay.")
    if booking.secured_at is None:
        booking.secured_at = now
        if booking.caution_fee and not booking.caution_status:
            booking.caution_status = "held"
    if booking.id_status in ("required", "submitted", "rejected"):
        warnings.append("The guest's ID hasn't been approved yet.")
    booking.checked_in_at = now
    db.commit()
    return warnings


def unused_nights(booking: StayBooking, today: dt.date) -> tuple[dt.date, int, Decimal]:
    """Leaving early: (new check-out, unused nights, their share of the nights total).

    A guest who leaves on arrival day still used that night. The amount is a share of what
    was actually charged for the nights (so overrides and long-stay discounts carry through).
    """
    cut = max(today, booking.check_in + dt.timedelta(days=1))
    if cut >= booking.check_out:
        return booking.check_out, 0, Decimal("0")
    nightly = booking.nightly or []
    weights = {n["date"]: Decimal(str(n.get("price") or 0)) for n in nightly}
    total_weight = sum(weights.values(), Decimal("0"))
    unused = [d for d in stays.nights_of(cut, booking.check_out)]
    nights_total = Decimal(booking.nights_total or 0)
    if total_weight > 0:
        share = sum((weights.get(d.isoformat(), Decimal("0")) for d in unused), Decimal("0")) / total_weight
    else:
        share = Decimal(len(unused)) / Decimal(max((booking.check_out - booking.check_in).days, 1))
    return cut, len(unused), (nights_total * share).quantize(Decimal("0.01"))


def check_out(db: Session, owner_id: int, booking: StayBooking, user_id: int | None,
              now: dt.datetime | None = None, *, release_unused: bool = False) -> dict:
    """Check the guest out. Leaving early reports the unused nights; with ``release_unused``
    the nights are freed and the bill is corrected on the stay's own invoices (see
    :func:`_credit_unused`), never off-system. Commits."""
    now = now or stays.utcnow()
    if booking.checked_out_at is not None:
        raise StayError("This guest has already checked out.", 409)
    if booking.status != "active" or (booking.checked_in_at is None and booking.check_in > stays.lagos_today(now)):
        raise StayError("Only a guest who has arrived can check out.", 409)
    cut, nights, amount = unused_nights(booking, stays.lagos_today(now))
    result: dict = {"unused_nights": nights, "unused_amount": str(amount), "released": False,
                    "credited": "0.00", "refund_due": "0.00", "adjustments": []}
    if release_unused and nights:
        booking_id = booking.id
        credited, adjustments = _credit_unused(db, db.get(User, owner_id), booking, cut, amount, user_id, now)
        booking = db.get(StayBooking, booking_id)
        result.update(released=True, credited=str(credited), refund_due=str(amount - credited),
                      adjustments=adjustments)
    booking.checked_out_at = now
    db.flush()
    ensure_cleaning_task(db, booking, now)
    db.commit()
    return result


def _credit_unused(
    db: Session, owner: User, booking: StayBooking, cut: dt.date, amount: Decimal, user_id: int | None,
    now: dt.datetime,
) -> tuple[Decimal, list[str]]:
    """Free the unused nights and take them off what the guest still owes, on the invoices.

    Unpaid money is corrected first: unpaid extension invoices are cancelled, then an unpaid
    balance is lowered (reissued and sent), then an unpaid stay invoice is reissued for the
    nights used (and sent). Whatever was already paid is returned as ``refund_due`` for the
    host to refund; paid invoices are never edited.
    """
    from app.services import storefront_orders as orders
    from app.services.invoice_service import build_invoice_service
    from app.utils.feature_gate import MIN_SALE_NAIRA

    svc = build_invoice_service(db)
    booking_id = booking.id
    units = booking.units or 1
    remaining = amount
    notes: list[str] = []
    # 1. Free the nights now (the guest has gone), so they can be sold again.
    booking.check_out = cut
    booking.nightly = [n for n in (booking.nightly or []) if n.get("date", "") < cut.isoformat()]
    booking.nights_total = Decimal(booking.nights_total or 0) - amount
    db.commit()
    # 2. Unpaid extension invoices, newest first, when wholly unused.
    for invoice_id in reversed(list(booking.extra_invoice_ids or [])):
        if remaining <= 0:
            break
        invoice = db.query(Invoice).filter_by(invoice_id=invoice_id, issuer_id=owner.id).one_or_none()
        if invoice is None or invoice.status != "pending" or Decimal(invoice.amount) > remaining:
            continue
        svc.update_status(owner.id, invoice.invoice_id, "cancelled", updated_by_user_id=user_id)
        remaining -= Decimal(invoice.amount)
        notes.append(f"Cancelled unpaid extension invoice {invoice.invoice_id}.")
    booking = db.get(StayBooking, booking_id)
    request = booking.request
    main = request.invoice if request is not None else None
    # 3. An unpaid balance (deposit stays): lower it, keeping the caution fee and the minimum.
    if remaining > 0 and request is not None and request.deposit_amount is not None and main is not None \
            and main.status == "paid":
        live = orders.balance_invoice(request)
        if live is None or live.status == "pending":
            current = Decimal(request.order_total) - Decimal(request.deposit_amount)
            floor = max(MIN_SALE_NAIRA, Decimal(booking.caution_fee or 0))
            cut_by = min(remaining, current - floor)
            if cut_by > 0:
                try:
                    change_balance(db, owner, booking, amount=current - cut_by, waive=False, user_id=user_id,
                                   now=now)
                    remaining -= cut_by
                    notes.append(f"Lowered the balance by ₦{cut_by:,.2f} and sent the new balance invoice.")
                except StayError as exc:
                    notes.append(f"Balance unchanged: {exc}")
            booking = db.get(StayBooking, booking_id)
            request = booking.request
            main = request.invoice
    # 4. An unpaid stay (or deposit) invoice: reissue it in full for the nights used, and send it.
    if remaining > 0 and request is not None and main is not None and main.status == "pending" and request.lines:
        lines = [dict(line) for line in request.lines]
        per_unit = Decimal(str(lines[0]["unit_price"]))
        new_per_unit = per_unit - (remaining / units).quantize(Decimal("0.01"))
        if new_per_unit > 0:
            svc.update_status(owner.id, main.invoice_id, "cancelled", updated_by_user_id=user_id)
            booking = db.get(StayBooking, booking_id)
            request = booking.request
            lines[0]["unit_price"] = str(new_per_unit)
            request.lines = lines
            request.amount = sum((Decimal(str(line["unit_price"])) * int(line.get("quantity") or 1)
                                  for line in lines), Decimal("0"))
            request.status, request.invoice = "pending", None
            request.deposit_amount = request.order_total = None
            db.flush()
            new = invoice_booking(db, owner, booking, user_id)
            remaining -= (per_unit - new_per_unit) * units
            notes.append(f"Reissued the stay invoice as {new.invoice_id} for the nights used and sent it.")
    remaining = max(remaining, Decimal("0"))
    if remaining > 0:
        notes.append(f"₦{remaining:,.2f} was already paid for the unused nights. Refund it if your policy allows.")
    db.refresh(booking)
    return amount - remaining, notes


def extend_stay(
    db: Session, owner: User, booking: StayBooking, new_check_out: dt.date, unit_price: Decimal | None,
    user_id: int | None, now: dt.datetime | None = None,
) -> Invoice:
    """Add nights to a live booking and invoice them separately. Commits."""
    from app.services.invoice_service import build_invoice_service

    now = now or stays.utcnow()
    if booking.checked_out_at is not None or not _holding(booking, now):
        raise StayError("Only a live booking can be extended.", 409)
    old = booking.check_out
    if new_check_out <= old:
        raise StayError("Choose a new check-out date after the current one.")
    if (new_check_out - stays.lagos_today(now)).days > stays.MAX_AHEAD_DAYS:
        raise StayError("That's too far ahead.")
    product = stays.lock_product(db, owner.id, booking.product_id)
    if product is None:
        raise StayError("Unit not found.", 404)
    if not stays.is_available(db, product, old, new_check_out, booking.units or 1, now):
        raise StayError("Those extra nights aren't free.", 409)
    for link in booking.rooms:
        problem = _room_problem(db, link.room, old, new_check_out, booking.id, now)
        if problem:
            raise StayError(problem + " Move the guest to another room first.", 409)
    nightly, per_unit = [], Decimal("0")
    for night in stays.nights_of(old, new_check_out):
        price, weekend, rule = stays.night_price_rule(product, night)
        if unit_price is not None:
            price = Decimal(unit_price)
        nightly.append({"date": night.isoformat(), "price": str(price), "weekend": weekend, "extension": True,
                        **({"rule": rule} if rule and unit_price is None else {})})
        per_unit += price
    units = booking.units or 1
    request = booking.request
    nights = len(nightly)
    description = (
        f"{product.name} extra {'night' if nights == 1 else f'{nights} nights'} "
        f"({stays.date_label(old, new_check_out)})"
    )
    # Extend first, then invoice in the same transaction: the unit stays locked until commit.
    booking.check_out = new_check_out
    booking.nightly = [*(booking.nightly or []), *nightly]
    booking.nights_total = Decimal(booking.nights_total or 0) + per_unit * units
    # The new last day needs its own check-out reminder and thank-you.
    booking.checkout_reminder_sent_at = None
    booking.thanks_sent_at = None
    db.flush()
    booking_id = booking.id
    try:
        invoice = build_invoice_service(db).create_invoice(
            owner.id,
            {
                "customer_name": (request.customer_name if request else None) or "Guest",
                "customer_phone": request.customer_phone if request else None,
                "customer_email": request.customer_email if request else None,
                "amount": per_unit * units, "currency": "NGN",
                "lines": [{"description": description[:200], "quantity": units, "unit_price": per_unit,
                           "product_id": product.id}],
                "notes": f"Stay extension for booking #{booking_id}.",
                "source_message_key": f"stay-extend:{booking_id}:{secrets.token_hex(6)}",
            },
            async_pdf=False, created_by_user_id=user_id,
        )
    except Exception:
        db.rollback()
        raise
    booking = db.get(StayBooking, booking_id)
    booking.extra_invoice_ids = [*(booking.extra_invoice_ids or []), invoice.invoice_id]
    db.commit()
    from app.services import stay_automation

    stay_automation.send_invoice(db, invoice)
    return invoice


def change_balance(
    db: Session, owner: User, booking: StayBooking, *, amount: Decimal | None, waive: bool,
    user_id: int | None, now: dt.datetime | None = None,
) -> Invoice | None:
    """Host edits or waives the balance of a deposit stay. Commits.

    The open (unpaid) balance invoice is cancelled and, when editing, reissued for the new
    amount through the normal balance-invoice path, so nothing is counted twice. The
    refundable caution fee rides on the balance, so it can't be waived or cut into.
    """
    from app.services import stay_automation
    from app.services import storefront_orders as orders
    from app.services.invoice_service import build_invoice_service
    from app.utils.feature_gate import MIN_SALE_NAIRA

    now = now or stays.utcnow()
    request = booking.request
    invoice = request.invoice if request is not None else None
    if request is None or request.deposit_amount is None or invoice is None or invoice.status != "paid":
        raise StayError("Only a stay with a paid deposit has a balance to change.", 400)
    if booking.status != "active" or booking.checked_out_at is not None:
        raise StayError("This booking is closed.", 409)
    if orders.fully_paid(request, invoice):
        raise StayError("The balance is already paid.", 409)
    live = orders.balance_invoice(request)
    if live is not None and live.status != "pending":
        raise StayError("The guest says they've paid the balance. Confirm or reject that payment first.", 409)
    caution = Decimal(booking.caution_fee or 0)
    on_deposit, on_balance = stays._caution_split(request, caution)
    if waive:
        if on_balance > 0:
            raise StayError(
                f"The balance includes the ₦{on_balance:,.2f} refundable caution fee. "
                "Lower the balance to that amount instead of waiving it.",
            )
    else:
        if amount is None or amount < MIN_SALE_NAIRA:
            raise StayError(f"The balance must be at least ₦{MIN_SALE_NAIRA}.")
        if caution > 0 and on_deposit > 0:
            raise StayError("This balance can't be changed because part of the caution fee is on the deposit.")
        if amount < caution:
            raise StayError(f"The balance must still cover the ₦{caution:,.2f} refundable caution fee.")
    svc = build_invoice_service(db)
    booking_id = booking.id
    if live is not None:
        svc.update_status(owner.id, live.invoice_id, "cancelled", updated_by_user_id=user_id)
    booking = db.get(StayBooking, booking_id)
    request = booking.request
    # Never let the automation issue its own balance invoice after the host decided.
    booking.balance_auto_at = booking.balance_auto_at or now
    if waive:
        booking.balance_waived_at = now
        db.commit()
        return None
    booking.balance_waived_at = None
    booking.balance_reminder_sent_at = booking.balance_overdue_sent_at = None
    request.order_total = Decimal(request.deposit_amount) + Decimal(amount)
    db.flush()
    try:
        new = svc.create_invoice(
            owner.id,
            {
                "invoice_type": "revenue", "currency": "NGN", "storefront_request_id": request.id,
                "request_balance": True, "amount": Decimal(amount),
                "customer_name": request.customer_name or "Guest",
                "customer_phone": request.customer_phone, "customer_email": request.customer_email,
            },
            async_pdf=False, created_by_user_id=user_id,
        )
    except ValueError as exc:
        db.rollback()
        raise StayError(str(exc)) from exc
    stay_automation.send_invoice(db, new)
    booking = db.get(StayBooking, booking_id)
    when = stay_automation._balance_due_text(booking)
    stay_automation.notify_guest(
        booking.request, owner,
        f"Your balance for {booking.product.name} is now ₦{Decimal(new.amount):,.2f}, due by {when}. "
        f"Pay here: {stay_automation._pay_url(new)}",
        f"Your stay balance was updated. It's due by {when}. Open your booking link to pay.",
    )
    return new


def front_desk(db: Session, owner_id: int, day: dt.date, now: dt.datetime | None = None, *,
               include_flags: bool = True) -> dict:
    """Today's arrivals (not yet in), guests in house, and departures (incl. overdue)."""
    rows = (
        db.query(StayBooking, StorefrontRequest, Invoice, Product)
        .join(Product, Product.id == StayBooking.product_id)
        .outerjoin(StorefrontRequest, StorefrontRequest.id == StayBooking.request_id)
        .outerjoin(Invoice, Invoice.id == StorefrontRequest.invoice_id)
        .filter(
            StayBooking.user_id == owner_id, StayBooking.status == "active", StayBooking.checked_out_at.is_(None),
            or_(
                (StayBooking.check_in <= day) & (StayBooking.check_out >= day),
                StayBooking.checked_in_at.isnot(None),
            ),
        )
        .order_by(StayBooking.check_in, StayBooking.id)
        .limit(1000)
        .all()
    )
    arrivals, in_house, departures = [], [], []
    for booking, request, invoice, product in rows:
        if stays.booking_state(booking, request, invoice, now) not in stays.HOLDING_STATES:
            continue
        out = stays.booking_out(booking, request, invoice, product, now)
        out["overdue_checkout"] = booking.check_out < day
        if booking.checked_in_at is None:
            if booking.check_in <= day < booking.check_out:
                arrivals.append(out)
            elif booking.check_out == day:
                departures.append(out)
        elif booking.check_out <= day:
            departures.append(out)
        else:
            in_house.append(out)
    enrich(db, owner_id, arrivals + in_house + departures, include_flags=include_flags)
    board = room_board(db, owner_id, day, now)
    return {
        "date": day.isoformat(), "arrivals": arrivals, "in_house": in_house, "departures": departures,
        "room_counts": board["counts"], "has_rooms": bool(board["rooms"]),
    }


# ── Guest flags ───────────────────────────────────────────────────────────────


def add_flag(db: Session, owner_id: int, booking: StayBooking, reason: str, note: str | None,
             user_id: int | None) -> StayGuestFlag:
    if reason not in FLAG_REASONS:
        raise StayError("Choose a reason.")
    request = booking.request
    phone = phone_digits(request.customer_phone) if request else None
    email = _email(request.customer_email) if request else None
    if not (phone or email):
        raise StayError("This booking has no phone or email to recognise the guest by.")
    flag = StayGuestFlag(
        user_id=owner_id, booking_id=booking.id, guest_name=request.customer_name if request else None,
        phone_digits=phone, email=email, reason=reason, note=(note or "").strip()[:500] or None,
        created_by=user_id,
    )
    db.add(flag)
    db.commit()
    return flag


def flag_out(flag: StayGuestFlag) -> dict:
    return {
        "id": flag.id, "booking_id": flag.booking_id, "guest_name": flag.guest_name, "reason": flag.reason,
        "note": flag.note, "created_at": _iso(flag.created_at),
    }


def is_team_member(db: Session, user_id: int | None) -> bool:
    """True for invited (non-admin) team members, e.g. housekeeping staff."""
    from app.models.team_models import TeamMember

    if user_id is None:
        return False
    return db.query(TeamMember.id).filter(TeamMember.user_id == user_id).first() is not None


def enrich(db: Session, owner_id: int, outs: list[dict], *, include_flags: bool = True) -> list[dict]:
    """Add assigned rooms and (for the owner and admins only) private guest flags to booking dicts."""
    ids = [o["id"] for o in outs]
    if not ids:
        return outs
    if not include_flags:
        rooms = assigned_rooms(db, ids)
        for out in outs:
            out["rooms"] = [{"id": r.id, "name": r.name, "status": r.status} for r in rooms.get(out["id"], [])]
            out["flags"] = []
        return outs
    rooms = assigned_rooms(db, ids)
    contacts = {
        bid: (phone_digits(phone), _email(email))
        for bid, phone, email in db.query(
            StayBooking.id, StorefrontRequest.customer_phone, StorefrontRequest.customer_email,
        ).join(StorefrontRequest, StorefrontRequest.id == StayBooking.request_id).filter(StayBooking.id.in_(ids))
    }
    phones = {p for p, _ in contacts.values() if p}
    emails = {e for _, e in contacts.values() if e}
    flags = db.query(StayGuestFlag).filter(
        StayGuestFlag.user_id == owner_id,
        or_(StayGuestFlag.phone_digits.in_(phones or {""}), StayGuestFlag.email.in_(emails or {""})),
    ).order_by(StayGuestFlag.created_at.desc()).limit(500).all() if (phones or emails) else []
    for out in outs:
        phone, email = contacts.get(out["id"], (None, None))
        out["rooms"] = [{"id": r.id, "name": r.name, "status": r.status} for r in rooms.get(out["id"], [])]
        out["flags"] = [
            flag_out(f) for f in flags
            if ((phone and f.phone_digits == phone) or (email and f.email == email))
        ]
    return outs


# ── Guest ID check (shortlets) ────────────────────────────────────────────────


def record_guest_id(db: Session, booking: StayBooking, key: str, content_type: str,
                    now: dt.datetime | None = None) -> str | None:
    """Store a newly uploaded ID on the booking; returns the old file key to delete."""
    now = now or stays.utcnow()
    if booking.id_status not in ("required", "rejected", "submitted"):
        raise StayError("This booking doesn't need an ID upload.", 409)
    old = booking.id_file_key
    booking.id_file_key, booking.id_file_type = key, content_type
    booking.id_status, booking.id_uploaded_at, booking.id_note = "submitted", now, None
    db.commit()
    return old


def review_guest_id(db: Session, booking: StayBooking, approve: bool, note: str | None,
                    now: dt.datetime | None = None) -> None:
    now = now or stays.utcnow()
    if booking.id_status != "submitted":
        raise StayError("There's no ID waiting for review.", 409)
    booking.id_status = "approved" if approve else "rejected"
    booking.id_reviewed_at = now
    booking.id_note = None if approve else ((note or "").strip()[:300] or "Please upload a clearer photo of your ID.")
    db.commit()


# ── Guest register ────────────────────────────────────────────────────────────


def mask(value: str | None) -> str | None:
    if not value:
        return None
    return "•" * max(len(value) - 4, 2) + value[-4:] if len(value) > 4 else "••••"


def register_out(entry: StayGuestRegister, *, full: bool = False) -> dict:
    from app.core.encryption import decrypt_value

    number = decrypt_value(entry.id_number_enc) if entry.id_number_enc else None
    return {
        "id": entry.id, "booking_id": entry.booking_id, "product_id": entry.product_id, "room_id": entry.room_id,
        "full_name": entry.full_name, "phone": entry.phone, "id_type": entry.id_type,
        "id_number": number if full else mask(number), "has_id_photo": bool(entry.id_photo_key),
        "nationality": entry.nationality, "arriving_from": entry.arriving_from,
        "next_destination": entry.next_destination, "guests_count": entry.guests_count,
        "arrival_date": entry.arrival_date.isoformat(),
        "departure_date": entry.departure_date.isoformat() if entry.departure_date else None,
        "signature_name": entry.signature_name, "consent_at": _iso(entry.consent_at),
        "created_at": _iso(entry.created_at),
    }


def purge_register(db: Session, owner_id: int, months: int, now: dt.datetime | None = None) -> dict:
    """Delete register entries (and their photos) and booking ID files older than ``months``."""
    today = stays.lagos_today(now)
    cutoff = today - dt.timedelta(days=round(months * 30.44))
    entries = db.query(StayGuestRegister).filter(
        StayGuestRegister.user_id == owner_id,
        or_(StayGuestRegister.departure_date < cutoff,
            (StayGuestRegister.departure_date.is_(None)) & (StayGuestRegister.arrival_date < cutoff)),
    ).all()
    keys = [e.id_photo_key for e in entries if e.id_photo_key]
    for entry in entries:
        db.delete(entry)
    bookings = db.query(StayBooking).filter(
        StayBooking.user_id == owner_id, StayBooking.check_out < cutoff, StayBooking.id_file_key.isnot(None),
    ).all()
    keys += [b.id_file_key for b in bookings]
    for booking in bookings:
        booking.id_file_key = booking.id_file_type = None
    db.commit()
    for key in keys:
        delete_private(key)
    return {"entries_deleted": len(entries), "id_files_deleted": len(bookings), "cutoff": cutoff.isoformat()}


# ── Nightly report ────────────────────────────────────────────────────────────


def nightly_report(db: Session, owner_id: int, day: dt.date, now: dt.datetime | None = None) -> dict:
    """Occupancy, arrivals/departures, room revenue and balances for the night of ``day`` (Lagos)."""
    from app.services import storefront_orders as orders

    now = now or stays.utcnow()
    products = db.query(Product).filter(
        Product.user_id == owner_id, Product.fulfilment_type == "stay", Product.is_active.is_(True),
    ).all()
    ids = [p.id for p in products]
    nxt = day + dt.timedelta(days=1)
    ooo = [r for r in stays.out_of_order_rooms(db, ids, day, nxt)] if ids else []
    sellable = max(sum(stays.units_of(p) for p in products) - len(ooo), 0)
    rows = (
        db.query(StayBooking, StorefrontRequest, Invoice)
        .outerjoin(StorefrontRequest, StorefrontRequest.id == StayBooking.request_id)
        .outerjoin(Invoice, Invoice.id == StorefrontRequest.invoice_id)
        .filter(
            StayBooking.user_id == owner_id, StayBooking.status == "active",
            StayBooking.check_in <= nxt, StayBooking.check_out >= day,
        ).all()
    ) if ids else []
    occupied, arrivals, departures, revenue = 0, 0, 0, Decimal("0")
    outstanding: list[dict] = []
    pnames = {p.id: p.name for p in products}
    for booking, request, invoice in rows:
        if stays.booking_state(booking, request, invoice, now) not in stays.HOLDING_STATES:
            continue
        if booking.check_in == day:
            arrivals += 1
        if booking.check_out == day:
            departures += 1
        if not booking.check_in <= day < booking.check_out:
            continue
        occupied += booking.units or 1
        nights = max((booking.check_out - booking.check_in).days, 1)
        revenue += Decimal(booking.nights_total or 0) / nights
        due = None
        if request is not None and not orders.fully_paid(request, invoice):
            payable = orders.payable(request, invoice)
            due = Decimal(payable.amount) if payable is not None else (
                Decimal(request.order_total or 0) - Decimal(request.deposit_amount or 0)
                if invoice is not None and invoice.status == "paid" else Decimal(request.order_total or 0)
            )
        if due:
            outstanding.append({
                "booking_id": booking.id, "guest_name": request.customer_name if request else None,
                "unit_name": pnames.get(booking.product_id), "amount": str(due.quantize(Decimal("0.01"))),
            })
    return {
        "date": day.isoformat(), "occupied": occupied, "sellable": sellable,
        "occupancy_percent": round(occupied * 100 / sellable) if sellable else 0,
        "arrivals": arrivals, "departures": departures,
        "room_revenue": str(revenue.quantize(Decimal("0.01"))),
        "outstanding_total": str(sum((Decimal(o["amount"]) for o in outstanding), Decimal("0")).quantize(
            Decimal("0.01"))),
        "outstanding": outstanding,
        "out_of_order": [
            {"room_id": r.id, "name": r.name, "unit_name": pnames.get(r.product_id), "reason": r.out_of_order_reason}
            for r in ooo
        ],
    }


def report_message(report: dict) -> str:
    day = stays.long_date(dt.date.fromisoformat(report["date"]))
    lines = [
        f"Tonight ({day}): {report['occupied']} of {report['sellable']} rooms occupied "
        f"({report['occupancy_percent']}%).",
        f"Arrivals: {report['arrivals']} · Departures: {report['departures']}",
        f"Room revenue tonight: ₦{Decimal(report['room_revenue']):,.2f}",
    ]
    if report["outstanding"]:
        lines.append(f"Unpaid balances: ₦{Decimal(report['outstanding_total']):,.2f} "
                     f"({len(report['outstanding'])} guest(s))")
    if report["out_of_order"]:
        lines.append("Out of order: " + ", ".join(
            f"{r['name']} ({r['reason']})" for r in report["out_of_order"]))
    return "\n".join(lines)


def send_nightly_reports(db: Session, now: dt.datetime | None = None, limit: int = 5000) -> int:
    """Each hotel's nightly report, once per owner per night (a unique row is claimed first)."""
    from app.core.config import settings
    from app.services.stay_automation import notify_host

    now = now or stays.utcnow()
    day = stays.lagos_today(now)
    with_rooms = db.query(StayRoom.user_id).filter(StayRoom.is_active.is_(True)).distinct()
    owner_ids = [
        uid for (uid,) in db.query(User.id).filter(
            or_(User.business_niche == "hotel", User.id.in_(with_rooms)),
        ).order_by(User.id).limit(limit)
    ]
    sent = 0
    for owner_id in owner_ids:
        if not db.query(Product.id).filter(
            Product.user_id == owner_id, Product.fulfilment_type == "stay", Product.is_active.is_(True),
        ).first():
            continue
        try:
            with db.begin_nested():
                row = StayNightlyReport(user_id=owner_id, report_date=day, data={}, created_at=now)
                db.add(row)
            db.commit()
        except IntegrityError:
            db.rollback()
            continue
        report = nightly_report(db, owner_id, day, now)
        row.data = report
        db.commit()
        message = f"{report_message(report)}\n\n{settings.FRONTEND_URL.rstrip('/')}/dashboard/stays/front-desk"
        if notify_host(db.get(User, owner_id), "Tonight's hotel report", message):
            row.sent_at = now
            db.commit()
            sent += 1
    return sent
