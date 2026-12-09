"""Shared purchase-to-expense lifecycle for dashboard and WhatsApp."""

from sqlalchemy.orm import Session

from app.core.exceptions import InvoiceError
from app.models.expense_schemas import ExpenseCreate
from app.models.inventory_models import PurchaseOrder, PurchaseOrderStatus
from app.models.models import Invoice, User
from app.services.expense_service import record_expense_invoice


def _received_order(db: Session, owner_id: int, order_id: int) -> PurchaseOrder:
    db.query(User).filter(User.id == owner_id).with_for_update().one()
    order = db.query(PurchaseOrder).filter(
        PurchaseOrder.id == order_id, PurchaseOrder.user_id == owner_id,
    ).populate_existing().with_for_update().one_or_none()
    if order is None:
        raise InvoiceError("Purchase order not found", code="INV001", status_code=404)
    if order.status != PurchaseOrderStatus.RECEIVED:
        raise InvoiceError(
            "Receive the goods before recording or linking this purchase expense", code="INV001", status_code=400,
        )
    return order


def record_purchase_expense(
    db: Session, owner_id: int, actor_id: int, order_id: int, data: ExpenseCreate, *, channel: str = "dashboard",
) -> Invoice:
    order = _received_order(db, owner_id, order_id)
    if order.expense_invoice_id is not None:
        existing = db.get(Invoice, order.expense_invoice_id)
        if existing and existing.source_message_key != f"po-expense:{order.id}":
            raise InvoiceError(
                "This purchase already has a linked expense. Open it instead of recording another.",
                code="INV006", status_code=409,
            )
    return record_expense_invoice(
        db, user_id=owner_id, amount=data.amount, category=data.category,
        description=data.description, merchant=data.merchant,
        expense_date=data.expense_date, notes=data.notes, channel=channel,
        created_by_user_id=actor_id, source_message_key=f"po-expense:{order.id}", purchase_order_id=order.id,
    )


def link_purchase_expense(db: Session, owner_id: int, order_id: int, expense_id: int) -> PurchaseOrder:
    order = _received_order(db, owner_id, order_id)
    expense = db.query(Invoice).filter(
        Invoice.id == expense_id, Invoice.issuer_id == owner_id, Invoice.invoice_type == "expense",
    ).one_or_none()
    if expense is None:
        raise InvoiceError("Expense not found", code="INV001", status_code=404)
    linked = db.query(PurchaseOrder).filter(PurchaseOrder.expense_invoice_id == expense.id).one_or_none()
    if (linked and linked.id != order.id) or (
        order.expense_invoice_id is not None and order.expense_invoice_id != expense.id
    ):
        raise InvoiceError(
            "This order or expense is already linked. Review the existing record.", code="INV006", status_code=409,
        )
    order.expense_invoice_id = expense.id
    db.commit()
    db.refresh(order)
    return order
