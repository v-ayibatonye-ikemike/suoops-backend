"""Profit per order: costs (expenses) linked to a sale/order and the resulting profit."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id, require_admin_role
from app.api.rate_limit import limiter
from app.api.routes_auth import get_current_user_id
from app.db.session import get_db
from app.models.expense_schemas import ExpenseCreate, ExpenseOut
from app.services import order_costs
from app.services.expense_service import record_expense_invoice

router = APIRouter(prefix="/order-costs", tags=["expenses"])

CurrentUserDep = Annotated[int, Depends(get_current_user_id)]
DataOwnerDep = Annotated[int, Depends(get_data_owner_id)]
DbDep = Annotated[Session, Depends(get_db)]


class OrderProfitOut(BaseModel):
    invoice_id: str
    order_id: int | None
    invoice_ids: list[str]
    revenue: Decimal
    costs_total: Decimal
    profit: Decimal
    costs: list[ExpenseOut]


class LinkCandidateOut(BaseModel):
    invoice_id: str
    display_number: str
    customer_name: str | None
    amount: Decimal
    status: str
    created_at: datetime | None


class OrderCostCreate(ExpenseCreate):
    """Same fields as an expense; the target sale comes from the URL."""


@router.get("/candidates", response_model=list[LinkCandidateOut])
@limiter.limit("60/minute")
def list_link_candidates(
    request: Request,
    current_user_id: CurrentUserDep,
    data_owner_id: DataOwnerDep,
    db: DbDep,
    q: str | None = Query(None, max_length=60, description="Search by invoice number or customer name"),
):
    return order_costs.link_candidates(db, data_owner_id, q)


@router.get("/{invoice_id}", response_model=OrderProfitOut)
def get_order_profit(invoice_id: str, current_user_id: CurrentUserDep, data_owner_id: DataOwnerDep, db: DbDep):
    invoice = order_costs.resolve_link_target(db, data_owner_id, invoice_id)
    return order_costs.order_profit(db, data_owner_id, invoice)


@router.post(
    "/{invoice_id}", response_model=OrderProfitOut, status_code=201, dependencies=[Depends(require_admin_role)]
)
@limiter.limit("30/minute")
def add_order_cost(
    request: Request,
    invoice_id: str,
    data: OrderCostCreate,
    current_user_id: CurrentUserDep,
    data_owner_id: DataOwnerDep,
    db: DbDep,
):
    """Record a cost (delivery, fuel, materials...) spent on this sale/order."""
    invoice = order_costs.resolve_link_target(db, data_owner_id, invoice_id)
    if data.linked_invoice_id and data.linked_invoice_id != invoice_id:
        raise HTTPException(status_code=422, detail="linked_invoice_id does not match the order in the URL")
    target_id = invoice.id
    expense = record_expense_invoice(
        db,
        user_id=data_owner_id,
        amount=data.amount,
        category=data.category,
        description=data.description,
        merchant=data.merchant,
        expense_date=data.expense_date,
        input_method="manual",
        channel="dashboard",
        notes=data.notes,
        created_by_user_id=current_user_id,
    )
    expense.cost_for_invoice_id = target_id
    db.commit()
    invoice = order_costs.resolve_link_target(db, data_owner_id, invoice_id)
    return order_costs.order_profit(db, data_owner_id, invoice)
