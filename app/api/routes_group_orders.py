"""Group orders: sellers share one link; each member joins, picks an option and pays their own invoice."""

from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import re
import secrets
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from sqlalchemy.orm import Session, joinedload

from app.api.dependencies import get_data_owner_id, require_admin_role
from app.api.rate_limit import limiter
from app.api.routes_order_ops import _normalise_phone
from app.api.routes_tickets import _csv_cell
from app.core.exceptions import InvoiceBalanceExhaustedError
from app.db.session import get_db
from app.models.group_order_models import GroupOrder, GroupOrderMember
from app.models.inventory_models import Product
from app.models.models import Invoice, User
from app.services import group_orders as groups

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/group-orders", tags=["group-orders"])
public_router = APIRouter(prefix="/public/group", tags=["group-orders"])

OwnerId = Annotated[int, Depends(get_data_owner_id)]
# Team members are read-only; only the owner or team admin may change groups.
WriterId = Annotated[int, Depends(require_admin_role)]
Db = Annotated[Session, Depends(get_db)]

_ONE_LINE = r"^[^\r\n]+$"
MAX_OPTIONS = 30


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"


def _clean_options(values: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for value in values or []:
        text = re.sub(r"\s+", " ", value or "").strip()
        if not text:
            continue
        if len(text) > 60:
            raise ValueError("Keep each option under 60 characters.")
        if text.casefold() not in {c.casefold() for c in cleaned}:
            cleaned.append(text)
    if len(cleaned) > MAX_OPTIONS:
        raise ValueError(f"Add at most {MAX_OPTIONS} options.")
    return cleaned


def _check_deadline(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise ValueError("Send the deadline with its timezone.")
    if value <= dt.datetime.now(dt.UTC):
        raise ValueError("Choose a deadline in the future.")
    if value > dt.datetime.now(dt.UTC) + dt.timedelta(days=366):
        raise ValueError("Choose a deadline within the next year.")
    return value.astimezone(dt.UTC)


class GroupFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str | None = Field(default=None, min_length=1, max_length=120, pattern=_ONE_LINE)
    description: str | None = Field(default=None, max_length=1000)
    unit_price: Decimal | None = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    options: list[str] | None = Field(default=None, max_length=100)
    deadline: dt.datetime | None = None
    organiser_name: str | None = Field(default=None, max_length=100, pattern=_ONE_LINE)
    organiser_phone: str | None = Field(default=None, max_length=24)

    @field_validator("options")
    @classmethod
    def _options(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _clean_options(value)

    @field_validator("deadline")
    @classmethod
    def _deadline(cls, value: dt.datetime | None) -> dt.datetime | None:
        return _check_deadline(value)

    @model_validator(mode="after")
    def _phone(self):
        self.organiser_phone = _normalise_phone(self.organiser_phone, "Enter a valid organiser phone number.")
        self.description = self.description or None
        self.organiser_name = self.organiser_name or None
        return self


class GroupCreate(GroupFields):
    title: str = Field(min_length=1, max_length=120, pattern=_ONE_LINE)
    product_id: int | None = Field(default=None, gt=0)


class GroupUpdate(GroupFields):
    status: Literal["open", "closed"] | None = None


def _owned(db: Session, owner_id: int, group_id: int, *, members: bool = False) -> GroupOrder:
    query = db.query(GroupOrder).filter(GroupOrder.id == group_id, GroupOrder.user_id == owner_id)
    if members:
        query = query.options(joinedload(GroupOrder.members).joinedload(GroupOrderMember.invoice))
    group = query.one_or_none()
    if group is None:
        raise HTTPException(404, "Group order not found")
    return group


def _iso(value: dt.datetime | None) -> str | None:
    value = groups.aware(value)
    return value.isoformat() if value else None


def _group_out(group: GroupOrder, owner: User | None, stats: dict) -> dict:
    return {
        "id": group.id,
        "title": group.title,
        "description": group.description,
        "product_id": group.product_id,
        "product_name": group.product.name if group.product else None,
        "unit_price": str(group.unit_price),
        "options": list(group.options or []),
        "deadline": _iso(group.deadline),
        "deadline_label": groups.deadline_label(group),
        "organiser_name": group.organiser_name,
        "organiser_phone": group.organiser_phone,
        "status": group.status,
        "state": groups.state(group),
        "join_url": groups.join_url(group),
        "organiser_url": groups.organiser_url(group),
        "share_url": groups.share_url(group, owner),
        "created_at": _iso(group.created_at),
        **stats,
    }


def _member_out(member: GroupOrderMember) -> dict:
    invoice = member.invoice
    return {
        "id": member.id,
        "name": member.name,
        "phone": member.phone,
        "email": member.email,
        "option": member.option or None,
        "quantity": member.quantity,
        "amount": str(invoice.amount) if invoice else None,
        "status": groups.member_status(member),
        "invoice_id": invoice.invoice_id if invoice else None,
        "pay_url": groups.pay_url(invoice),
        "joined_at": _iso(member.created_at),
    }


# ── Seller ────────────────────────────────────────────────────────────────────


@router.get("", dependencies=[Depends(_private)])
def list_groups(owner_id: OwnerId, db: Db) -> dict:
    rows = (
        db.query(GroupOrder).options(joinedload(GroupOrder.product))
        .filter(GroupOrder.user_id == owner_id).order_by(GroupOrder.id.desc()).limit(200).all()
    )
    owner = db.get(User, owner_id)
    stats = groups.stats_by_group(db, [row.id for row in rows])
    return {"items": [_group_out(row, owner, stats[row.id]) for row in rows]}


@router.post("", status_code=201, dependencies=[Depends(_private)])
def create_group(payload: GroupCreate, owner_id: WriterId, db: Db) -> dict:
    from app.utils.feature_gate import MIN_SALE_NAIRA

    product = None
    if payload.product_id is not None:
        product = db.query(Product).filter(
            Product.id == payload.product_id, Product.user_id == owner_id, Product.is_active.is_(True),
        ).one_or_none()
        if product is None:
            raise HTTPException(422, "That product was not found. Refresh and try again.")
    price = payload.unit_price if payload.unit_price is not None else (product.selling_price if product else None)
    if price is None:
        raise HTTPException(422, "Enter the price for each person.")
    if Decimal(price) < MIN_SALE_NAIRA:
        raise HTTPException(422, f"The price must be at least ₦{MIN_SALE_NAIRA}.")
    group = GroupOrder(
        user_id=owner_id, title=payload.title, description=payload.description,
        product_id=product.id if product else None, unit_price=Decimal(price), options=payload.options or [],
        deadline=payload.deadline, organiser_name=payload.organiser_name, organiser_phone=payload.organiser_phone,
        token=groups.new_token(), organiser_token=groups.new_token(), status="open",
    )
    db.add(group)
    db.commit()
    db.refresh(group)
    return _group_out(group, db.get(User, owner_id), groups.stats_for([]))


@router.get("/{group_id}", dependencies=[Depends(_private)])
def get_group(group_id: int, owner_id: OwnerId, db: Db) -> dict:
    group = _owned(db, owner_id, group_id, members=True)
    return {
        **_group_out(group, db.get(User, owner_id), groups.stats_for(group.members)),
        "members": [_member_out(member) for member in group.members],
    }


@router.patch("/{group_id}", dependencies=[Depends(_private)])
def update_group(group_id: int, payload: GroupUpdate, owner_id: WriterId, db: Db) -> dict:
    """Edits apply to people who join from now on; existing invoices keep their price."""
    from app.utils.feature_gate import MIN_SALE_NAIRA

    group = _owned(db, owner_id, group_id)
    fields = payload.model_fields_set
    if "title" in fields:
        if not payload.title:
            raise HTTPException(422, "Enter a title.")
        group.title = payload.title
    if "unit_price" in fields:
        if payload.unit_price is None or payload.unit_price < MIN_SALE_NAIRA:
            raise HTTPException(422, f"The price must be at least ₦{MIN_SALE_NAIRA}.")
        group.unit_price = payload.unit_price
    if "options" in fields:
        group.options = payload.options or []
    for name in ("description", "deadline", "organiser_name", "organiser_phone"):
        if name in fields:
            setattr(group, name, getattr(payload, name))
    if "status" in fields and payload.status:
        group.status = payload.status
    db.commit()
    return get_group(group_id, owner_id, db)


@router.get("/{group_id}/members.csv")
def members_csv(group_id: int, owner_id: OwnerId, db: Db) -> Response:
    group = _owned(db, owner_id, group_id, members=True)
    out = io.StringIO()
    writer = csv.writer(out)
    columns = ["name", "phone", "email", "option", "quantity", "amount", "status", "invoice_id", "joined_at"]
    writer.writerow(columns)
    for member in group.members:
        row = _member_out(member)
        writer.writerow([_csv_cell(row[c]) for c in columns])
    return Response(
        out.getvalue(), media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="group-order-{group.id}.csv"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{group_id}/reminders", dependencies=[Depends(_private)])
def unpaid_reminders(group_id: int, owner_id: OwnerId, db: Db) -> dict:
    """A WhatsApp link per unpaid member with their own pay link. Nothing is sent from here."""
    group = _owned(db, owner_id, group_id, members=True)
    owner = db.get(User, owner_id)
    items = []
    for member in group.members:
        if groups.member_status(member) != "unpaid":
            continue
        items.append({
            "member_id": member.id, "name": member.name, "phone": member.phone,
            "amount": str(member.invoice.amount), "pay_url": groups.pay_url(member.invoice),
            "whatsapp_url": groups.reminder_url(group, member, owner),
        })
    return {"items": items}


# ── Public ────────────────────────────────────────────────────────────────────


def _by_token(db: Session, token: str, *, lock: bool = False) -> GroupOrder:
    if not 20 <= len(token) <= 64:
        raise HTTPException(404, "Group order not found")
    query = db.query(GroupOrder).filter(GroupOrder.token == token)
    group = (query.with_for_update() if lock else query).one_or_none()
    owner = db.get(User, group.user_id) if group else None
    if group is None or owner is None or owner.store_status == "suspended":
        raise HTTPException(404, "Group order not found")
    return group


@public_router.get("/{token}", dependencies=[Depends(_no_store)])
@limiter.limit("60/minute")
def public_group(request: Request, token: str, db: Db) -> dict:
    """What a member needs to join. Never lists other members."""
    group = _by_token(db, token)
    owner = db.get(User, group.user_id)
    product = db.get(Product, group.product_id) if group.product_id else None
    joined = groups.stats_by_group(db, [group.id])[group.id]["joined"]
    return {
        "title": group.title,
        "description": group.description,
        "unit_price": str(group.unit_price),
        "options": list(group.options or []),
        "deadline": _iso(group.deadline),
        "deadline_label": groups.deadline_label(group),
        "state": groups.state(group),
        "organiser_name": group.organiser_name,
        "store": {
            "name": groups.store_name(owner),
            "slug": owner.storefront_slug if owner.storefront_visible else None,
        },
        "joined": joined,
        "available": groups.available(db, product),
    }


class JoinIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=100, pattern=_ONE_LINE)
    phone: str = Field(min_length=7, max_length=24)
    email: EmailStr | None = Field(default=None, max_length=255)
    option: str | None = Field(default=None, max_length=60)
    quantity: int = Field(default=1, ge=1, le=50)

    @model_validator(mode="after")
    def _phone(self):
        self.phone = _normalise_phone(self.phone, "Enter a valid phone number.")
        self.option = re.sub(r"\s+", " ", self.option or "").strip()
        return self


def _joined_out(group: GroupOrder, member: GroupOrderMember, invoice: Invoice, *, existing: bool = False) -> dict:
    return {
        "member_id": member.id,
        "invoice_id": invoice.invoice_id,
        "pay_url": groups.pay_url(invoice),
        "amount": str(invoice.amount),
        "quantity": member.quantity,
        "option": member.option or None,
        "status": groups.member_status(member),
        "already_joined": existing,
    }


@public_router.post("/{token}/join", status_code=201, dependencies=[Depends(_no_store)])
@limiter.limit("20/minute")
@limiter.limit("300/hour")
def join_group(request: Request, token: str, payload: JoinIn, response: Response, db: Db) -> dict:
    """Add a member and create their own invoice. Returns their private pay link."""
    from app.services import tickets
    from app.services.invoice_service import build_invoice_service
    from app.utils.feature_gate import MIN_SALE_NAIRA

    # Locking the group serialises joins, so stock and duplicate checks can't race.
    group = _by_token(db, token, lock=True)
    current = groups.state(group)
    if current != "open":
        raise HTTPException(409, "This group order has closed." if current == "closed"
                            else "The deadline for this group order has passed.")
    options = list(group.options or [])
    if options:
        match = next((o for o in options if o.casefold() == payload.option.casefold()), None)
        if match is None:
            raise HTTPException(422, "Choose one of the options.")
        payload.option = match
    else:
        payload.option = ""

    existing = db.query(GroupOrderMember).filter_by(
        group_order_id=group.id, phone=payload.phone, option=payload.option,
    ).one_or_none()
    if existing is not None and groups.member_status(existing) in ("cancelled", "removed"):
        # The seller cancelled or deleted their invoice; let them join again.
        db.delete(existing)
        db.flush()
        existing = None
    if existing is not None:
        if existing.invoice is not None and existing.name.casefold() == payload.name.casefold():
            response.status_code = 200
            return _joined_out(group, existing, existing.invoice, existing=True)
        raise HTTPException(409, "This phone number has already joined with that option. "
                                 "Ask the organiser for your pay link.")

    owner = db.get(User, group.user_id)
    product = None
    if group.product_id:
        product = db.query(Product).filter(
            Product.id == group.product_id, Product.user_id == owner.id,
        ).with_for_update().one_or_none()
        if product is None or not product.is_active:
            raise HTTPException(409, "This item is no longer available.")
        tickets.check_cart(db, {product.id: product})
        left = groups.available(db, product)
        if left is not None and payload.quantity > left:
            raise HTTPException(409, f"Only {left} left." if left else "This item is sold out.")

    amount = group.unit_price * payload.quantity
    if amount < MIN_SALE_NAIRA:
        raise HTTPException(422, f"The minimum order is ₦{MIN_SALE_NAIRA}.")

    member = GroupOrderMember(
        group_order_id=group.id, name=payload.name, phone=payload.phone, email=payload.email,
        option=payload.option, quantity=payload.quantity,
    )
    db.add(member)
    db.flush()
    member_id = member.id
    description = f"{group.title} ({payload.option})" if payload.option else group.title
    notes = f"Group order: {group.title}."
    if group.deadline:
        notes += f" Please pay by {groups.deadline_label(group)}."
    try:
        invoice = build_invoice_service(db).create_invoice(
            owner.id,
            {
                "customer_name": payload.name, "customer_phone": payload.phone,
                "customer_email": payload.email, "amount": amount, "currency": "NGN",
                "lines": [{
                    "description": description[:200], "quantity": payload.quantity,
                    "unit_price": group.unit_price, "product_id": product.id if product else None,
                }],
                "notes": notes,
                # A fresh key per join: a look-alike recent invoice (e.g. one just cancelled) is never reused.
                "source_message_key": f"group-member:{member_id}:{secrets.token_hex(6)}",
            },
            # Same as a manual invoice with contact details: the PDF is ready before the buyer opens it.
            async_pdf=False,
        )
    except InvoiceBalanceExhaustedError as exc:
        db.rollback()
        logger.warning("Group order %s join refused: seller %s wallet too low", group.id, owner.id)
        raise HTTPException(409, "This group order can't take new members right now. "
                                 "Please let the organiser know.") from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    member = db.get(GroupOrderMember, member_id)
    member.invoice_id = invoice.id
    db.commit()
    db.refresh(member)
    return _joined_out(group, member, invoice)


@public_router.get("/organiser/{token}", dependencies=[Depends(_no_store)])
@limiter.limit("60/minute")
def organiser_view(request: Request, token: str, db: Db) -> dict:
    """The organiser's private progress link: names, options and paid status, without contact details."""
    if not 20 <= len(token) <= 64:
        raise HTTPException(404, "Group order not found")
    group = (
        db.query(GroupOrder)
        .options(joinedload(GroupOrder.members).joinedload(GroupOrderMember.invoice))
        .filter(GroupOrder.organiser_token == token).one_or_none()
    )
    if group is None:
        raise HTTPException(404, "Group order not found")
    owner = db.get(User, group.user_id)
    members = [
        {"name": m.name, "option": m.option or None, "quantity": m.quantity, "status": groups.member_status(m)}
        for m in group.members if groups.member_status(m) not in ("cancelled", "removed")
    ]
    return {
        "title": group.title,
        "unit_price": str(group.unit_price),
        "deadline": _iso(group.deadline),
        "deadline_label": groups.deadline_label(group),
        "state": groups.state(group),
        "store": {"name": groups.store_name(owner)},
        "join_url": groups.join_url(group),
        **groups.stats_for(group.members),
        "members": members,
    }
