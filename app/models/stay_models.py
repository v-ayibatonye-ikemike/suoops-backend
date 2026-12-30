"""Stays: date bookings of rentable units (shortlet apartments, hotel rooms).

A unit is a ``Product`` with ``fulfilment_type="stay"``. Nights are Lagos dates in
``[check_in, check_out)``. ``StayBooking`` keeps one booking's dates, price
breakdown, caution-fee settlement and one-off message timestamps; it links to
the buyer's ``StorefrontRequest`` (tracking link, contact) and to the invoice
whose payment secures it.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base_class import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class StayBooking(Base):
    __tablename__ = "stay_booking"
    __table_args__ = (
        Index("ix_stay_booking_product_dates", "product_id", "check_in", "check_out"),
        Index("ix_stay_booking_owner_dates", "user_id", "check_in"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id", ondelete="CASCADE"))
    request_id: Mapped[int | None] = mapped_column(
        ForeignKey("storefront_request.id", ondelete="CASCADE"), unique=True,
    )
    check_in: Mapped[dt.date] = mapped_column(Date)
    check_out: Mapped[dt.date] = mapped_column(Date)
    guests: Mapped[int] = mapped_column(Integer, default=1)
    units: Mapped[int] = mapped_column(Integer, default=1)
    # [{"date": "2026-01-10", "price": "50000.00", "weekend": false}, ...] per unit.
    nightly: Mapped[list[dict]] = mapped_column(JSON, default=list)
    nights_total: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    cleaning_fee: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=0)
    caution_fee: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=0)
    # "active" holds dates while held/secured; "cancelled" (host, declined or cancelled invoice)
    # and "expired" (unpaid hold whose check-in passed) release them and leave the sweeps.
    status: Mapped[str] = mapped_column(String(12), default="active", server_default="active")
    # "store" (guest booked on the storefront) or "seller" (logged from a DM/call).
    source: Mapped[str] = mapped_column(String(10), default="store", server_default="store")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())
    # Unpaid bookings hold their dates for stays.STAY_HOLD after this; refreshed at payment start.
    held_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # Set once the payment the seller requires (full or deposit) is confirmed, or when
    # the seller logs a confirmed booking. Secured bookings hold dates indefinitely.
    secured_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when a payment landed after the hold lapsed and the dates had been taken meanwhile.
    # The payment is kept; the host must resolve it before the guest gets the address.
    overbooked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Caution fee: held -> refunded | partly_refunded | kept. None when no caution fee.
    caution_status: Mapped[str | None] = mapped_column(String(16))
    caution_deducted: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    caution_reason: Mapped[str | None] = mapped_column(String(300))
    caution_settled_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # One-off automation timestamps (set even when nothing could be delivered).
    ack_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    hold_reminder_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    checkin_pack_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    pre_arrival_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    checkout_reminder_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    thanks_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    caution_reminder_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Front desk (see hotel_models / services.hotel).
    checked_in_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    checked_out_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Guest ID check before the address goes out: None (not needed) | required | submitted
    # | approved | rejected. The file is private (object key, served to the owner only).
    id_status: Mapped[str | None] = mapped_column(String(12))
    id_file_key: Mapped[str | None] = mapped_column(String(300))
    id_file_type: Mapped[str | None] = mapped_column(String(40))
    id_uploaded_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    id_reviewed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    id_note: Mapped[str | None] = mapped_column(String(200))
    id_request_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Balance-before-arrival reminders (each sent once).
    balance_nudge_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    balance_reminder_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    balance_overdue_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Balance invoice created automatically after the deposit was paid (claimed once).
    balance_auto_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    balance_waived_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Invoice numbers raised for stay extensions: ["INV-...", ...].
    extra_invoice_ids: Mapped[list[str] | None] = mapped_column(JSON)

    product = relationship("Product")
    request = relationship("StorefrontRequest")
    rooms = relationship("StayBookingRoom", cascade="all, delete-orphan", passive_deletes=True)


class StayBlock(Base):
    """Nights a unit can't be booked: owner-blocked or imported from an external calendar."""

    __tablename__ = "stay_block"
    __table_args__ = (Index("ix_stay_block_product_dates", "product_id", "start_date", "end_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id", ondelete="CASCADE"))
    # Nights [start_date, end_date).
    start_date: Mapped[dt.date] = mapped_column(Date)
    end_date: Mapped[dt.date] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(String(200))
    # Units taken each night; None closes every unit (owner blocks default to this).
    units: Mapped[int | None] = mapped_column(Integer)
    # iCal UID of an imported event, for reference only.
    uid: Mapped[str | None] = mapped_column(String(255))
    # Set for imported events; replaced wholesale on each successful sync of the source.
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("stay_calendar_source.id", ondelete="CASCADE"), index=True,
    )
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())


class StayCalendarSource(Base):
    """An external iCal feed (Airbnb, Booking.com, VRBO...) imported as blocked nights."""

    __tablename__ = "stay_calendar_source"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id", ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(Text)
    label: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())
    last_synced_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(300))
    event_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


from app.models import hotel_models  # noqa: E402,F401  (register hotel tables)
