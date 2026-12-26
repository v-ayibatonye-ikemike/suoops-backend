import datetime as dt
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path

from app.db.session import SessionLocal
from app.models import models

_spec = importlib.util.spec_from_file_location(
    "purge_unverified_users", Path(__file__).resolve().parents[1] / "scripts" / "purge_unverified_users.py"
)
purge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(purge)


def _user(db, n, *, verified, age_hours):
    u = models.User(
        name=f"Purge {n}",
        phone=f"+23470{n:08d}",
        phone_verified=verified,
        created_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=age_hours),
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _run(monkeypatch, *args):
    # Very high age floor isolates this test's backdated users from other tests' data.
    monkeypatch.setattr(sys, "argv", ["purge_unverified_users.py", "--min-age-hours", "10000", *args])
    return purge.main()


def test_purge_unverified_users_safety_rails(monkeypatch):
    db = SessionLocal()
    verified = _user(db, 91001, verified=True, age_hours=20000)
    stale = _user(db, 91002, verified=False, age_hours=20000)
    fresh = _user(db, 91003, verified=False, age_hours=1)
    with_invoice = _user(db, 91004, verified=False, age_hours=20000)
    cust = models.Customer(name="C", phone="+2348000091004")
    db.add(cust)
    db.commit()
    db.add(
        models.Invoice(
            invoice_id="INV-PURGE-1",
            issuer_id=with_invoice.id,
            customer_id=cust.id,
            amount=Decimal("1000"),
            status="pending",
            invoice_type="revenue",
        )
    )
    db.commit()
    ids = {u.id for u in (verified, stale, fresh, with_invoice)}
    db.close()

    def remaining():
        s = SessionLocal()
        try:
            return {i for (i,) in s.query(models.User.id).filter(models.User.id.in_(ids))}
        finally:
            s.close()

    assert _run(monkeypatch) == 0  # dry run
    assert _run(monkeypatch, "--execute", "--expect", "5") == 2  # count mismatch aborts
    assert remaining() == ids

    assert _run(monkeypatch, "--execute", "--expect", "1") == 0
    assert remaining() == {verified.id, fresh.id, with_invoice.id}
