"""Group orders: one shareable link where each member joins and pays their own invoice.

Payment state is never stored here: it is read from each member's invoice.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base_class import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class GroupOrder(Base):
    __tablename__ = "group_order"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(String(1000))
    product_id: Mapped[int | None] = mapped_column(ForeignKey("product.id", ondelete="SET NULL"), index=True)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(15, 2))
    options: Mapped[list] = mapped_column(JSON, default=list)
    deadline: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    organiser_name: Mapped[str | None] = mapped_column(String(100))
    organiser_phone: Mapped[str | None] = mapped_column(String(24))
    token: Mapped[str] = mapped_column(String(64), unique=True)
    organiser_token: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), onupdate=_utcnow)

    product = relationship("Product")
    members: Mapped[list[GroupOrderMember]] = relationship(
        "GroupOrderMember", back_populates="group", order_by="GroupOrderMember.id",
        cascade="all, delete-orphan", passive_deletes=True,
    )


class GroupOrderMember(Base):
    """One person in a group. ``(group, phone, option)`` is unique so a double tap can't join twice."""

    __tablename__ = "group_order_member"
    __table_args__ = (
        UniqueConstraint("group_order_id", "phone", "option", name="uq_group_order_member_phone_option"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    group_order_id: Mapped[int] = mapped_column(ForeignKey("group_order.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str] = mapped_column(String(24))
    email: Mapped[str | None] = mapped_column(String(255))
    option: Mapped[str] = mapped_column(String(60), default="", server_default="")
    quantity: Mapped[int] = mapped_column(Integer)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoice.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())

    group: Mapped[GroupOrder] = relationship(GroupOrder, back_populates="members")
    invoice = relationship("Invoice")
