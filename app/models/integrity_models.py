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
    # Signed part of amount_kobo that moved the promo (non-cash) sub-balance.
    promo_kobo: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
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


# Credits that are SuoOps value, not money the business paid in. They land in the
# promo sub-balance: spendable on invoice fees (spent first) but never counted as
# real revenue for referral rewards and never paid out.
PROMO_CREDIT_KINDS = frozenset({
    "signup_grant", "referral_bonus", "referral_credit", "concierge_credit", "admin_credit",
})


def real_balance_kobo(user: User) -> int:
    """Money the business actually paid in (total wallet minus promo credit)."""
    return int(user.wallet_balance_kobo or 0) - int(user.wallet_promo_kobo or 0)


def adjust(
    user: User, delta_kobo: int, kind: str, *, reference: str | None = None,
    note: str | None = None, admin_id: int | None = None, promo: bool | int | None = None,
) -> None:
    """Change a wallet balance and record why. ``reference`` must be unique per kind.

    ``promo`` controls the non-cash part of a credit: ``True`` = all promo, ``False`` = all
    real, an int = that many kobo are promo (e.g. releasing a hold restores its promo
    part), ``None`` = promo when ``kind`` is in ``PROMO_CREDIT_KINDS``. Debits spend real
    money first, then promo; invoice fees (charged in ``quota``) spend promo first.
    """
    if kind == UNATTRIBUTED:
        raise ValueError("Choose a specific wallet entry kind.")
    delta = int(delta_kobo)
    if delta == 0:
        return
    promo_now = max(int(user.wallet_promo_kobo or 0), 0)
    if delta > 0:
        if promo is True:
            part = delta
        elif promo is False or promo is None and kind not in PROMO_CREDIT_KINDS:
            part = 0
        elif promo is None:
            part = delta
        else:
            part = min(max(int(promo), 0), delta)
    else:
        real_now = int(user.wallet_balance_kobo or 0) - promo_now
        part = -min(promo_now, max(0, -delta - max(real_now, 0)))
    user.wallet_balance_kobo = int(user.wallet_balance_kobo or 0) + delta
    user.wallet_promo_kobo = promo_now + part
    user.__dict__.setdefault(_PENDING, []).append((delta, kind, reference, note, admin_id, part))


def debited_promo_kobo(session: Session, kinds: tuple[str, ...], reference: str) -> int:
    """Promo kobo spent by earlier debits with ``reference``, so a refund/release can restore it."""
    from sqlalchemy import func

    spent = session.query(func.coalesce(func.sum(WalletEntry.promo_kobo), 0)).filter(
        WalletEntry.kind.in_(kinds), WalletEntry.reference == reference, WalletEntry.promo_kobo < 0,
    ).scalar()
    return -int(spent or 0)


def _clamp_promo(user: User) -> None:
    total = max(int(user.wallet_balance_kobo or 0), 0)
    user.wallet_promo_kobo = min(max(int(user.wallet_promo_kobo or 0), 0), total)


def _before_flush(session: Session, _context, _instances) -> None:
    for user in [*session.new, *session.dirty]:
        if not isinstance(user, User):
            continue
        pending = user.__dict__.pop(_PENDING, [])
        if user in session.new:
            default_grant = user.wallet_balance_kobo is None
            if default_grant:
                user.wallet_balance_kobo = User.__table__.c.wallet_balance_kobo.default.arg
            opening = int(user.wallet_balance_kobo) - sum(item[0] for item in pending)
            if opening:
                # The automatic new-account grant is promo; an explicit opening balance is not.
                grant_promo = opening if default_grant and opening > 0 else 0
                user.wallet_promo_kobo = int(user.wallet_promo_kobo or 0) + grant_promo
                session.add(WalletEntry(
                    user=user, amount_kobo=opening, kind="signup_grant", promo_kobo=grant_promo,
                ))
            _clamp_promo(user)
        else:
            history = inspect(user).attrs.wallet_balance_kobo.history
            if not history.has_changes():
                if inspect(user).attrs.wallet_promo_kobo.history.has_changes():
                    _clamp_promo(user)
                continue
            if history.deleted:
                before = int(history.deleted[0] or 0)
            else:
                with session.no_autoflush:
                    before = int(session.query(User.wallet_balance_kobo).filter(User.id == user.id).scalar() or 0)
            remainder = int(user.wallet_balance_kobo or 0) - before - sum(item[0] for item in pending)
            if remainder:
                session.add(WalletEntry(user=user, amount_kobo=remainder, kind=UNATTRIBUTED))
            _clamp_promo(user)
        for delta, kind, reference, note, admin_id, part in pending:
            session.add(WalletEntry(
                user=user, amount_kobo=delta, kind=kind, reference=reference, note=note, admin_id=admin_id,
                promo_kobo=part,
            ))


def _discard_pending(session: Session, _previous_transaction) -> None:
    for obj in [*session.identity_map.values(), *session.new]:
        if isinstance(obj, User):
            obj.__dict__.pop(_PENDING, None)


event.listen(Session, "before_flush", _before_flush)
event.listen(Session, "after_soft_rollback", _discard_pending)
