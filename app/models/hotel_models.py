"""Hotel and shortlet operations on top of Stays.

- ``StayRoom``: a named room (e.g. "101") inside a stay unit type that has
  ``units_available`` N. Rooms are optional. A room's housekeeping status runs
  dirty → cleaning → clean → ready; ``out_of_order`` takes it off sale for a date range.
- ``StayBookingRoom``: which room(s) a booking is in (one row per room).
- ``StayUnitSettings``: per-unit price rules, long-stay discounts, deposit/balance
  terms and the guest-ID check. Reached as ``Product.stay_settings``.
- ``StayGuestRegister``: the digital guest register (owner-only, ID number encrypted).
- ``StayGuestFlag``: a private host note about a guest, matched by phone or email.
- ``StayHousekeepingTask``: a cleaning task created after each check-out.
- ``StayNightlyReport``: one row per owner per night, so the nightly report is sent once.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, backref, mapped_column, relationship

from app.db.base_class import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


ROOM_STATUSES = ("dirty", "cleaning", "clean", "ready", "out_of_order")


class StayRoom(Base):
    __tablename__ = "stay_room"
    __table_args__ = (UniqueConstraint("product_id", "name", name="uq_stay_room_product_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(20))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(16), default="ready", server_default="ready")
    # Out of order for nights [out_of_order_from, out_of_order_until); no end date = until fixed.
    out_of_order_reason: Mapped[str | None] = mapped_column(String(200))
    out_of_order_from: Mapped[dt.date | None] = mapped_column(Date)
    out_of_order_until: Mapped[dt.date | None] = mapped_column(Date)
    status_updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    status_updated_by: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())


class StayBookingRoom(Base):
    __tablename__ = "stay_booking_room"
    __table_args__ = (UniqueConstraint("booking_id", "room_id", name="uq_stay_booking_room"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("stay_booking.id", ondelete="CASCADE"), index=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("stay_room.id", ondelete="CASCADE"), index=True)
    assigned_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    assigned_by: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))

    room = relationship("StayRoom")


class StayUnitSettings(Base):
    __tablename__ = "stay_unit_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id", ondelete="CASCADE"), unique=True)
    # [{"label": "Christmas", "start_date": "2026-12-20", "end_date": "2027-01-02",
    #   "nightly_price": "80000.00", "weekend_price": null}]; end_date is the LAST night (inclusive).
    price_rules: Mapped[list[dict]] = mapped_column(JSON, default=list)
    # [{"min_nights": 7, "percent": 10}]; the biggest tier the stay qualifies for applies.
    long_stay_discounts: Mapped[list[dict]] = mapped_column(JSON, default=list)
    deposit_percent: Mapped[int | None] = mapped_column(Integer)
    balance_due_hours: Mapped[int | None] = mapped_column(Integer)
    require_guest_id: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, server_default=func.now(),
    )

    product = relationship("Product", backref=backref("stay_settings", uselist=False, passive_deletes=True))


class StayGuestRegister(Base):
    """One guest register entry. Owner-only; never on a public page. ``id_number`` is encrypted."""

    __tablename__ = "stay_guest_register"
    __table_args__ = (Index("ix_stay_guest_register_owner_arrival", "user_id", "arrival_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("stay_booking.id", ondelete="SET NULL"), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("product.id", ondelete="SET NULL"))
    room_id: Mapped[int | None] = mapped_column(ForeignKey("stay_room.id", ondelete="SET NULL"))
    full_name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(24))
    id_type: Mapped[str] = mapped_column(String(20))
    id_number_enc: Mapped[str | None] = mapped_column(Text)
    id_photo_key: Mapped[str | None] = mapped_column(String(300))
    id_photo_type: Mapped[str | None] = mapped_column(String(40))
    nationality: Mapped[str | None] = mapped_column(String(60))
    arriving_from: Mapped[str | None] = mapped_column(String(120))
    next_destination: Mapped[str | None] = mapped_column(String(120))
    guests_count: Mapped[int] = mapped_column(Integer, default=1)
    arrival_date: Mapped[dt.date] = mapped_column(Date)
    departure_date: Mapped[dt.date | None] = mapped_column(Date)
    signature_name: Mapped[str | None] = mapped_column(String(120))
    consent_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())


class StayGuestFlag(Base):
    """A private host note about a guest (late checkout, damage, noise...)."""

    __tablename__ = "stay_guest_flag"
    __table_args__ = (
        Index("ix_stay_guest_flag_owner_phone", "user_id", "phone_digits"),
        Index("ix_stay_guest_flag_owner_email", "user_id", "email"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("stay_booking.id", ondelete="SET NULL"))
    guest_name: Mapped[str | None] = mapped_column(String(120))
    phone_digits: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(255))
    reason: Mapped[str] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())


class StayHousekeepingTask(Base):
    __tablename__ = "stay_housekeeping_task"
    __table_args__ = (Index("ix_stay_housekeeping_owner_status", "user_id", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id", ondelete="CASCADE"))
    room_id: Mapped[int | None] = mapped_column(ForeignKey("stay_room.id", ondelete="SET NULL"))
    # One cleaning task per check-out.
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("stay_booking.id", ondelete="SET NULL"), unique=True)
    status: Mapped[str] = mapped_column(String(10), default="open", server_default="open")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())
    done_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    done_by: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))


class StayNightlyReport(Base):
    __tablename__ = "stay_nightly_report"
    __table_args__ = (UniqueConstraint("user_id", "report_date", name="uq_stay_nightly_report"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    report_date: Mapped[dt.date] = mapped_column(Date)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
