"""Profit per order: expenses linked to the sale (revenue invoice) they were spent on.

A link is only an annotation on the expense invoice (``cost_for_invoice_id``), so
the expense is still counted exactly once in expense and tax totals.
"""

from __future__ import annotations

from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.models.models import Customer, Invoice, StorefrontRequest


def resolve_link_target(db: Session, owner_id: int, public_invoice_id: str) -> Invoice:
    """Return the owner's revenue invoice for a public id, or 404 (never leak other owners' invoices)."""
    invoice = (
        db.query(Invoice)
        .filter(
            Invoice.invoice_id == public_invoice_id,
            Invoice.issuer_id == owner_id,
            Invoice.invoice_type == "revenue",
        )
        .first()
    )
    if invoice is None:
        raise HTTPException(status_code=404, detail="Sale or order not found")
    return invoice


def order_group(db: Session, owner_id: int, invoice: Invoice) -> tuple[list[Invoice], StorefrontRequest | None]:
    """A deposit order's deposit and balance invoices count as one order."""
    order = (
        db.query(StorefrontRequest)
        .filter(
            StorefrontRequest.user_id == owner_id,
            or_(StorefrontRequest.invoice_id == invoice.id, StorefrontRequest.balance_invoice_id == invoice.id),
        )
        .first()
    )
    if order is None:
        return [invoice], None
    ids = {i for i in (order.invoice_id, order.balance_invoice_id) if i}
    invoices = (
        db.query(Invoice)
        .filter(Invoice.id.in_(ids), Invoice.issuer_id == owner_id, Invoice.invoice_type == "revenue")
        .order_by(Invoice.id)
        .all()
    )
    return invoices or [invoice], order


def order_profit(db: Session, owner_id: int, invoice: Invoice) -> dict:
    from app.services.expense_service import expense_invoice_to_out

    invoices, order = order_group(db, owner_id, invoice)
    ids = [inv.id for inv in invoices]
    costs = (
        db.query(Invoice)
        .options(joinedload(Invoice.lines))
        .filter(
            Invoice.issuer_id == owner_id,
            Invoice.invoice_type == "expense",
            Invoice.cost_for_invoice_id.in_(ids),
        )
        .order_by(Invoice.id)
        .all()
    )
    revenue = sum((Decimal(inv.amount or 0) for inv in invoices if inv.status != "cancelled"), Decimal("0"))
    costs_total = sum((Decimal(c.amount or 0) for c in costs), Decimal("0"))
    cost_rows = []
    for cost in costs:
        row = expense_invoice_to_out(cost)
        row["linked_invoice_id"] = next((i.invoice_id for i in invoices if i.id == cost.cost_for_invoice_id), None)
        cost_rows.append(row)
    return {
        "invoice_id": invoice.invoice_id,
        "order_id": order.id if order else None,
        "invoice_ids": [inv.invoice_id for inv in invoices],
        "revenue": revenue,
        "costs_total": costs_total,
        "profit": revenue - costs_total,
        "costs": cost_rows,
    }


def link_candidates(db: Session, owner_id: int, q: str | None, limit: int = 20) -> list[dict]:
    """Recent revenue invoices (store, DM and manual orders) for the expense "which order?" picker."""
    query = (
        db.query(Invoice, Customer.name)
        .outerjoin(Customer, Customer.id == Invoice.customer_id)
        .filter(Invoice.issuer_id == owner_id, Invoice.invoice_type == "revenue")
    )
    term = (q or "").strip()
    if term:
        like = f"%{term[:60]}%"
        filters = [Invoice.invoice_id.ilike(like), Customer.name.ilike(like)]
        digits = term.upper().removeprefix("INV-").lstrip("0")
        if digits.isdigit():
            filters.append(Invoice.id == int(digits))
        query = query.filter(or_(*filters))
    rows = query.order_by(Invoice.id.desc()).limit(limit).all()
    return [
        {
            "invoice_id": inv.invoice_id,
            "display_number": inv.display_number,
            "customer_name": name,
            "amount": inv.amount,
            "status": inv.status,
            "created_at": inv.created_at,
        }
        for inv, name in rows
    ]
