"""Append-only wallet ledger and financial integrity alerts.

Every change to ``User.wallet_balance_kobo`` is recorded as a ``WalletEntry``.
Code should change balances through :func:`adjust` so each entry carries a
reason and, where one exists, a unique reference that blocks double credits or
double charges. A flush listener records any ORM balance change made without
``adjust`` as ``unattributed`` so reconciliation surfaces it instead of losing it.
Bulk SQL updates bypass the ORM and must add their own entry.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, event, inspect
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.db.base_class import Base
from app.models.models import User, utcnow

UNATTRIBUTED = "unattributed"
_PENDING = "_wallet_pending"


class WalletEntry(Base):
    __tablename__ = "wallet_entry"
    __table_args__ = (
        UniqueConstraint("kind", "reference", name="uq_wallet_entry_kind_reference"),
        Index("ix_wallet_entry_user_id_id", "user_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(40))
    reference: Mapped[str | None] = mapped_column(String(120))
    note: Mapped[str | None] = mapped_column(String(255))
    admin_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship("User")


class IntegrityAlert(Base):
    """One open finding per (check, subject); re-detection reopens it."""

    __tablename__ = "integrity_alert"
    __table_args__ = (UniqueConstraint("check", "subject", name="uq_integrity_alert_check_subject"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    check: Mapped[str] = mapped_column(String(40))
    subject: Mapped[str] = mapped_column(String(120))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    amount_kobo: Mapped[int | None] = mapped_column(BigInteger)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    first_seen_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[int | None] = mapped_column(Integer)
    resolution_note: Mapped[str | None] = mapped_column(String(500))


def adjust(
    user: User, delta_kobo: int, kind: str, *, reference: str | None = None,
    note: str | None = None, admin_id: int | None = None,
) -> None:
    """Change a wallet balance and record why. ``reference`` must be unique per kind."""
    if kind == UNATTRIBUTED:
        raise ValueError("Choose a specific wallet entry kind.")
    delta = int(delta_kobo)
    if delta == 0:
        return
    user.wallet_balance_kobo = int(user.wallet_balance_kobo or 0) + delta
    user.__dict__.setdefault(_PENDING, []).append((delta, kind, reference, note, admin_id))


def _before_flush(session: Session, _context, _instances) -> None:
    for user in [*session.new, *session.dirty]:
        if not isinstance(user, User):
            continue
        pending = user.__dict__.pop(_PENDING, [])
        if user in session.new:
            if user.wallet_balance_kobo is None:
                user.wallet_balance_kobo = User.__table__.c.wallet_balance_kobo.default.arg
            opening = int(user.wallet_balance_kobo) - sum(item[0] for item in pending)
            if opening:
                session.add(WalletEntry(user=user, amount_kobo=opening, kind="signup_grant"))
        else:
            history = inspect(user).attrs.wallet_balance_kobo.history
            if not history.has_changes():
                continue
            if history.deleted:
                before = int(history.deleted[0] or 0)
            else:
                with session.no_autoflush:
                    before = int(session.query(User.wallet_balance_kobo).filter(User.id == user.id).scalar() or 0)
            remainder = int(user.wallet_balance_kobo or 0) - before - sum(item[0] for item in pending)
            if remainder:
                session.add(WalletEntry(user=user, amount_kobo=remainder, kind=UNATTRIBUTED))
        for delta, kind, reference, note, admin_id in pending:
            session.add(WalletEntry(
                user=user, amount_kobo=delta, kind=kind, reference=reference, note=note, admin_id=admin_id,
            ))


def _discard_pending(session: Session, _previous_transaction) -> None:
    for obj in [*session.identity_map.values(), *session.new]:
        if isinstance(obj, User):
            obj.__dict__.pop(_PENDING, None)


event.listen(Session, "before_flush", _before_flush)
event.listen(Session, "after_soft_rollback", _discard_pending)
