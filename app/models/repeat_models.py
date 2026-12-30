"""Repeat orders: a buyer's standing order that becomes a new request on a schedule.

``token`` is the buyer's private link to skip or stop the repeat. It is
scoped to this one repeat and never reveals other orders.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class RepeatOrder(Base):
    __tablename__ = "repeat_order"
    __table_args__ = (
        Index("ix_repeat_order_owner", "user_id", "id"),
        Index("ix_repeat_order_due", "status", "next_run_on"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    customer_name: Mapped[str] = mapped_column(String(100))
    customer_phone: Mapped[str | None] = mapped_column(String(20))
    customer_email: Mapped[str | None] = mapped_column(String(255))
    delivery_address: Mapped[str | None] = mapped_column(String(200))
    fulfilment_method: Mapped[str | None] = mapped_column(String(10))
    # [{"product_id", "quantity", "options": [{"group_id", "choice_ids"}], "answers": [{"question_id", "value"}]}]
    items: Mapped[list[dict]] = mapped_column(JSON)
    interval: Mapped[str] = mapped_column(String(10))  # daily | weekly | biweekly | monthly
    # Day of month for monthly repeats, so 31 Jan -> 28 Feb -> 31 Mar.
    anchor_day: Mapped[int] = mapped_column(Integer)
    next_run_on: Mapped[dt.date] = mapped_column(Date)
    # pending (buyer-started, waiting for the first invoice / payment) | active | paused | stopped
    status: Mapped[str] = mapped_column(String(10), default="active", server_default="active")
    token: Mapped[str] = mapped_column(String(64), unique=True)
    source: Mapped[str] = mapped_column(String(10), default="store", server_default="store")
    # Plain id (no FK) to avoid a cycle with storefront_request.repeat_order_id.
    last_request_id: Mapped[int | None] = mapped_column(Integer)
    # What activates a buyer-started repeat: the seller invoicing this request (manual stores)
    # or this online checkout invoice being paid. Plain ids, no FKs.
    first_request_id: Mapped[int | None] = mapped_column(Integer)
    first_invoice_id: Mapped[int | None] = mapped_column(Integer)
    last_run_on: Mapped[dt.date | None] = mapped_column(Date)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), onupdate=_utcnow)
