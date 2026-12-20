import datetime as dt
from decimal import Decimal

from app.api.main import app
from app.api.routes_admin_auth import get_current_admin
from app.api.routes_admin_share import share_window
from app.models import models

UTC = dt.timezone.utc


def test_windows_cover_completed_and_current_periods_in_lagos_time():
    # 23:30 UTC on Sunday 31 May is already Monday 1 June in Lagos.
    now = dt.datetime(2026, 5, 31, 23, 30, tzinfo=UTC)
    week = share_window("week", "last", now)
    assert (week["title"], week["start"], week["end"]) == (
        "Week of 25 – 31 May 2026", dt.datetime(2026, 5, 24, 23, tzinfo=UTC), dt.datetime(2026, 5, 31, 23, tzinfo=UTC),
    )
    month = share_window("month", "last", now)
    assert (month["title"], month["dates"], month["complete"]) == ("May 2026", "1 May – 31 May 2026", True)
    assert share_window("half", "last", now)["title"] == "H2 2025"
    assert share_window("year", "last", now)["dates"] == "1 Jan – 31 Dec 2025"
    current = share_window("half", "current", now)
    assert (current["title"], current["dates"], current["end"], current["complete"]) == (
        "H1 2026", "1 Jan – 1 Jun 2026", now, False,
    )
    across = share_window("week", "last", dt.datetime(2027, 1, 6, 12, tzinfo=UTC))
    assert across["title"] == "Week of 28 Dec 2026 – 3 Jan 2027"


def test_share_numbers_are_public_safe(client, db_session, monkeypatch):
    inside, outside = dt.datetime(2026, 11, 10, 12, tzinfo=UTC), dt.datetime(2026, 10, 30, 12, tzinfo=UTC)
    users = [models.User(name=f"Shop {i}", phone=f"+23480000000{i}", created_at=inside if i else outside)
             for i in range(3)]
    flagged = models.User(name="Flagged", phone="+2348000000099", created_at=inside, flagged_for_review=True)
    db_session.add_all([*users, flagged])
    db_session.flush()
    customer = models.Customer(name="Ada")
    db_session.add(customer)
    db_session.flush()

    created = []

    def invoice(user, **fields):
        created.append(user)
        values = {"invoice_id": f"INV-SHARE-{len(created)}",
                  "issuer_id": user.id, "customer_id": customer.id, "invoice_type": "revenue",
                  "status": "pending", "created_at": inside, **fields}
        db_session.add(models.Invoice(**values))

    invoice(users[0], amount=Decimal("50000"), status="paid", paid_at=inside)
    invoice(users[1], amount=Decimal("20000"))
    invoice(users[1], amount=Decimal("8000"), status="paid", paid_at=outside, created_at=outside)
    invoice(users[1], amount=Decimal("9000"), channel="storefront", status="paid", paid_at=inside)
    invoice(users[1], amount=Decimal("9000"), channel="storefront")
    invoice(users[2], amount=Decimal("3000"), invoice_type="expense", status="paid", due_date=inside)
    invoice(users[2], amount=Decimal("700"), invoice_type="expense", status="paid", due_date=inside,
            expense_flag_reason="duplicate")
    invoice(flagged, amount=Decimal("900000"), status="paid", paid_at=inside)
    db_session.add(models.StorefrontRequest(user_id=users[2].id, customer_name="Bola", amount=Decimal("4000"),
                                            lines=[], created_at=inside))
    db_session.commit()

    monkeypatch.setattr("app.api.routes_admin_share.share_window", lambda *a: {
        "period": "month", "complete": True, "title": "November 2026", "dates": "1 Nov – 30 Nov 2026",
        "start": dt.datetime(2026, 11, 1, tzinfo=UTC), "end": dt.datetime(2026, 12, 1, tzinfo=UTC),
    })
    app.dependency_overrides[get_current_admin] = lambda: users[0]
    try:
        body = client.get("/admin/metrics/share?period=month&which=last").json()
    finally:
        app.dependency_overrides.pop(get_current_admin, None)

    assert body["title"] == "November 2026"
    assert body["metrics"] == {
        "new_businesses": 2, "total_businesses": 3, "active_businesses": 2, "invoices": 4,
        "paid_value": 59000.0, "storefront_orders": 2, "expenses_tracked": 3000.0, "receipts": 2,
    }
    assert "commission" not in str(body)
