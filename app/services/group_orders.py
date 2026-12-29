"""Group orders (asoebi, souvenirs, uniforms): shared link, one invoice per member.

Each member's payment state is their invoice's status, so marking an invoice paid
(manually or online) is all it takes for the group to show them as paid.
"""

from __future__ import annotations

import datetime as dt
import secrets
from collections import defaultdict
from decimal import Decimal
from urllib.parse import quote

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.group_order_models import GroupOrder, GroupOrderMember
from app.models.inventory_models import Product
from app.models.models import Invoice, User, utcnow

OPEN_INVOICE = ("pending", "awaiting_confirmation")
# Covers the moment between saving a member and linking their new invoice.
IN_FLIGHT = dt.timedelta(minutes=2)


def new_token() -> str:
    return secrets.token_urlsafe(24)


def _base() -> str:
    return settings.FRONTEND_URL.rstrip("/")


def join_url(group: GroupOrder) -> str:
    return f"{_base()}/group/{group.token}"


def organiser_url(group: GroupOrder) -> str:
    return f"{_base()}/group/o/{group.organiser_token}"


def pay_url(invoice: Invoice | None) -> str | None:
    return f"{_base()}/pay/{invoice.invoice_id}" if invoice is not None else None


def aware(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def state(group: GroupOrder, now: dt.datetime | None = None) -> str:
    """open | closed | ended (deadline passed)."""
    if group.status != "open":
        return "closed"
    deadline = aware(group.deadline)
    if deadline is not None and (now or dt.datetime.now(dt.UTC)) >= deadline:
        return "ended"
    return "open"


def member_status(member: GroupOrderMember) -> str:
    """paid | awaiting_confirmation | unpaid | cancelled | removed (invoice deleted)."""
    invoice = member.invoice
    if invoice is None:
        return "removed"
    if invoice.status == "paid":
        return "paid"
    if invoice.status == "awaiting_confirmation":
        return "awaiting_confirmation"
    if invoice.status == "pending":
        return "unpaid"
    return "cancelled"


def _empty_stats() -> dict:
    return {
        "joined": 0, "paid": 0, "awaiting_confirmation": 0, "unpaid": 0, "quantity": 0,
        "collected": Decimal("0"), "outstanding": Decimal("0"), "by_option": {},
    }


def _add(stats: dict, status: str, option: str, quantity: int, amount: Decimal) -> None:
    if status in ("cancelled", "removed"):
        return
    stats["joined"] += 1
    stats[status] += 1
    stats["quantity"] += quantity
    stats["by_option"][option] = stats["by_option"].get(option, 0) + quantity
    if status == "paid":
        stats["collected"] += amount
    else:
        stats["outstanding"] += amount


def _finish(stats: dict) -> dict:
    return {**stats, "collected": str(stats["collected"]), "outstanding": str(stats["outstanding"])}


def stats_for(members: list[GroupOrderMember]) -> dict:
    stats = _empty_stats()
    for member in members:
        invoice = member.invoice
        _add(stats, member_status(member), member.option, member.quantity, invoice.amount if invoice else Decimal(0))
    return _finish(stats)


def stats_by_group(db: Session, group_ids: list[int]) -> dict[int, dict]:
    """Counts for many groups in one query."""
    found: dict[int, dict] = defaultdict(_empty_stats)
    if group_ids:
        rows = (
            db.query(GroupOrderMember.group_order_id, GroupOrderMember.option, GroupOrderMember.quantity,
                     Invoice.status, Invoice.amount)
            .outerjoin(Invoice, Invoice.id == GroupOrderMember.invoice_id)
            .filter(GroupOrderMember.group_order_id.in_(group_ids))
            .all()
        )
        for group_id, option, quantity, status, amount in rows:
            label = {"paid": "paid", "awaiting_confirmation": "awaiting_confirmation", "pending": "unpaid"}.get(
                status, "removed" if status is None else "cancelled",
            )
            _add(found[group_id], label, option, quantity, amount or Decimal(0))
    return {group_id: _finish(found[group_id]) for group_id in group_ids}


def reserved(db: Session, product_id: int) -> int:
    """Units promised to group members who haven't paid yet (paid units already left stock)."""
    total = (
        db.query(func.coalesce(func.sum(GroupOrderMember.quantity), 0))
        .join(GroupOrder, GroupOrder.id == GroupOrderMember.group_order_id)
        .outerjoin(Invoice, Invoice.id == GroupOrderMember.invoice_id)
        .filter(
            GroupOrder.product_id == product_id,
            or_(
                Invoice.status.in_(OPEN_INVOICE),
                and_(GroupOrderMember.invoice_id.is_(None), GroupOrderMember.created_at >= utcnow() - IN_FLIGHT),
            ),
        )
        .scalar()
    )
    return int(total or 0)


def available(db: Session, product: Product | None) -> int | None:
    if product is None or not product.track_stock:
        return None
    return max(0, int(product.quantity_in_stock or 0) - reserved(db, product.id))


def store_name(owner: User | None) -> str:
    return (owner.business_name or owner.name or "the seller") if owner else "the seller"


def deadline_label(group: GroupOrder) -> str | None:
    from app.services.tickets import lagos_label

    return lagos_label(group.deadline) if group.deadline else None


def _wa(digits: str | None, text: str) -> str:
    return f"https://wa.me/{digits or ''}?text={quote(text)}"


def share_url(group: GroupOrder, owner: User | None) -> str:
    """WhatsApp message for the organiser to post in the group chat."""
    lines = [
        f"{group.title} ({store_name(owner)})",
        f"₦{group.unit_price:,.2f} each" + (f". Options: {', '.join(group.options)}" if group.options else ""),
        f"Join by {deadline_label(group)}." if group.deadline else None,
        f"Add your name, choose your option and pay for your own order here: {join_url(group)}",
    ]
    return _wa(None, "\n".join(line for line in lines if line))


def reminder_url(group: GroupOrder, member: GroupOrderMember, owner: User | None) -> str | None:
    from app.services.order_ops import phone_digits

    invoice = member.invoice
    if invoice is None:
        return None
    first = (member.name or "").split()[0] if member.name else "there"
    item = f"{member.quantity} × {group.title}" + (f" ({member.option})" if member.option else "")
    lines = [
        f"Hi {first}, a reminder from {store_name(owner)} to pay for your group order: {item}.",
        f"Amount: ₦{invoice.amount:,.2f}.",
        f"Please pay by {deadline_label(group)}." if group.deadline else None,
        f"Pay here: {pay_url(invoice)}",
    ]
    return _wa(phone_digits(member.phone), "\n".join(line for line in lines if line))
