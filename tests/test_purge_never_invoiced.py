import datetime as dt
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path

from app.db.session import SessionLocal
from app.models import models

_spec = importlib.util.spec_from_file_location(
    "purge_never_invoiced", Path(__file__).resolve().parents[1] / "scripts" / "purge_never_invoiced.py"
)
purge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(purge)


def _user(db, n, *, age_hours, **kw):
    u = models.User(
        name=f"Never {n}",
        phone=f"+23471{n:08d}",
        created_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=age_hours),
        **kw,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _invoice(db, user, n, status):
    cust = models.Customer(name="C", phone=f"+23480{n:08d}")
    db.add(cust)
    db.commit()
    db.add(
        models.Invoice(
            invoice_id=f"INV-NEVER-{n}",
            issuer_id=user.id,
            customer_id=cust.id,
            amount=Decimal("1000"),
            status=status,
            invoice_type="revenue" if status != "expense_draft" else "expense",
        )
    )
    db.commit()


def _run(monkeypatch, *args):
    # Very high age floor isolates this test's backdated users from other tests' data.
    monkeypatch.setattr(sys, "argv", ["purge_never_invoiced.py", "--min-age-hours", "10000", *args])
    return purge.main()


def test_purge_never_invoiced_safety_rails(monkeypatch):
    db = SessionLocal()
    old = 20000
    idle = _user(db, 92001, age_hours=old)
    draft_only = _user(db, 92002, age_hours=old)
    _invoice(db, draft_only, 92002, "expense_draft")
    invoiced = _user(db, 92003, age_hours=old)
    _invoice(db, invoiced, 92003, "pending")
    fresh = _user(db, 92004, age_hours=1)
    topped_up = _user(db, 92005, age_hours=old, wallet_balance_kobo=500_000)
    staff = _user(db, 92006, age_hours=old, role="admin")
    ids = {u.id for u in (idle, draft_only, invoiced, fresh, topped_up, staff)}
    expected_deleted = {idle.id, draft_only.id}
    db.close()

    def remaining():
        s = SessionLocal()
        try:
            return {uid for (uid,) in s.query(models.User.id).filter(models.User.id.in_(ids)).all()}
        finally:
            s.close()

    assert _run(monkeypatch) == 0
    assert remaining() == ids  # dry run deletes nothing
    assert _run(monkeypatch, "--execute", "--expect", "99") == 2
    assert remaining() == ids  # count mismatch aborts
    assert _run(monkeypatch, "--execute", "--expect", "2") == 0
    assert remaining() == ids - expected_deleted
