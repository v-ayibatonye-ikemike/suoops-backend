"""Repeat orders: the seller's list and controls, and the buyer's skip/stop link."""

from __future__ import annotations

import datetime as dt
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id, require_admin_role
from app.api.rate_limit import limiter
from app.api.routes_storefront import OptionPickIn, QuestionAnswerIn
from app.db.session import get_db
from app.models.repeat_models import RepeatOrder
from app.services import order_ops
from app.services import repeat_orders as repeats

router = APIRouter()
public_router = APIRouter()

_ONE_LINE = r"^[^\r\n]+$"


class RepeatItemIn(BaseModel):
    product_id: int = Field(gt=0)
    quantity: int = Field(ge=1, le=50)
    options: list[OptionPickIn] = Field(default_factory=list, max_length=10)
    answers: list[QuestionAnswerIn] = Field(default_factory=list, max_length=10)


class RepeatCreateIn(BaseModel):
    """The seller sets up a repeat for a regular customer."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    customer_name: str = Field(min_length=1, max_length=100, pattern=_ONE_LINE)
    customer_phone: str | None = Field(default=None, max_length=24)
    customer_email: EmailStr | None = Field(default=None, max_length=255)
    delivery_address: str | None = Field(default=None, min_length=4, max_length=200, pattern=_ONE_LINE)
    fulfilment_method: Literal["pickup", "delivery"] | None = None
    interval: Literal["daily", "weekly", "biweekly", "monthly"]
    first_run_on: dt.date
    items: list[RepeatItemIn] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _check(self) -> RepeatCreateIn:
        if self.customer_phone:
            digits = order_ops.phone_digits(self.customer_phone)
            if not digits or not re.fullmatch(r"\+?[\d ()-]+", self.customer_phone):
                raise ValueError("Enter a valid WhatsApp number.")
            self.customer_phone = f"+{digits}"
        elif not self.customer_email:
            raise ValueError("Add the customer's WhatsApp number or email so they get each repeat invoice.")
        if self.fulfilment_method == "delivery" and not self.delivery_address:
            raise ValueError("Enter the delivery address.")
        if self.fulfilment_method == "pickup":
            self.delivery_address = None
        if len({item.product_id for item in self.items}) != len(self.items):
            raise ValueError("Each item must appear only once. Update its quantity instead.")
        return self


class RepeatActionIn(BaseModel):
    action: Literal["pause", "resume", "stop"]


def _owned(db: Session, owner_id: int, repeat_id: int) -> RepeatOrder:
    repeat = db.query(RepeatOrder).filter_by(id=repeat_id, user_id=owner_id).one_or_none()
    if repeat is None:
        raise HTTPException(404, "Repeat order not found.")
    return repeat


@router.get("/storefront/repeats")
def list_repeats(
    response: Response, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
    status: Literal["active", "paused", "stopped", "all"] = Query("all"),
    offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    query = db.query(RepeatOrder).filter(RepeatOrder.user_id == data_owner_id)
    if status != "all":
        query = query.filter(RepeatOrder.status == status)
    rows = query.order_by(
        (RepeatOrder.status == "stopped"), RepeatOrder.next_run_on, RepeatOrder.id,
    ).offset(offset).limit(limit).all()
    return {"total": query.count(), "items": [repeats.seller_out(db, row) for row in rows]}


@router.post("/storefront/repeats", status_code=201, dependencies=[Depends(require_admin_role)])
def create_repeat(
    payload: RepeatCreateIn, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    today = repeats.lagos_now().date()
    if not today <= payload.first_run_on <= today + dt.timedelta(days=92):
        raise HTTPException(422, "Choose a first order date within the next 3 months.")
    items = repeats.stored_items(payload.items)
    lines, total, skipped = repeats.price_lines(db, data_owner_id, items, store_only=False)
    if skipped or not lines:
        raise HTTPException(422, f"Check these items: {', '.join(skipped) or 'nothing to order'}.")
    estimate = {"amount": str(total), "fee": repeats.fee_preview(db, data_owner_id, total)}
    try:
        repeat = repeats.create(
            db, data_owner_id, customer_name=payload.customer_name, customer_phone=payload.customer_phone,
            customer_email=payload.customer_email, delivery_address=payload.delivery_address,
            fulfilment_method=payload.fulfilment_method, items=items, interval=payload.interval, source="seller",
            first_run_on=payload.first_run_on,
        )
    except repeats.RepeatError as exc:
        raise HTTPException(422, str(exc)) from exc
    db.commit()
    return {**repeats.seller_out(db, repeat), "url": repeats.repeat_url(repeat.token), "estimate": estimate}


class RepeatPreviewIn(BaseModel):
    items: list[RepeatItemIn] = Field(min_length=1, max_length=20)


@router.post("/storefront/repeats/preview", dependencies=[Depends(require_admin_role)])
def preview_repeat(
    payload: RepeatPreviewIn, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Today's price and SuoOps fee for one cycle, shown before the seller saves a repeat."""
    lines, total, skipped = repeats.price_lines(db, data_owner_id, repeats.stored_items(payload.items),
                                                store_only=False)
    return {
        "amount": str(total), "skipped": skipped,
        "fee": repeats.fee_preview(db, data_owner_id, total) if lines else None,
        "lines": [{"description": line["description"], "quantity": line["quantity"],
                   "unit_price": str(line["unit_price"])} for line in lines],
    }


@router.patch("/storefront/repeats/{repeat_id}", dependencies=[Depends(require_admin_role)])
def update_repeat(
    repeat_id: int, payload: RepeatActionIn, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    repeat = _owned(db, data_owner_id, repeat_id)
    try:
        repeats.seller_action(repeat, payload.action)
    except repeats.RepeatError as exc:
        raise HTTPException(409, str(exc)) from exc
    db.commit()
    return repeats.seller_out(db, repeat)


def _by_token(db: Session, token: str) -> RepeatOrder:
    if not 20 <= len(token) <= 64:
        raise HTTPException(404, "Repeat order not found.")
    repeat = db.query(RepeatOrder).filter_by(token=token).one_or_none()
    if repeat is None:
        raise HTTPException(404, "Repeat order not found.")
    return repeat


@public_router.get("/repeats/{token}")
@limiter.limit("60/minute")
def get_public_repeat(request: Request, token: str, response: Response, db: Annotated[Session, Depends(get_db)]):
    response.headers["Cache-Control"] = "private, no-store"
    return repeats.public_out(db, _by_token(db, token))


@public_router.post("/repeats/{token}/{action}")
@limiter.limit("20/minute")
def act_on_public_repeat(
    request: Request, token: str, action: Literal["skip", "stop"], response: Response,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    repeat = _by_token(db, token)
    try:
        message = repeats.buyer_action(db, repeat, action)
    except repeats.RepeatError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"message": message, **repeats.public_out(db, repeat)}
