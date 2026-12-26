#!/usr/bin/env python3
"""Delete accounts that never verified their phone (``phone_verified = False``).

"Verified" here is the same definition the admin dashboard uses for its
verified-user count. Deletion goes through AccountDeletionService, so related
data, Brevo contacts and the audit trail are handled exactly like an admin purge.

Dry run by default — nothing is deleted until you pass --execute. Run it on the
production VPS, inside the api container (take a backup first):

    cd /opt/suoops/suoops-backend/deploy/vps
    sudo systemctl start suoops-backup.service
    docker compose exec -T api python scripts/purge_unverified_users.py
    docker compose exec -T api python scripts/purge_unverified_users.py --execute --expect 33

Safety rails:
  * --min-age-hours (default 24): skips people who are mid-signup right now.
  * Users on a paid plan or with any invoices are skipped unless
    --include-active is passed (they may be real customers on email/OAuth login).
  * --expect N aborts if the number of candidates isn't exactly N.
  * Sellers with money still in escrow are always refused by the service.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys

from sqlalchemy import func
from zoneinfo import ZoneInfo

from app.db.session import SessionLocal
from app.models.models import Invoice, SubscriptionPlan, User
from app.services.account_deletion_service import AccountDeletionService

WAT = ZoneInfo("Africa/Lagos")


def _wat(ts: dt.datetime | None) -> str:
    if ts is None:
        return "—"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    return ts.astimezone(WAT).strftime("%Y-%m-%d %H:%M WAT")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--execute", action="store_true", help="Actually delete (default is a dry run)")
    parser.add_argument("--expect", type=int, help="Abort unless exactly this many users would be deleted")
    parser.add_argument("--min-age-hours", type=float, default=24, help="Only delete accounts older than this")
    parser.add_argument(
        "--include-active", action="store_true", help="Also delete paid-plan users / users with invoices"
    )
    args = parser.parse_args()

    db = SessionLocal()
    try:
        now = dt.datetime.now(dt.timezone.utc)
        cutoff = now - dt.timedelta(hours=args.min_age_hours)

        total = db.query(func.count(User.id)).scalar() or 0
        verified = db.query(func.count(User.id)).filter(User.phone_verified.is_(True)).scalar() or 0
        print(f"Now: {_wat(now)}")
        print(f"Users: {total} total · {verified} verified · {total - verified} unverified\n")

        invoice_counts = dict(
            db.query(Invoice.issuer_id, func.count(Invoice.id))
            .join(User, User.id == Invoice.issuer_id)
            .filter(User.phone_verified.is_(False))
            .group_by(Invoice.issuer_id)
            .all()
        )
        unverified = db.query(User).filter(User.phone_verified.is_(False)).order_by(User.created_at).all()

        candidates: list[User] = []
        skipped: list[tuple[User, str]] = []
        for u in unverified:
            created = u.created_at if u.created_at.tzinfo else u.created_at.replace(tzinfo=dt.timezone.utc)
            n_inv = invoice_counts.get(u.id, 0)
            if created > cutoff:
                skipped.append((u, f"signed up < {args.min_age_hours:g}h ago"))
            elif not args.include_active and u.plan != SubscriptionPlan.FREE:
                skipped.append((u, f"paid plan ({u.plan.value})"))
            elif not args.include_active and n_inv > 0:
                skipped.append((u, f"{n_inv} invoice(s)"))
            else:
                candidates.append(u)

        print(f"{'ID':>6}  {'Signed up':<21} {'Last login':<21} {'Inv':>4}  Name / contact")
        for u in candidates:
            contact = u.email or u.phone or "—"
            print(
                f"{u.id:>6}  {_wat(u.created_at):<21} {_wat(u.last_login):<21} "
                f"{invoice_counts.get(u.id, 0):>4}  {u.business_name or u.name or '—'} <{contact}>"
            )
        if skipped:
            print(f"\nSkipped {len(skipped)}:")
            for u, reason in skipped:
                print(f"  #{u.id} {u.business_name or u.name or '—'} <{u.email or u.phone or '—'}> — {reason}")

        print(f"\nWould delete: {len(candidates)}")
        if args.expect is not None and len(candidates) != args.expect:
            print(f"ABORT: expected {args.expect}, found {len(candidates)}. Nothing deleted.")
            return 2
        if not args.execute:
            print("Dry run — re-run with --execute (and --expect N) to delete.")
            return 0

        service = AccountDeletionService(db)
        deleted, failed = 0, 0
        for u in candidates:
            uid = u.id
            try:
                service.delete_account(user_id=uid, deleted_by_user_id=None)
                deleted += 1
            except Exception as e:  # noqa: BLE001 — includes AccountDeletionBlockedError (escrow)
                db.rollback()
                failed += 1
                print(f"  FAILED #{uid}: {e}")

        remaining = db.query(func.count(User.id)).scalar() or 0
        print(f"\nDeleted {deleted}, failed {failed}. Users remaining: {remaining}")
        return 0 if failed == 0 else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
