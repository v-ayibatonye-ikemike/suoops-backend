"""Connect existing purchase orders, suppliers, stock receiving and expenses."""

from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, PositiveInt

from app.models.expense_schemas import ExpenseCreate, ExpenseOut
from app.models.inventory_models import PurchaseOrder, PurchaseOrderStatus
from app.models.models import Invoice, User
from app.services.expense_service import expense_invoice_to_out, record_expense_invoice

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
def record_purchase_expense(
    order_id: int, data: ExpenseCreate, service: InventoryServiceAdminDep,
    db: DbDep, data_owner_id: DataOwnerDep, current_user_id: InventoryAdminDep,
):
    """Explicitly record money already paid; retries cannot create a second expense."""
    order = service.get_purchase_order(order_id)
    if order is None:
        raise HTTPException(404, "Purchase order not found")
    if order.status != PurchaseOrderStatus.RECEIVED:
        raise HTTPException(400, "Receive the goods before recording this purchase expense")
    if order.expense_invoice_id is not None:
        existing = db.get(Invoice, order.expense_invoice_id)
        if existing and existing.source_message_key != f"po-expense:{order.id}":
            raise HTTPException(
                409, "This purchase already has a linked expense. Open it instead of recording another.",
            )
    try:
        invoice = record_expense_invoice(
            db, user_id=data_owner_id, amount=data.amount, category=data.category,
            description=data.description, merchant=data.merchant,
            expense_date=data.expense_date, notes=data.notes,
            created_by_user_id=current_user_id, source_message_key=f"po-expense:{order.id}",
            purchase_order_id=order.id,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return expense_invoice_to_out(invoice)


@router.post("/purchase-orders/{order_id}/expense/link", response_model=PurchaseOrderOut)
def link_existing_expense(
    order_id: int, data: PurchaseExpenseLinkIn, service: InventoryServiceAdminDep,
    db: DbDep, data_owner_id: DataOwnerDep,
):
    """Associate existing spending; never charge, create an expense, or change stock."""
    db.query(User).filter(User.id == data_owner_id).with_for_update().one()
    order = db.query(PurchaseOrder).filter(
        PurchaseOrder.id == order_id, PurchaseOrder.user_id == data_owner_id,
    ).populate_existing().with_for_update().one_or_none()
    if order is None:
        raise HTTPException(404, "Purchase order not found")
    if order.status != PurchaseOrderStatus.RECEIVED:
        raise HTTPException(400, "Receive the goods before linking a purchase expense")
    expense = db.query(Invoice).filter(
        Invoice.id == data.expense_id, Invoice.issuer_id == data_owner_id,
        Invoice.invoice_type == "expense",
    ).one_or_none()
    if expense is None:
        raise HTTPException(404, "Expense not found")
    linked = db.query(PurchaseOrder).filter(PurchaseOrder.expense_invoice_id == expense.id).one_or_none()
    if (linked and linked.id != order.id) or (
        order.expense_invoice_id is not None and order.expense_invoice_id != expense.id
    ):
        raise HTTPException(409, "This order or expense is already linked. Review the existing record.")
    order.expense_invoice_id = expense.id
    db.commit()
    db.refresh(order)
    return _out(order)
