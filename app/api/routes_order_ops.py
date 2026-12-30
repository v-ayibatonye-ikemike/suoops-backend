"""Orders the business logs itself (DMs, calls, delivery jobs) and rider links.

Seller-logged orders are ordinary storefront requests with ``source="seller"``,
so invoicing, deposits, stages, tracking links and reminders all apply. They
work without an enabled storefront.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id, require_admin_role
from app.api.rate_limit import limiter
from app.api.routes_auth import get_current_user_id
from app.core.config import settings
from app.db.session import get_db
from app.models import models
from app.models.inventory_models import Product
from app.services import order_ops
from app.services import storefront_orders as orders

router = APIRouter()
public_router = APIRouter()
logger = logging.getLogger(__name__)

_ONE_LINE = r"^[^\r\n]+$"


def _normalise_phone(value: str | None, message: str) -> str | None:
    if not value:
        return None
    digits = order_ops.phone_digits(value)
    if not digits or not re.fullmatch(r"\+?[\d ()-]+", value):
        raise ValueError(message)
    return f"+{digits}"


class LoggedItem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    product_id: int | None = Field(default=None, gt=0)
    description: str | None = Field(default=None, max_length=200, pattern=_ONE_LINE)
    quantity: int = Field(ge=1, le=999)
    unit_price: Decimal = Field(gt=0, le=100_000_000, decimal_places=2)


class LogOrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    customer_name: str = Field(min_length=1, max_length=100, pattern=_ONE_LINE)
    customer_phone: str | None = Field(default=None, max_length=24)
    customer_email: EmailStr | None = Field(default=None, max_length=255)
    items: list[LoggedItem] = Field(min_length=1, max_length=20)
    fulfilment_method: Literal["pickup", "delivery"] | None = None
    delivery_address: str | None = Field(default=None, min_length=4, max_length=200)
    pickup_address: str | None = Field(default=None, min_length=4, max_length=200)
    needed_by: datetime | None = None
    duration_minutes: int | None = Field(default=None, ge=15, le=720)
    notes: str | None = Field(default=None, max_length=500)
    reference_photo: str | None = Field(default=None, max_length=600_000)
    rider_name: str | None = Field(default=None, max_length=100, pattern=_ONE_LINE)
    rider_phone: str | None = Field(default=None, max_length=24)
    check_in: date | None = None
    check_out: date | None = None
    guests: int | None = Field(default=None, ge=1, le=500)
    # A stay the guest already paid for: invoiced and marked paid by this method.
    confirmed: bool = False
    paid_via: Literal["cash", "transfer", "pos"] | None = None

    @model_validator(mode="after")
    def validate_order(self) -> LogOrderIn:
        if (self.check_in is None) != (self.check_out is None):
            raise ValueError("Choose both the check-in and check-out dates.")
        if self.check_in is not None and (self.needed_by is not None or self.duration_minutes):
            raise ValueError("A stay is booked by check-in and check-out dates, not a time.")
        if self.check_in is None and (self.guests is not None or self.confirmed or self.paid_via):
            raise ValueError("Guests and confirmation are only for stays.")
        if self.paid_via is not None and not self.confirmed:
            raise ValueError("Only a paid (confirmed) stay has a payment method.")
        if self.fulfilment_method != "delivery":
            if self.pickup_address or self.rider_name or self.rider_phone:
                raise ValueError("Pickup address and rider details are only for deliveries.")
            self.delivery_address = None
        elif not self.delivery_address:
            raise ValueError("Enter the drop-off address.")
        if self.needed_by is not None:
            if self.needed_by.tzinfo is None:
                raise ValueError("Send the date and time with its timezone.")
            now = datetime.now(timezone.utc)
            if not now - timedelta(days=1) <= self.needed_by <= now + timedelta(days=365):
                raise ValueError("Choose a date within the next year.")
        elif self.duration_minutes:
            raise ValueError("Choose the booking date and time.")
        self.customer_phone = _normalise_phone(self.customer_phone, "Enter a valid phone number.")
        self.rider_phone = _normalise_phone(self.rider_phone, "Enter a valid rider phone number.")
        if not (self.customer_phone or self.customer_email):
            raise ValueError("Enter the customer's phone number or email so they get the invoice.")
        for item in self.items:
            if item.product_id is None and not item.description:
                raise ValueError("Describe each item.")
        return self


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def _request_out(row: models.StorefrontRequest) -> dict:
    """The seller's inbox shape, with the contact details they typed in."""
    return {
        "id": row.id, "created_at": _iso(row.created_at), "amount": str(row.amount),
        "customer_name": row.customer_name, "has_phone": bool(row.customer_phone),
        "has_email": bool(row.customer_email), "delivery_area": order_ops.area(row.delivery_address),
        "fulfilment_method": row.fulfilment_method,
        "needed_by": _iso(row.needed_by),
        "duration_minutes": row.duration_minutes, "has_photo": bool(row.reference_photo),
        "lines": [{**line, "unit_price": float(line["unit_price"])} for line in row.lines],
        "tracking_url": orders.tracking_url(row.tracking_token),
        **order_ops.inbox_extras(row),
    }


def _booking_clash(db: Session, owner: models.User, start: datetime, minutes: int) -> bool:
    from app.services import booking_slots

    end = start + timedelta(minutes=minutes)
    overlapping = [1 for begins, ends in booking_slots._held(db, owner.id, start, end) if begins < end and ends > start]
    return len(overlapping) >= (owner.booking_capacity or 1)


@router.post("/storefront/requests/log", status_code=201, dependencies=[Depends(require_admin_role)])
def log_order(
    payload: LogOrderIn, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Record an order the business agreed in a DM or on a call, ready to invoice."""
    from app.api.routes_storefront import _reference_photo
    from app.utils.feature_gate import MIN_SALE_NAIRA

    owner = db.get(models.User, data_owner_id)
    if owner is None:
        raise HTTPException(404, "Business not found.")
    ids = {item.product_id for item in payload.items if item.product_id is not None}
    products = {
        product.id: product
        for product in db.query(Product).filter(Product.user_id == data_owner_id, Product.id.in_(ids)).all()
    } if ids else {}
    stay_quote = _stay_quote(payload, products)
    lines: list[dict] = []
    total = Decimal("0")
    for item in [] if stay_quote else payload.items:
        product = products.get(item.product_id) if item.product_id is not None else None
        if item.product_id is not None and product is None:
            raise HTTPException(422, "One of the products was not found. Refresh and try again.")
        lines.append({
            "description": (item.description or product.name)[:200], "quantity": item.quantity,
            "unit_price": str(item.unit_price), "product_id": product.id if product else None,
        })
        total += item.unit_price * item.quantity
    if stay_quote:
        lines = [{**line, "unit_price": str(line["unit_price"])} for line in stay_quote.lines()]
        lines[0]["unit_price"] = str(payload.items[0].unit_price)
        if payload.items[0].description:
            lines[0]["description"] = payload.items[0].description[:200]
        total = sum((Decimal(line["unit_price"]) * line["quantity"] for line in lines), Decimal("0"))
    if total < MIN_SALE_NAIRA:
        raise HTTPException(422, f"Minimum order is ₦{MIN_SALE_NAIRA}.")

    needed_by = payload.needed_by.astimezone(timezone.utc) if payload.needed_by else None
    req = models.StorefrontRequest
    contact = dict(
        user_id=data_owner_id, source="seller", status="pending", customer_name=payload.customer_name,
        customer_phone=payload.customer_phone, customer_email=payload.customer_email,
        fulfilment_method=payload.fulfilment_method, delivery_address=payload.delivery_address,
    )
    # A double tap returns the order just saved instead of logging it twice.
    for row in db.query(req).filter_by(**contact).filter(req.created_at >= models.utcnow() - timedelta(minutes=5)):
        if row.lines == lines and row.pickup_address == payload.pickup_address:
            return {**_request_out(row), "warnings": []}

    warnings = []
    if needed_by and payload.duration_minutes and _booking_clash(db, owner, needed_by, payload.duration_minutes):
        warnings.append("This time overlaps another booking.")
    photo = _reference_photo(payload.reference_photo) if payload.reference_photo else None
    row = req(
        **contact, amount=total, lines=lines, reference_photo=photo, needed_by=needed_by,
        duration_minutes=payload.duration_minutes, notes=payload.notes or None,
        pickup_address=payload.pickup_address, rider_name=payload.rider_name, rider_phone=payload.rider_phone,
        tracking_token=orders.new_token(), draft_invoice=orders.draft_invoice(lines, total),
    )
    db.add(row)
    if stay_quote:
        from app.services import hotel, stays

        paid_via = (payload.paid_via or "transfer") if payload.confirmed else None
        if paid_via is None and not hotel.can_invoice_unpaid(owner):
            db.rollback()
            raise HTTPException(400, "Add your bank details in Settings so the guest knows where to pay, "
                                     "or mark the stay as already paid.")
        db.flush()
        try:
            booking, _ = stays.reserve(
                db, owner, stay_quote.product, payload.check_in, payload.check_out, stay_quote.guests,
                stay_quote.units, request=row, source="seller", enforce_rules=False,
            )
        except stays.StayError as exc:
            db.rollback()
            raise HTTPException(exc.status, str(exc)) from exc
        booking.nights_total = Decimal(lines[0]["unit_price"]) * stay_quote.units
        # Every stay sale goes through a SuoOps invoice; one marked paid secures the booking
        # and queues the check-in pack through the payment hook. Booking + invoice commit together.
        try:
            hotel.invoice_booking(db, owner, booking, None, paid_via=paid_via)
        except stays.StayError as exc:
            db.rollback()
            raise HTTPException(exc.status, str(exc)) from exc
        db.refresh(row)
        return {**_request_out(row), "warnings": warnings}
    db.commit()
    return {**_request_out(row), "warnings": warnings}


def _stay_quote(payload: LogOrderIn, products: dict[int, Product]):
    """Price a host-logged stay. ``None`` when the order isn't a stay."""
    from app.services import stays

    has_stay = any(stays.is_stay(p) for p in products.values())
    if not has_stay:
        if payload.check_in is not None:
            raise HTTPException(422, "Check-in and check-out dates are only for stay units.")
        return None
    if len(payload.items) != 1 or payload.items[0].product_id is None:
        raise HTTPException(400, "Log one stay unit per booking, without other items.")
    if payload.check_in is None:
        raise HTTPException(422, "Choose the check-in and check-out dates.")
    product = products[payload.items[0].product_id]
    try:
        return stays.quote(
            product, payload.check_in, payload.check_out, payload.guests or 1, payload.items[0].quantity,
            enforce_rules=False,
        )
    except stays.StayError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


class ChatDraftIn(BaseModel):
    text: str = Field(min_length=3, max_length=6000)


@router.post("/storefront/requests/draft-from-chat")
@limiter.limit("30/hour")
async def draft_order_from_chat(
    request: Request, payload: ChatDraftIn,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    data_owner_id: Annotated[int, Depends(get_data_owner_id)], db: Annotated[Session, Depends(get_db)],
) -> dict:
    """A draft order from a pasted chat or call notes. Nothing is saved."""
    from app.services.order_chat_draft import OrderChatDraftService

    owner = db.get(models.User, data_owner_id)
    if owner is None:
        raise HTTPException(404, "Business not found.")
    return await OrderChatDraftService(db).draft(payload.text, owner=owner, actor_user_id=current_user_id)


class RiderLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rider_name: str | None = Field(default=None, max_length=100, pattern=_ONE_LINE)
    rider_phone: str | None = Field(default=None, max_length=24)
    regenerate: bool = False

    @model_validator(mode="after")
    def validate_phone(self) -> RiderLinkIn:
        self.rider_phone = _normalise_phone(self.rider_phone, "Enter a valid rider phone number.")
        return self


def _rider_link_out(row: models.StorefrontRequest, owner: models.User | None) -> dict:
    return {
        "rider_url": order_ops.rider_url(row.rider_token), "share_url": order_ops.rider_share_url(row, owner),
        "rider_name": row.rider_name, "rider_phone": row.rider_phone,
    }


def _owned_delivery(db: Session, request_id: int, owner_id: int) -> models.StorefrontRequest:
    row = db.query(models.StorefrontRequest).filter_by(id=request_id, user_id=owner_id).with_for_update().one_or_none()
    if row is None or row.status not in ("pending", "invoiced") or row.fulfilment_status == "completed":
        raise HTTPException(404, "Order not found.")
    if row.fulfilment_method != "delivery":
        raise HTTPException(409, "Rider links are for delivery orders.")
    return row


@router.post("/storefront/requests/{request_id}/rider-link", dependencies=[Depends(require_admin_role)])
def create_rider_link(
    request_id: int, payload: RiderLinkIn, response: Response,
    data_owner_id: Annotated[int, Depends(get_data_owner_id)], db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Create (or regenerate) the rider's private link and optionally set who is riding."""
    response.headers["Cache-Control"] = "private, no-store"
    row = _owned_delivery(db, request_id, data_owner_id)
    if payload.rider_name is not None or payload.rider_phone is not None:
        row.rider_name, row.rider_phone = payload.rider_name or None, payload.rider_phone
    if payload.regenerate or not row.rider_token:
        row.rider_token = orders.new_token()
        order_ops.clear_location(row)
    db.commit()
    return _rider_link_out(row, db.get(models.User, data_owner_id))


@router.delete(
    "/storefront/requests/{request_id}/rider-link", status_code=204, dependencies=[Depends(require_admin_role)]
)
def revoke_rider_link(
    request_id: int, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
):
    query = db.query(models.StorefrontRequest).filter_by(id=request_id, user_id=data_owner_id)
    row = query.with_for_update().one_or_none()
    if row is None:
        raise HTTPException(404, "Order not found.")
    row.rider_token = None
    order_ops.clear_location(row)
    db.commit()


@router.get("/storefront/riders")
def recent_riders(
    response: Response, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Riders this business used recently, to pick from instead of retyping."""
    response.headers["Cache-Control"] = "private, no-store"
    req = models.StorefrontRequest
    rows = (
        db.query(req.rider_name, req.rider_phone)
        .filter(req.user_id == data_owner_id, req.rider_name.isnot(None))
        .order_by(req.id.desc()).limit(100).all()
    )
    riders: dict[tuple, dict] = {}
    for name, phone in rows:
        riders.setdefault((name.lower(), phone), {"name": name, "phone": phone})
    return {"riders": list(riders.values())[:8]}


def _ride(db: Session, token: str, *, lock: bool = False) -> models.StorefrontRequest:
    if not 20 <= len(token) <= 64:
        raise HTTPException(404, "Delivery not found.")
    query = db.query(models.StorefrontRequest).filter_by(rider_token=token)
    row = (query.with_for_update() if lock else query).one_or_none()
    if row is None:
        raise HTTPException(404, "Delivery not found.")
    return row


@public_router.get("/ride/{token}")
@limiter.limit("60/minute")
def rider_view(request: Request, token: str, response: Response, db: Annotated[Session, Depends(get_db)]) -> dict:
    """What the rider needs. Contact details and addresses disappear once the delivery is over."""
    response.headers["Cache-Control"] = "private, no-store"
    row = _ride(db, token)
    owner = db.get(models.User, row.user_id)
    invoice = db.get(models.Invoice, row.invoice_id) if row.invoice_id else None
    current = orders.stage(row, invoice)
    open_job = current not in ("completed", "declined", "cancelled")
    seller_phone = owner.phone if owner is not None and owner.phone_verified else None
    return {
        "store": {"name": order_ops.store_name(owner), "phone": seller_phone},
        "stage": current, "stage_label": orders.label(current, row.fulfilment_method),
        "confirmed": row.status == "invoiced" and current != "cancelled",
        "actions": [s for s in orders.next_statuses(row, invoice) if s in order_ops.RIDER_STATUSES],
        "sharing": order_ops.can_share_location(row),
        "location_updated_at": (order_ops.location_out(row) or {}).get("updated_at"),
        "customer_name": row.customer_name if open_job else None,
        "customer_phone": row.customer_phone if open_job else None,
        "pickup_address": order_ops.pickup_point(row, owner) if open_job else None,
        "dropoff_address": row.delivery_address if open_job else None,
        "is_job": bool(row.pickup_address),
        "needed_by": _iso(row.needed_by),
        "lines": [{"description": line["description"], "quantity": line["quantity"]} for line in row.lines],
        "suoops_whatsapp": re.sub(r"\D", "", settings.SUOOPS_WHATSAPP_NUMBER or "") or None,
        **_rider_cash(db, row),
    }


def _rider_cash(db: Session, row: models.StorefrontRequest) -> dict:
    """Cash to collect and whether the receiver's delivery code is needed (never the code itself)."""
    from app.services import cod

    cash = cod.cash_for(db, row)
    collected = cash is not None and cash.collected_at is not None
    return {
        "cod_amount": str(cod.money(cash.cod_amount)) if cash is not None and cash.cod_amount is not None else None,
        "cod_collected": str(cod.money(cash.collected_amount)) if collected else None,
        "code_required": cod.code_required(cash),
        "code_locked": cod.code_locked(cash),
    }


class RiderStatusIn(BaseModel):
    status: Literal["out_for_delivery", "completed"]


@public_router.post("/ride/{token}/status")
@limiter.limit("20/minute")
def rider_status(
    request: Request, token: str, payload: RiderStatusIn, background_tasks: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    row = _ride(db, token, lock=True)
    invoice = db.get(models.Invoice, row.invoice_id) if row.invoice_id else None
    if payload.status not in orders.next_statuses(row, invoice):
        raise HTTPException(409, "This delivery can't move to that step. Refresh the page.")
    from app.services import cod

    if payload.status in ("out_for_delivery", "completed"):
        blocked = cod.dispatch_block(db, row)
        if blocked:
            raise HTTPException(409, f"{blocked} Ask the business.")
    # A rider link is a bearer capability; it may start the run but must not close
    # out an order the buyer hasn't paid for.
    if payload.status == "completed":
        cash = cod.cash_for(db, row)
        if cash is not None and (cash.cod_amount is not None or cod.code_required(cash)):
            raise HTTPException(409, "Confirm the cash or enter the delivery code to finish this delivery.")
    if payload.status == "completed" and not orders.fully_paid(row, invoice):
        raise HTTPException(409, "This order isn't paid yet — the seller must confirm payment first.")
    order_ops.advance(db, row, invoice, payload.status, background_tasks, by_rider=True)
    db.commit()
    return {"stage": orders.stage(row, invoice), "sharing": order_ops.can_share_location(row)}


class RiderDeliverIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    code: str | None = Field(default=None, max_length=8)
    collected_amount: Decimal | None = Field(default=None, ge=0, le=100_000_000, decimal_places=2)
    method: Literal["cash", "transfer"] | None = None


@public_router.post("/ride/{token}/deliver")
@limiter.limit("20/minute")
@limiter.limit("10/hour", key_func=lambda request: f"ride-deliver:{request.path_params.get('token', '')}")
def rider_deliver(
    request: Request, token: str, payload: RiderDeliverIn, background_tasks: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Finish a delivery: the receiver's code (when asked for) and the cash collected (cash on delivery)."""
    from app.services import cod

    row = _ride(db, token, lock=True)
    try:
        return cod.rider_deliver(
            db, row, code=payload.code, collected=payload.collected_amount, method=payload.method,
            background_tasks=background_tasks,
        )
    except cod.CodError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


class RiderLocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


def _token_key(request: Request) -> str:
    return f"ride:{request.path_params.get('token', '')}"


@public_router.post("/ride/{token}/location")
@limiter.limit("60/minute")
@limiter.limit("8/minute", key_func=_token_key)
def rider_location(
    request: Request, token: str, payload: RiderLocationIn, db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Store the rider's latest position only (no history)."""
    row = _ride(db, token, lock=True)
    if not order_ops.can_share_location(row):
        raise HTTPException(409, "Tap Start delivery before sharing your location.")
    saved = order_ops.save_location(row, payload.lat, payload.lng)
    db.commit()
    return {"saved": saved, "updated_at": (order_ops.location_out(row) or {}).get("updated_at")}
