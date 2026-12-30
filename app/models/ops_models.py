"""Production board, cash on delivery and rider settlement.

- ``OpsSettings``: one row per business: at-risk threshold, morning digest and the
  once-a-day markers that keep the digests idempotent.
- ``BoardCard``: board-only facts for an order or group order (who is on it and,
  for group orders, the stage). An order's stage is its ``fulfilment_status``.
- ``DeliveryCash``: cash on delivery, delivery fee, merchant and delivery code for
  one delivery (a ``StorefrontRequest``). The code is stored as an HMAC only.
- ``RiderHandover``: money a rider handed to the business for one Lagos day.
- ``DispatchMerchant``: a business a dispatch company delivers for. The merchant
  itself is a ``Customer`` row so invoices can reuse it. Delivery fees are billed to
  the merchant on a SuoOps invoice (on demand or weekly), each fee at most once.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class OpsSettings(Base):
    __tablename__ = "ops_settings"

    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), primary_key=True)
    at_risk_days: Mapped[int] = mapped_column(Integer, default=2, server_default="2")
    digest_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    delivery_code_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    digest_sent_on: Mapped[dt.date | None] = mapped_column(Date)
    cod_summary_sent_on: Mapped[dt.date | None] = mapped_column(Date)
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), onupdate=_utcnow)


class BoardCard(Base):
    __tablename__ = "board_card"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "ref_id", name="uq_board_card_item"),
        Index("ix_board_card_assignee", "user_id", "assignee_user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    # "order" (storefront_request.id) or "group" (group_order.id).
    kind: Mapped[str] = mapped_column(String(10))
    ref_id: Mapped[int] = mapped_column(Integer)
    assignee_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    # Group orders only; an order's stage comes from its fulfilment status.
    stage: Mapped[str | None] = mapped_column(String(16))
    # Group orders only: when the finished items are due (defaults to the join deadline).
    due_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class DispatchMerchant(Base):
    __tablename__ = "dispatch_merchant"
    __table_args__ = (UniqueConstraint("user_id", "customer_id", name="uq_dispatch_merchant_customer"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id", ondelete="CASCADE"))
    pickup_address: Mapped[str | None] = mapped_column(String(200))
    default_fee: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    # Invoice this merchant every Monday for last week's unbilled delivery fees.
    auto_invoice: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Last Sunday (Lagos) covered by the weekly invoice; keeps the weekly run idempotent.
    auto_invoiced_through: Mapped[dt.date | None] = mapped_column(Date)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())


class DeliveryCash(Base):
    __tablename__ = "delivery_cash"
    __table_args__ = (
        Index("ix_delivery_cash_owner_collected", "user_id", "collected_at"),
        Index("ix_delivery_cash_merchant", "user_id", "merchant_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("storefront_request.id", ondelete="CASCADE"), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    merchant_id: Mapped[int | None] = mapped_column(ForeignKey("dispatch_merchant.id", ondelete="SET NULL"))
    # NULL: not cash on delivery (a merchant delivery may only carry a fee).
    cod_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    delivery_fee: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    collected_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    collected_method: Mapped[str | None] = mapped_column(String(10))
    collected_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Who collected, kept even if the rider link later goes to someone else.
    collected_rider_name: Mapped[str | None] = mapped_column(String(100))
    collected_rider_phone: Mapped[str | None] = mapped_column(String(20))
    # Part of the collection recorded as a payment on the order's invoice (own sales only).
    recorded_payment: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    # Merchant deliveries: ``source_message_key`` of the SuoOps invoice that billed this fee
    # to the merchant. Unbilled while NULL or while that invoice is missing or cancelled.
    fee_invoice_key: Mapped[str | None] = mapped_column(String(64))
    # Merchant deliveries with cash on delivery: ``source_message_key`` of the receiver's invoice for
    # the COD amount (sent to them; the rider's cash settles it). No COD collection without it.
    cod_invoice_key: Mapped[str | None] = mapped_column(String(64))
    code_hash: Mapped[str | None] = mapped_column(String(64))
    code_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    code_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    code_verified_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())


class RiderHandover(Base):
    __tablename__ = "rider_handover"
    __table_args__ = (Index("ix_rider_handover_owner_day", "user_id", "day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    # Rider phone digits, or "name:<lowercase name>" when there is no phone.
    rider_key: Mapped[str] = mapped_column(String(110))
    rider_name: Mapped[str | None] = mapped_column(String(100))
    day: Mapped[dt.date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    method: Mapped[str] = mapped_column(String(10))
    note: Mapped[str | None] = mapped_column(String(200))
    recorded_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())
