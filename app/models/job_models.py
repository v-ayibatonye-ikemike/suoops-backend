"""Job cards (items a customer leaves with the business) and quotes (estimates before work).

A ``JobCard`` logs one item left for repair or service: a car at a mechanic, a phone, shoes,
clothes at a laundry, a generator. It gets a per-business tag number, a private status link
for the customer (``public_token``) and a timestamped history of its stages.

A ``Quote`` is an itemised estimate (parts / labour / other). The customer approves or
declines it on a private link; an approved quote becomes an invoice in one tap. A quote
can stand alone (caterers, event planners) or belong to a job card.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base_class import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class JobCard(Base):
    __tablename__ = "job_card"
    __table_args__ = (
        UniqueConstraint("user_id", "tag_number", name="uq_job_card_tag"),
        Index("ix_job_card_owner_status", "user_id", "status"),
        Index("ix_job_card_owner_contact", "user_id", "contact_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    # Sequential per business; shown as JC-0001.
    tag_number: Mapped[int] = mapped_column(Integer)
    customer_name: Mapped[str] = mapped_column(String(100))
    customer_phone: Mapped[str | None] = mapped_column(String(20))
    customer_email: Mapped[str | None] = mapped_column(String(255))
    # Normalised phone (or lower-cased email): matches CustomerMeasurement notes and past jobs.
    contact_key: Mapped[str | None] = mapped_column(String(255))
    # "vehicle", "phone", "shoes", "clothes", "generator"... free text, lower case.
    item_type: Mapped[str] = mapped_column(String(30), default="other")
    item_description: Mapped[str] = mapped_column(String(200))
    item_count: Mapped[int | None] = mapped_column(Integer)
    # [{"name": "Plate number", "value": "ABC123XY"}, ...]; searchable copy in job_card_identifier.
    identifiers: Mapped[list[dict]] = mapped_column(JSON, default=list)
    complaint: Mapped[str | None] = mapped_column(Text)
    condition_notes: Mapped[str | None] = mapped_column(Text)
    promised_date: Mapped[dt.date | None] = mapped_column(Date)
    assigned_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    # received → diagnosing → awaiting_approval → in_progress → ready → collected (or cancelled).
    status: Mapped[str] = mapped_column(String(20), default="received", server_default="received")
    status_changed_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    public_token: Mapped[str] = mapped_column(String(64), unique=True)
    ready_notified_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    events: Mapped[list[JobCardEvent]] = relationship(
        "JobCardEvent", order_by="JobCardEvent.id", cascade="all, delete-orphan", back_populates="job",
    )


class JobCardIdentifier(Base):
    """Searchable copy of a job's identifiers, e.g. every job for plate ABC123."""

    __tablename__ = "job_card_identifier"
    __table_args__ = (Index("ix_job_card_identifier_lookup", "user_id", "value_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job_card.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(40))
    # Upper case letters and digits only, so "abc-123 xy" matches "ABC123XY".
    value_key: Mapped[str] = mapped_column(String(80))


class JobCardEvent(Base):
    """One stage change or note in a job's history."""

    __tablename__ = "job_card_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job_card.id", ondelete="CASCADE"), index=True)
    from_status: Mapped[str | None] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20))
    # Internal note; never shown on the customer's page.
    note: Mapped[str | None] = mapped_column(String(300))
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())

    job: Mapped[JobCard] = relationship("JobCard", back_populates="events")


class JobCardPhoto(Base):
    """An intake photo: re-encoded WebP without metadata, private to the business."""

    __tablename__ = "job_card_photo"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job_card.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    data: Mapped[str] = mapped_column(Text, deferred=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())


class Quote(Base):
    __tablename__ = "quote"
    __table_args__ = (
        UniqueConstraint("user_id", "quote_number", name="uq_quote_number"),
        Index("ix_quote_owner_status", "user_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    # Sequential per business; shown as Q-0001.
    quote_number: Mapped[int] = mapped_column(Integer)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("job_card.id", ondelete="SET NULL"), index=True)
    customer_name: Mapped[str] = mapped_column(String(100))
    customer_phone: Mapped[str | None] = mapped_column(String(20))
    customer_email: Mapped[str | None] = mapped_column(String(255))
    title: Mapped[str | None] = mapped_column(String(200))
    # [{"description", "kind": "parts"|"labour"|"other", "quantity", "unit_price", "customer_supplied"}]
    lines: Mapped[list[dict]] = mapped_column(JSON, default=list)
    total: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    notes: Mapped[str | None] = mapped_column(Text)
    valid_until: Mapped[dt.date | None] = mapped_column(Date)
    # draft → sent → approved | declined → invoiced; or cancelled.
    status: Mapped[str] = mapped_column(String(12), default="draft", server_default="draft")
    public_token: Mapped[str] = mapped_column(String(64), unique=True)
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # "customer" (on the link) or "business" (recorded by the business, e.g. approved on a call).
    decided_by: Mapped[str | None] = mapped_column(String(10))
    decision_note: Mapped[str | None] = mapped_column(String(300))
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoice.id", ondelete="SET NULL"))
    # Deposit conversions go through a logged order so the balance invoice can follow.
    storefront_request_id: Mapped[int | None] = mapped_column(
        ForeignKey("storefront_request.id", ondelete="SET NULL"),
    )
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now())
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    job: Mapped[JobCard | None] = relationship("JobCard")
    invoice = relationship("Invoice", foreign_keys=[invoice_id])
    storefront_request = relationship("StorefrontRequest", foreign_keys=[storefront_request_id])
