"""Connect existing purchase orders, suppliers, stock receiving and expenses."""

from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, PositiveInt

from app.models.expense_schemas import ExpenseCreate, ExpenseOut
from app.models.inventory_models import PurchaseOrder
from app.services.expense_service import expense_invoice_to_out
from app.services.purchase_expense_service import link_purchase_expense, record_purchase_expense

from .dependencies import (
    DataOwnerDep,
    DbDep,
    InventoryAdminDep,
    InventoryServiceAdminDep,
    InventoryServiceDep,
)

router = APIRouter()


class PurchaseOrderDraftIn(BaseModel):
    product_ids: list[int] = Field(min_length=1, max_length=100)
    quantities: dict[int, PositiveInt] | None = None


class PurchaseOrderSupplierIn(BaseModel):
    supplier_id: int | None = Field(default=None, gt=0)


class PurchaseExpenseLinkIn(BaseModel):
    expense_id: int = Field(gt=0)


class PurchaseOrderLineOut(BaseModel):
    product_id: int
    product_name: str
    quantity: int
    quantity_received: int
    unit_cost: Decimal | None


class PurchaseOrderOut(BaseModel):
    id: int
    order_number: str
    status: str
    supplier_id: int | None
    supplier_name: str | None
    total_amount: Decimal | None
    expense_id: int | None
    lines: list[PurchaseOrderLineOut]


class PurchaseOrderListOut(BaseModel):
    orders: list[PurchaseOrderOut]
    total: int
    page: int
    page_size: int


def _out(order: PurchaseOrder) -> PurchaseOrderOut:
    return PurchaseOrderOut(
        id=order.id, order_number=order.order_number, status=order.status.value,
        supplier_id=order.supplier_id,
        supplier_name=order.supplier.name if order.supplier else None,
        total_amount=order.total_amount, expense_id=order.expense_invoice_id,
        lines=[PurchaseOrderLineOut(
            product_id=line.product_id, product_name=line.product.name,
            quantity=line.quantity, quantity_received=line.quantity_received,
            unit_cost=line.unit_cost,
        ) for line in order.lines],
    )


@router.get("/purchase-orders", response_model=PurchaseOrderListOut)
def list_purchase_orders(
    service: InventoryServiceDep,
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
):
    orders, total = service.list_purchase_orders(page=page, page_size=page_size)
    return PurchaseOrderListOut(
        orders=[_out(order) for order in orders],
        total=total, page=page, page_size=page_size,
    )


@router.post("/purchase-orders", response_model=PurchaseOrderOut, status_code=201)
def create_purchase_order(data: PurchaseOrderDraftIn, service: InventoryServiceAdminDep):
    products = [service.get_product(product_id) for product_id in set(data.product_ids)]
    if any(product is None or not product.is_active or not product.track_stock
           or (data.quantities or {}).get(product.id, product.reorder_quantity) <= 0 for product in products):
        raise HTTPException(400, "Choose active stock-tracked products with a positive reorder quantity")
    order = service.generate_draft_purchase_order(data.product_ids, quantities=data.quantities)
    if order is None or not order.lines:
        raise HTTPException(400, "No products with a positive reorder quantity were selected")
    return _out(order)


@router.patch("/purchase-orders/{order_id}", response_model=PurchaseOrderOut)
def assign_supplier(order_id: int, data: PurchaseOrderSupplierIn, service: InventoryServiceAdminDep):
    try:
        return _out(service.assign_purchase_order_supplier(order_id, data.supplier_id))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/purchase-orders/{order_id}/receive", response_model=PurchaseOrderOut)
def receive_purchase_order(order_id: int, service: InventoryServiceAdminDep):
    """Receive all outstanding goods once. Receiving is not a supplier payment."""
    try:
        return _out(service.receive_purchase_order(order_id))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/purchase-orders/{order_id}/cancel", response_model=PurchaseOrderOut)
def cancel_purchase_order(order_id: int, service: InventoryServiceAdminDep):
    try:
        return _out(service.cancel_purchase_order(order_id))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/purchase-orders/{order_id}/expense", response_model=ExpenseOut, status_code=201)
def create_purchase_expense(
    order_id: int, data: ExpenseCreate,
    db: DbDep, data_owner_id: DataOwnerDep, current_user_id: InventoryAdminDep,
):
    """Explicitly record money already paid; retries cannot create a second expense."""
    try:
        invoice = record_purchase_expense(db, data_owner_id, current_user_id, order_id, data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return expense_invoice_to_out(invoice)


@router.post("/purchase-orders/{order_id}/expense/link", response_model=PurchaseOrderOut)
def link_existing_expense(
    order_id: int, data: PurchaseExpenseLinkIn, service: InventoryServiceAdminDep,
    db: DbDep, data_owner_id: DataOwnerDep,
):
    """Associate existing spending; never charge, create an expense, or change stock."""
    return _out(link_purchase_expense(db, data_owner_id, order_id, data.expense_id))
