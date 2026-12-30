import datetime as dt
import socket
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models import models
from app.models.inventory_models import Product
from app.models.stay_models import StayBlock, StayBooking, StayCalendarSource
from app.models.team_models import Team, TeamMember
from app.services import business_niche, stay_automation, stay_calendar, stays
from app.services.tax_reporting.computations import compute_revenue_by_date_range
from app.services.tax_reporting.reporting_service import TaxReportingService
from tests.test_storefront_checkout_safety import manual_store  # noqa: F401

REQUESTS = "/public/store/teststore/requests"
INBOX = "/inventory/storefront/requests"


def _monday(weeks_ahead: int = 2) -> dt.date:
    today = stays.lagos_today()
    return today + dt.timedelta(days=(7 - today.weekday()) % 7 + 7 * weeks_ahead)


def _lagos(day: dt.date, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=stays.LAGOS).astimezone(dt.UTC)


def _make_unit(db, owner, **extra) -> Product:
    values = dict(
        user_id=owner.id, sku=f"STAY-{extra.get('name', 'A')}", name="2-bed apartment, Lekki",
        description="Lovely flat", image_url="http://img/flat.jpg", selling_price=Decimal("50000"),
        weekend_price=Decimal("70000"), fulfilment_type="stay", track_stock=False, is_active=True,
        units_available=1, min_nights=2, max_guests=4, cleaning_fee=Decimal("5000"),
        caution_fee=Decimal("20000"), house_rules="No parties", stay_address="12 Secret Close, Lekki",
        stay_directions="Blue gate", check_in_time="14:00", check_out_time="12:00",
    ) | extra
    unit = Product(**values)
    db.add(unit)
    db.commit()
    db.refresh(unit)
    return unit


@pytest.fixture
def stay_store(db_session, manual_store):  # noqa: F811
    owner, cake, _, notify = manual_store
    owner.business_niche = "stays"
    unit = _make_unit(db_session, owner)
    return owner, unit, cake, notify


def _request_payload(unit, check_in, check_out, guests=2, units=1, email="guest@example.com"):
    priced = stays.quote(unit, check_in, check_out, guests, units)
    return {
        "customer_name": "Guest", "customer_email": email,
        "items": [{"product_id": unit.id, "quantity": units}],
        "check_in": check_in.isoformat(), "check_out": check_out.isoformat(), "guests": guests,
        "expected_total_kobo": priced.as_dict()["total_kobo"],
    }


def _invoice(client, monkeypatch, request_id, **extra):
    monkeypatch.setattr(
        "app.services.notification_service.NotificationService.send_invoice_notification",
        AsyncMock(return_value={"email": True, "whatsapp": False}),
    )
    row = next(r for r in client.get(INBOX).json()["items"] if r["id"] == request_id)
    response = client.post("/invoices/", json={
        "customer_name": row["customer_name"], "customer_email": row["customer_email"],
        "amount": row["amount"], "lines": row["lines"], "storefront_request_id": row["id"], **extra,
    })
    return response


def _request_id(db, email="guest@example.com"):
    return db.query(models.StorefrontRequest).filter_by(customer_email=email).one().id


# ── Quotes and availability ───────────────────────────────────────────────────


def test_quote_prices_weekend_nights_fees_and_enforces_rules(db_session, stay_store):
    _, unit, _, _ = stay_store
    monday = _monday()
    priced = stays.quote(unit, monday + dt.timedelta(days=3), monday + dt.timedelta(days=7), 2)  # Thu→Mon
    assert [n["weekend"] for n in priced.nightly] == [False, True, True, False]
    assert priced.nights_total == Decimal("240000")
    assert priced.total == Decimal("265000")  # nights + cleaning 5k + caution 20k
    lines = priced.lines()
    assert lines[0]["description"].startswith("2-bed apartment, Lekki × 4 nights (")
    assert [line["description"] for line in lines[1:]] == [stays.CLEANING_LABEL, stays.CAUTION_LABEL]

    unit.units_available = 3
    two_units = stays.quote(unit, monday, monday + dt.timedelta(days=2), 7, 2)
    assert two_units.total == (Decimal("100000") + Decimal("25000")) * 2

    for ci, co, guests, message in [
        (monday, monday + dt.timedelta(days=1), 2, "minimum of 2 nights"),
        (monday, monday + dt.timedelta(days=3), 5, "at most 4 guests"),
        (stays.lagos_today() - dt.timedelta(days=1), monday, 2, "in the past"),
        (stays.lagos_today() + dt.timedelta(days=400), stays.lagos_today() + dt.timedelta(days=403), 2, "12 months"),
        (monday, monday, 2, "after check-in"),
    ]:
        with pytest.raises(stays.StayError, match=message):
            stays.quote(unit, ci, co, guests)
    unit.max_nights = 3
    with pytest.raises(stays.StayError, match="at most 3 nights"):
        stays.quote(unit, monday, monday + dt.timedelta(days=4), 2)


def test_availability_counts_units_holds_blocks_and_releases(db_session, stay_store):
    owner, unit, _, _ = stay_store
    unit.units_available = 2
    db_session.commit()
    monday = _monday()
    ci, co = monday, monday + dt.timedelta(days=3)
    now = stays.utcnow()

    first, _ = stays.reserve(db_session, owner, unit, ci, co, 2, now=now)
    stays.reserve(db_session, owner, unit, monday + dt.timedelta(days=2), monday + dt.timedelta(days=4), 2, now=now)
    db_session.commit()
    # Night 3 (Wed) is now full; Mon/Tue still have one unit left.
    assert stays.unavailable_dates(db_session, unit, stays.lagos_today(), now=now) == [monday + dt.timedelta(days=2)]
    with pytest.raises(stays.StayError) as clash:
        stays.reserve(db_session, owner, unit, monday + dt.timedelta(days=1), monday + dt.timedelta(days=3), 1, now=now)
    assert clash.value.status == 409
    assert stays.is_available(db_session, unit, ci, monday + dt.timedelta(days=2), 1, now)
    # Check-out day is free for the next guest (nights are [check_in, check_out)).
    assert stays.is_available(db_session, unit, monday + dt.timedelta(days=4), monday + dt.timedelta(days=6), 2, now)

    # Unpaid holds lapse after STAY_HOLD; cancelling releases at once.
    later = now + stays.STAY_HOLD + dt.timedelta(minutes=1)
    assert stays.is_available(db_session, unit, ci, co, 2, later)
    stays.cancel(db_session, first)
    db_session.commit()
    assert stays.is_available(db_session, unit, ci, co, 1, now)

    # An owner block closes every unit by default.
    db_session.add(StayBlock(user_id=owner.id, product_id=unit.id, start_date=co + dt.timedelta(days=5),
                             end_date=co + dt.timedelta(days=7), note="maintenance"))
    db_session.commit()
    assert not stays.is_available(db_session, unit, co + dt.timedelta(days=6), co + dt.timedelta(days=8), 1, now)


def test_invoice_status_decides_whether_a_booking_holds(db_session, stay_store):
    owner, unit, _, _ = stay_store
    monday = _monday()
    old = stays.utcnow() - dt.timedelta(hours=5)
    booking, _ = stays.reserve(db_session, owner, unit, monday, monday + dt.timedelta(days=2), 2, now=old)
    request = models.StorefrontRequest(user_id=owner.id, customer_name="G", amount=1, lines=[], status="invoiced")
    invoice = models.Invoice(invoice_id="STAY-INV-1", issuer_id=owner.id,
                             customer=models.Customer(name="Guest"), amount=Decimal("125000"), status="pending")
    db_session.add_all([request, invoice])
    db_session.flush()
    request.invoice_id = invoice.id
    booking.request_id = request.id
    db_session.commit()
    assert stays.booking_state(booking, request, invoice) == "expired"
    invoice.status = "awaiting_confirmation"
    assert stays.booking_state(booking, request, invoice) == "awaiting_confirmation"
    invoice.status = "paid"
    assert stays.booking_state(booking, request, invoice) == "secured"
    invoice.status = "cancelled"
    assert stays.booking_state(booking, request, invoice) == "cancelled"


def test_concurrent_checkout_rechecks_under_the_unit_lock(db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    monday = _monday()
    locks = []
    real_lock = stays.lock_product
    monkeypatch.setattr(stays, "lock_product", lambda db, o, p: locks.append(p) or real_lock(db, o, p))
    stays.reserve(db_session, owner, unit, monday, monday + dt.timedelta(days=2), 2)
    # The second request priced the same free dates before the first committed; under the lock it loses.
    with pytest.raises(stays.StayError) as lost:
        stays.reserve(db_session, owner, unit, monday, monday + dt.timedelta(days=2), 2)
    assert lost.value.status == 409 and locks == [unit.id, unit.id]


# ── Storefront request flow ───────────────────────────────────────────────────


def test_guest_books_dates_and_gets_the_address_only_after_paying(client, db_session, stay_store, monkeypatch):
    owner, unit, cake, notify = stay_store
    monday = _monday()
    ci, co = monday, monday + dt.timedelta(days=3)

    page = client.get("/public/store/teststore").json()
    assert page["business_niche"] == "stays"
    listed = next(p for p in page["products"] if p["id"] == unit.id)
    assert listed["stay"]["min_nights"] == 2 and "Secret" not in str(page) and "Blue gate" not in str(page)
    quote = client.get(f"/public/stays/teststore/units/{unit.id}/quote",
                       params={"check_in": ci.isoformat(), "check_out": co.isoformat(), "guests": 2}).json()
    assert quote["available"] is True and quote["total"] == "175000.00" and quote["nights"] == 3

    bad = _request_payload(unit, ci, co)
    bad["expected_total_kobo"] = 100
    assert client.post(REQUESTS, json=bad).status_code == 409
    mixed = _request_payload(unit, ci, co) | {"items": [{"product_id": unit.id, "quantity": 1},
                                                          {"product_id": cake.id, "quantity": 1}]}
    assert client.post(REQUESTS, json=mixed).status_code == 400
    no_dates = {k: v for k, v in _request_payload(unit, ci, co).items() if k not in ("check_in", "check_out")}
    assert client.post(REQUESTS, json=no_dates).status_code == 422

    created = client.post(REQUESTS, json=_request_payload(unit, ci, co))
    assert created.status_code == 201, created.text
    url = created.json()["tracking_url"]
    taken = client.post(REQUESTS, json=_request_payload(unit, monday + dt.timedelta(days=1),
                                                        monday + dt.timedelta(days=4), email="other@example.com"))
    assert taken.status_code == 409 and taken.json()["detail"] == stays.NOT_AVAILABLE
    calendar = client.get(f"/public/stays/teststore/units/{unit.id}/calendar").json()
    assert calendar["unavailable_dates"] == [(ci + dt.timedelta(days=i)).isoformat() for i in range(3)]
    assert "Guest" not in str(calendar) and "Secret" not in str(calendar)

    tracked = client.get("/public/orders/" + url.rsplit("/", 1)[1]).json()["stay"]
    assert tracked["state"] == "held" and tracked["address"] is None and tracked["hold_expires_at"]

    request_id = _request_id(db_session)
    invoiced = _invoice(client, monkeypatch, request_id)
    assert invoiced.status_code == 200, invoiced.text
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=invoiced.json()["invoice_id"]).one()
    assert invoice.caution_amount == Decimal("20000")

    from app.workers.tasks import stay_tasks

    monkeypatch.setattr(stay_tasks.send_checkin_pack, "delay",
                        lambda booking_id: stay_automation.send_checkin_pack(db_session, booking_id))
    notify.reset_mock()
    assert client.patch(f"/invoices/{invoice.invoice_id}", json={"status": "paid"}).status_code == 200
    db_session.expire_all()
    booking = db_session.query(StayBooking).one()
    assert booking.secured_at and booking.caution_status == "held" and booking.checkin_pack_sent_at
    packs = [c for c in notify.call_args_list if "12 Secret Close" in str(c)]
    assert len(packs) == 1 and "No parties" in str(packs[0]) and "Blue gate" in str(packs[0])
    tracked = client.get("/public/orders/" + url.rsplit("/", 1)[1]).json()["stay"]
    assert tracked["state"] == "secured" and tracked["address"] == "12 Secret Close, Lekki"
    assert stay_automation.send_checkin_pack(db_session, booking.id) is False


def test_guest_cannot_start_paying_for_dates_lost_after_the_hold(client, db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    monday = _monday()
    ci, co = monday, monday + dt.timedelta(days=2)
    assert client.post(REQUESTS, json=_request_payload(unit, ci, co)).status_code == 201
    invoice_id = _invoice(client, monkeypatch, _request_id(db_session)).json()["invoice_id"]
    booking = db_session.query(StayBooking).one()
    booking.held_at = stays.utcnow() - stays.STAY_HOLD - dt.timedelta(minutes=1)
    db_session.commit()
    stays.reserve(db_session, owner, unit, ci, co, 2, source="seller", secured=True)
    db_session.commit()

    response = client.post(f"/public/invoices/{invoice_id}/confirm-transfer")
    assert response.status_code == 409 and response.json()["detail"] == stays.DATES_GONE_BEFORE_TRANSFER
    db_session.expire_all()
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=invoice_id).one()
    stale = db_session.query(StayBooking).filter(StayBooking.id == booking.id).one()
    assert invoice.status == "pending" and stays.booking_state(stale, stale.request, invoice) == "expired"


def test_lapsed_hold_is_refreshed_when_the_dates_are_still_free(client, db_session, stay_store, monkeypatch):
    _, unit, _, _ = stay_store
    monday = _monday()
    assert client.post(REQUESTS, json=_request_payload(unit, monday, monday + dt.timedelta(days=2))).status_code == 201
    invoice_id = _invoice(client, monkeypatch, _request_id(db_session)).json()["invoice_id"]
    booking = db_session.query(StayBooking).one()
    booking.held_at = stays.utcnow() - stays.STAY_HOLD - dt.timedelta(minutes=1)
    db_session.commit()
    assert client.post(f"/public/invoices/{invoice_id}/confirm-transfer").status_code == 200
    db_session.expire_all()
    booking = db_session.query(StayBooking).one()
    assert stays.booking_state(booking, booking.request, booking.request.invoice) == "awaiting_confirmation"


# ── Owner tools ───────────────────────────────────────────────────────────────


def test_owner_blocks_dates_and_sees_the_occupancy_calendar(client, db_session, stay_store):
    owner, unit, _, _ = stay_store
    monday = _monday()
    block = client.post(f"/stays/units/{unit.id}/blocks", json={
        "start_date": monday.isoformat(), "end_date": (monday + dt.timedelta(days=2)).isoformat(), "note": "Paint",
    })
    assert block.status_code == 201 and block.json()["kind"] == "blocked"
    assert client.post(REQUESTS, json=_request_payload(unit, monday, monday + dt.timedelta(days=2))).status_code == 409
    stays.reserve(db_session, owner, unit, monday + dt.timedelta(days=3), monday + dt.timedelta(days=5), 2)
    db_session.commit()

    cal = client.get("/stays/calendar", params={"start": monday.isoformat(),
                                                "end": (monday + dt.timedelta(days=7)).isoformat()}).json()
    assert len(cal["bookings"]) == 1 and cal["blocks"][0]["note"] == "Paint"
    assert cal["units"][0]["full_dates"][:2] == [monday.isoformat(), (monday + dt.timedelta(days=1)).isoformat()]
    today = client.get("/stays/today", params={"date": (monday + dt.timedelta(days=3)).isoformat()}).json()
    assert len(today["arrivals"]) == 1 and today["departures"] == []

    assert client.delete(f"/stays/blocks/{block.json()['id']}").status_code == 204
    assert stays.is_available(db_session, unit, monday, monday + dt.timedelta(days=2), 1)
    with_other_owner = {get_data_owner_id: lambda: owner.id + 99}
    app.dependency_overrides.update(with_other_owner)
    try:
        assert client.get(f"/stays/units/{unit.id}/calendar-sources").status_code == 404
        assert client.get("/stays/calendar").json()["bookings"] == []
    finally:
        app.dependency_overrides[get_data_owner_id] = lambda: owner.id


def test_team_members_cannot_use_stay_write_routes(client, db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    member = models.User(name="Helper", email="helper@example.com")
    db_session.add(member)
    db_session.flush()
    team = Team(name="T", admin_user_id=owner.id)
    db_session.add(team)
    db_session.flush()
    db_session.add(TeamMember(team_id=team.id, user_id=member.id))
    db_session.commit()
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: member.id)
    monday = _monday()
    span = {"start_date": monday.isoformat(), "end_date": (monday + dt.timedelta(days=1)).isoformat()}
    for method, path, body in [
        ("post", f"/stays/units/{unit.id}/blocks", span),
        ("post", f"/stays/units/{unit.id}/ical-token", None),
        ("post", f"/stays/units/{unit.id}/calendar-sources", {"url": "https://example.com/cal.ics"}),
        ("post", "/stays/bookings/1/caution", {"status": "refunded"}),
        ("post", "/stays/bookings/1/cancel", None),
        ("put", "/users/me/niche", {"niche": "beauty"}),
    ]:
        response = getattr(client, method)(path, json=body) if body else getattr(client, method)(path)
        assert response.status_code == 403, path
    assert client.get("/stays/units").status_code == 200  # read-only still works


def test_seller_logs_a_stay_with_clash_checks(client, db_session, stay_store, monkeypatch):
    from app.workers.tasks import stay_tasks

    queued = []
    monkeypatch.setattr(stay_tasks.send_checkin_pack, "delay", queued.append)
    owner, unit, _, _ = stay_store
    monday = _monday()
    body = {
        "customer_name": "Walk-in", "customer_phone": "+2348011111111",
        "items": [{"product_id": unit.id, "quantity": 1, "unit_price": "90000"}],
        "check_in": monday.isoformat(), "check_out": (monday + dt.timedelta(days=1)).isoformat(),
        "guests": 2, "confirmed": True,
    }
    logged = client.post("/inventory/storefront/requests/log", json=body)
    assert logged.status_code == 201, logged.text
    assert [line["description"] for line in logged.json()["lines"]][1:] == [stays.CLEANING_LABEL, stays.CAUTION_LABEL]
    assert logged.json()["amount"] == "115000.00"  # 1 night below min_nights is allowed for the host
    booking = db_session.query(StayBooking).one()
    assert booking.source == "seller" and booking.secured_at and booking.nights_total == Decimal("90000")
    assert queued == [booking.id]  # a confirmed booking gets its check-in pack right away
    invoice = db_session.query(models.Invoice).filter_by(issuer_id=owner.id).one()  # never secured without one
    assert invoice.status == "paid" and invoice.payment_method == "transfer" and invoice.amount == Decimal("115000")
    clash = client.post("/inventory/storefront/requests/log", json=body | {"customer_name": "Second"})
    assert clash.status_code == 409
    assert client.post("/inventory/storefront/requests/log", json={
        **body, "items": [{"description": "Extra", "quantity": 1, "unit_price": "1000"}],
    }).status_code == 422


# ── Caution fee accounting ────────────────────────────────────────────────────


def test_caution_fee_is_not_revenue_until_kept(client, db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    monday = _monday()
    assert client.post(REQUESTS, json=_request_payload(unit, monday, monday + dt.timedelta(days=2))).status_code == 201
    invoice_id = _invoice(client, monkeypatch, _request_id(db_session)).json()["invoice_id"]
    assert client.patch(f"/invoices/{invoice_id}", json={"status": "paid"}).status_code == 200
    db_session.expire_all()
    today = dt.date.today()
    window = (today - dt.timedelta(days=1), today + dt.timedelta(days=1))
    assert compute_revenue_by_date_range(db_session, owner.id, *window) == Decimal("105000")  # 125k − 20k caution
    paid_at = db_session.query(models.Invoice).filter_by(invoice_id=invoice_id).one().created_at
    levy_profit = TaxReportingService(db_session).compute_assessable_profit(owner.id, paid_at.year, paid_at.month)
    assert levy_profit == Decimal("105000")  # the development levy's profit excludes the caution too

    booking = db_session.query(StayBooking).one()
    bad = client.post(f"/stays/bookings/{booking.id}/caution", json={"status": "partly_refunded",
                                                                        "deducted_amount": "5000"})
    assert bad.status_code == 422  # a deduction needs a reason
    settled = client.post(f"/stays/bookings/{booking.id}/caution", json={
        "status": "partly_refunded", "deducted_amount": "5000", "reason": "Broken glass",
    })
    assert settled.status_code == 200 and settled.json()["caution_status"] == "partly_refunded"
    db_session.expire_all()
    assert compute_revenue_by_date_range(db_session, owner.id, *window) == Decimal("110000")
    assert client.post(f"/stays/bookings/{booking.id}/caution", json={"status": "kept"}).status_code == 200
    db_session.expire_all()
    assert compute_revenue_by_date_range(db_session, owner.id, *window) == Decimal("125000")
    assert client.post(f"/stays/bookings/{booking.id}/caution", json={"status": "refunded"}).status_code == 200
    db_session.expire_all()
    assert compute_revenue_by_date_range(db_session, owner.id, *window) == Decimal("105000")


# ── Automation ────────────────────────────────────────────────────────────────


def test_each_automated_message_is_sent_once(db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    guest_msgs, host_msgs = [], []
    monkeypatch.setattr(stay_automation, "notify_guest", lambda req, own, msg, summary: guest_msgs.append(msg) or True)
    monkeypatch.setattr(stay_automation, "notify_host", lambda own, subject, msg: host_msgs.append(subject) or True)
    monday = _monday()
    created = _lagos(monday - dt.timedelta(days=5), 9)
    request = models.StorefrontRequest(user_id=owner.id, customer_name="G", customer_email="g@example.com",
                                       amount=1, lines=[], status="invoiced", tracking_token="tok-stay-auto")
    invoice = models.Invoice(invoice_id="STAY-AUTO", issuer_id=owner.id,
                             customer=models.Customer(name="Guest"), amount=Decimal("125000"), status="pending")
    db_session.add_all([request, invoice])
    db_session.flush()
    request.invoice_id = invoice.id
    db_session.commit()
    booking, _ = stays.reserve(db_session, owner, unit, monday, monday + dt.timedelta(days=2), 2,
                               request=request, now=created)
    db_session.commit()

    def sweep(at):
        stay_automation.run(db_session, at)
        stay_automation.run(db_session, at)

    sweep(created + dt.timedelta(minutes=100))  # 20 minutes left on the hold
    assert len(guest_msgs) == 1 and "/pay/STAY-AUTO" in guest_msgs[0]
    invoice.status = "paid"
    db_session.commit()
    sweep(created + dt.timedelta(hours=3))  # payment hook missed: the sweep sends the pack
    assert len(guest_msgs) == 2 and "12 Secret Close" in guest_msgs[1]
    sweep(_lagos(monday - dt.timedelta(days=1), 9))  # too early for the pre-arrival message
    assert len(guest_msgs) == 2
    sweep(_lagos(monday - dt.timedelta(days=1), 10, 5))
    assert len(guest_msgs) == 3 and "See you tomorrow" in guest_msgs[2]
    checkout = monday + dt.timedelta(days=2)
    sweep(_lagos(checkout, 8, 5))
    assert len(guest_msgs) == 4 and "check-out" in guest_msgs[3]
    sweep(_lagos(checkout, 12, 30))
    assert len(guest_msgs) == 5 and "review" in guest_msgs[4] and host_msgs == ["Settle the caution fee"]
    sweep(_lagos(checkout + dt.timedelta(days=3), 9))
    assert len(guest_msgs) == 5 and host_msgs == ["Settle the caution fee", "Caution fee still held"]
    db_session.refresh(booking)
    assert all(getattr(booking, col) for col in (
        "hold_reminder_sent_at", "checkin_pack_sent_at", "pre_arrival_sent_at", "checkout_reminder_sent_at",
        "thanks_sent_at", "caution_reminder_sent_at",
    ))


def test_unpaid_bookings_get_no_address_and_the_host_gets_a_morning_summary(db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    guest_msgs, host_msgs = [], []
    monkeypatch.setattr(stay_automation, "notify_guest", lambda req, own, msg, summary: guest_msgs.append(msg) or True)
    monkeypatch.setattr(stay_automation, "notify_host", lambda own, subject, msg: host_msgs.append(msg) or True)
    monkeypatch.setattr(stay_automation, "_digest_once", lambda owner_id, day: True)
    monday = _monday()
    stays.reserve(db_session, owner, unit, monday, monday + dt.timedelta(days=2), 2, source="seller", secured=True,
                  now=_lagos(monday - dt.timedelta(days=3), 9))
    stays.reserve(db_session, owner, unit, monday + dt.timedelta(days=4), monday + dt.timedelta(days=6), 2,
                  now=_lagos(monday + dt.timedelta(days=3), 9))
    db_session.commit()
    stay_automation.run(db_session, _lagos(monday + dt.timedelta(days=3), 10, 30))
    assert not any("Secret" in m for m in guest_msgs)
    assert stay_automation.morning_summary(db_session, _lagos(monday, 7)) == 1
    assert "Arrivals" in host_msgs[-1] and "2-bed apartment" in host_msgs[-1]


# ── External calendars ────────────────────────────────────────────────────────


ICS = """BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Airbnb Inc//Hosting Calendar//EN\r
BEGIN:VEVENT\r
DTSTART;VALUE=DATE:{d1}\r
DTEND;VALUE=DATE:{d2}\r
UID:abc@airbnb.com\r
SUMMARY:Reserved\r
END:VEVENT\r
BEGIN:VEVENT\r
DTSTART:{t1}\r
DTEND:{t2}\r
UID:xyz@booking.com\r
SUMMARY:CLOSED - Not avail\r
 able\r
BEGIN:VALARM\r
TRIGGER:-PT15M\r
END:VALARM\r
END:VEVENT\r
BEGIN:VEVENT\r
DTSTART;VALUE=DATE:{d1}\r
DTEND;VALUE=DATE:{d2}\r
STATUS:CANCELLED\r
END:VEVENT\r
BEGIN:VEVENT\r
DTSTART:garbage\r
END:VEVENT\r
END:VCALENDAR\r
"""


def _ics(monday):
    later = monday + dt.timedelta(days=10)
    return ICS.format(
        d1=monday.strftime("%Y%m%d"), d2=(monday + dt.timedelta(days=2)).strftime("%Y%m%d"),
        # 23:30 UTC is already the next day in Lagos.
        t1=(later - dt.timedelta(days=1)).strftime("%Y%m%dT233000Z"),
        t2=(later + dt.timedelta(days=1)).strftime("%Y%m%dT100000Z"),
    )


def test_ical_parsing_handles_date_and_datetime_forms():
    monday = _monday()
    events = stay_calendar.parse_ics(_ics(monday))
    assert [(e.start, e.end) for e in events] == [
        (monday, monday + dt.timedelta(days=2)),
        (monday + dt.timedelta(days=10), monday + dt.timedelta(days=11)),
    ]
    with pytest.raises(stay_calendar.CalendarError):
        stay_calendar.parse_ics("<html>not a calendar</html>")
    assert stay_calendar.parse_ics("BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:x\nEND:VCALENDAR") == []


def test_ical_export_lists_busy_nights_without_guest_details(client, db_session, stay_store):
    owner, unit, _, _ = stay_store
    monday = _monday()
    stays.reserve(db_session, owner, unit, monday, monday + dt.timedelta(days=3), 2, source="seller", secured=True)
    db_session.add(StayBlock(user_id=owner.id, product_id=unit.id, start_date=monday + dt.timedelta(days=3),
                             end_date=monday + dt.timedelta(days=4), note="Owner use"))
    db_session.commit()
    assert client.get("/public/stays/ical/" + "x" * 43 + ".ics").status_code == 404
    url = client.post(f"/stays/units/{unit.id}/ical-token").json()["ical_export_url"]
    token = url.rsplit("/", 1)[1].removesuffix(".ics")
    assert len(token) >= 40
    body = client.get(f"/public/stays/ical/{token}.ics")
    assert body.status_code == 200 and body.headers["content-type"].startswith("text/calendar")
    text = body.text
    assert text.count("BEGIN:VEVENT") == 1 and "SUMMARY:Booked" in text
    assert f"DTSTART;VALUE=DATE:{monday:%Y%m%d}" in text
    assert f"DTEND;VALUE=DATE:{monday + dt.timedelta(days=4):%Y%m%d}" in text
    assert "Owner use" not in text and "Walk" not in text
    assert stay_calendar.parse_ics(text)[0].end == monday + dt.timedelta(days=4)
    new_url = client.post(f"/stays/units/{unit.id}/ical-token").json()["ical_export_url"]
    assert new_url != url and client.get(f"/public/stays/ical/{token}.ics").status_code == 404


@pytest.mark.parametrize("url", [
    "http://example.com/cal.ics", "https://localhost/cal.ics", "https://user:pw@example.com/c.ics",
    "https://example.com:8443/c.ics", "file:///etc/passwd", "https://metadata.google.internal/c",
])
def test_calendar_links_must_be_public_https(url):
    with pytest.raises(stay_calendar.CalendarError):
        stay_calendar.validate_url(url)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "::1",
                                     "::ffff:10.0.0.1", "100.64.0.1", "fd00::1"])
def test_calendar_hosts_resolving_to_private_ips_are_refused(monkeypatch, address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        (family, socket.SOCK_STREAM, 6, "", (address, 443)),
    ])
    with pytest.raises(stay_calendar.CalendarError, match="isn't reachable"):
        stay_calendar.fetch("https://calendar.example.com/feed.ics")


def test_calendar_sync_replaces_on_success_and_keeps_old_data_on_failure(client, db_session, stay_store, monkeypatch):
    _, unit, _, _ = stay_store
    monday = _monday()
    monkeypatch.setattr(stay_calendar, "fetch", lambda url: _ics(monday))
    added = client.post(f"/stays/units/{unit.id}/calendar-sources",
                        json={"url": "webcal://www.airbnb.com/calendar/ical/1.ics?s=abc", "label": "Airbnb"})
    assert added.status_code == 201 and added.json()["event_count"] == 2 and added.json()["last_error"] is None
    assert added.json()["url"].startswith("https://")
    assert client.post(f"/stays/units/{unit.id}/calendar-sources",
                       json={"url": "https://www.airbnb.com/calendar/ical/1.ics?s=abc"}).status_code == 409
    assert not stays.is_available(db_session, unit, monday, monday + dt.timedelta(days=2), 1)

    def boom(url):
        raise stay_calendar.CalendarError("The calendar server answered 500.")

    monkeypatch.setattr(stay_calendar, "fetch", boom)
    synced = client.post(f"/stays/calendar-sources/{added.json()['id']}/sync").json()
    assert synced["synced"] is False and "500" in synced["last_error"]
    assert db_session.query(StayBlock).filter(StayBlock.source_id.isnot(None)).count() == 2
    ext = db_session.query(StayBlock).filter(StayBlock.source_id.isnot(None)).first()
    assert client.delete(f"/stays/blocks/{ext.id}").status_code == 409
    assert client.delete(f"/stays/calendar-sources/{added.json()['id']}").status_code == 204
    assert db_session.query(StayBlock).count() == 0 and db_session.query(StayCalendarSource).count() == 0


# ── Products and business niche ───────────────────────────────────────────────


def test_stay_products_get_defaults_and_validation(client, db_session, stay_store):
    created = client.post("/inventory/products", json={
        "name": "Deluxe room", "selling_price": "40000", "fulfilment_type": "stay", "units_available": 5,
        "caution_fee": "10000", "stay_address": "Hotel Rd",
    })
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["units_available"] == 5 and body["check_in_time"] == "14:00" and body["min_nights"] == 1
    assert body["track_stock"] is False
    assert client.post("/inventory/products", json={
        "name": "Bad", "selling_price": "1", "fulfilment_type": "stay", "check_in_time": "25:00",
    }).status_code == 422
    assert client.post("/inventory/products", json={
        "name": "Bad", "selling_price": "1", "fulfilment_type": "stay", "min_nights": 5, "max_nights": 2,
    }).status_code == 422
    plain = client.post("/inventory/products", json={"name": "Soap", "selling_price": "100",
                                                     "stay_address": "ignored"}).json()
    assert plain.get("stay_address") is None and plain.get("units_available") is None


@pytest.mark.parametrize("items, measurement, expected", [
    ([], False, None),
    ([("Box braids", "service"), ("Knotless", "service")], False, "beauty"),
    ([("Wedding photoshoot", "service")], False, "photo_events"),
    ([("AC repair", "service")], False, "home_services"),
    ([("Consulting", "service")], False, "other"),
    ([("Red velvet cake", "physical")], False, "food"),
    ([("Sneakers", "physical"), ("Bag", "physical")], False, "retail"),
    ([("Sneakers", "physical")], True, "fashion"),
    ([("Studio flat", "stay"), ("Hair", "service")], False, "stays"),
])
def test_niche_suggestion_is_a_cheap_keyword_guess(db_session, items, measurement, expected):
    owner = models.User(name="N", email=f"niche-{expected}-{len(items)}-{measurement}@example.com")
    db_session.add(owner)
    db_session.flush()
    for i, (name, kind) in enumerate(items):
        db_session.add(Product(user_id=owner.id, sku=f"N{i}", name=name, selling_price=1, fulfilment_type=kind))
    if measurement:
        db_session.add(models.CustomerMeasurement(user_id=owner.id, contact_key="+234", entries=[]))
    db_session.commit()
    assert business_niche.suggest(db_session, owner.id) == expected


def test_owner_confirms_the_business_niche(client, db_session, stay_store):
    owner, _, _, _ = stay_store
    owner.business_niche = None
    db_session.commit()
    got = client.get("/users/me/niche").json()
    assert got["business_niche"] is None and got["suggested_niche"] == "stays" and not got["business_niche_confirmed"]
    assert client.put("/users/me/niche", json={"niche": "spa"}).status_code == 422
    saved = client.put("/users/me/niche", json={"niche": "stays"}).json()
    assert saved["business_niche"] == "stays" and saved["business_niche_confirmed"] is True
    me = client.get("/users/me").json()
    assert me["business_niche"] == "stays" and me["business_niche_confirmed"] is True
    assert client.get("/users/me/feature-usage").json()["has_stays"] is True


def test_on_invoice_paid_never_blocks_a_payment(db_session, monkeypatch):
    invoice = Mock(invoice_id="X")
    monkeypatch.setattr(stays, "secure", Mock(side_effect=RuntimeError("boom")))
    stays.on_invoice_paid(db_session, invoice)  # no exception


def test_hold_for_payment_is_a_no_op_for_other_invoices(db_session):
    invoice = models.Invoice(invoice_id="PLAIN", issuer_id=1, amount=1, status="pending")
    stays.hold_for_payment(db_session, invoice)  # no booking: nothing to check, no exception


# ── Late payments, host cancellations and sweep hygiene ───────────────────────


def test_late_payment_for_taken_dates_is_flagged_not_double_booked(client, db_session, stay_store, monkeypatch):
    from app.workers.tasks import stay_tasks

    owner, unit, _, _ = stay_store
    guest_msgs, host_msgs = [], []
    monkeypatch.setattr(stay_automation, "notify_guest", lambda req, own, msg, summary: guest_msgs.append(msg) or True)
    monkeypatch.setattr(stay_automation, "notify_host", lambda own, subject, msg: host_msgs.append(subject) or True)
    monkeypatch.setattr(stay_tasks.send_checkin_pack, "delay",
                        lambda booking_id: db_session.expire_all() or stay_automation.send_checkin_pack(
                            db_session, booking_id))
    monday = _monday()
    ci, co = monday, monday + dt.timedelta(days=2)
    url = client.post(REQUESTS, json=_request_payload(unit, ci, co)).json()["tracking_url"]
    invoice_id = _invoice(client, monkeypatch, _request_id(db_session)).json()["invoice_id"]
    booking = db_session.query(StayBooking).one()
    booking.held_at = stays.utcnow() - stays.STAY_HOLD - dt.timedelta(minutes=1)
    db_session.commit()
    other, _ = stays.reserve(db_session, owner, unit, ci, co, 2, source="seller", secured=True)
    other.checkin_pack_sent_at = stays.utcnow()
    db_session.commit()

    # The host confirms a slow transfer after the hold lapsed: payment kept, booking flagged.
    assert client.patch(f"/invoices/{invoice_id}", json={"status": "paid"}).status_code == 200
    db_session.expire_all()
    booking = db_session.get(StayBooking, booking.id)
    assert booking.secured_at and booking.overbooked_at and booking.checkin_pack_sent_at is None
    assert host_msgs == ["Action needed: double booking"] and guest_msgs == []
    assert client.get(f"/stays/bookings/{booking.id}").json()["overbooked"] is True
    tracked = client.get("/public/orders/" + url.rsplit("/", 1)[1]).json()["stay"]
    assert tracked["overbooked"] is True and tracked["address"] is None
    stay_automation.run(db_session, stays.utcnow())
    assert guest_msgs == []  # the sweep doesn't send the address either

    resolve = f"/stays/bookings/{booking.id}/resolve-overbooking"
    assert client.post(resolve).status_code == 409
    assert client.post(f"/stays/bookings/{other.id}/cancel").status_code == 200
    resolved = client.post(resolve)
    assert resolved.status_code == 200 and resolved.json()["overbooked"] is False
    assert len(guest_msgs) == 1 and "12 Secret Close" in guest_msgs[0]


def test_host_cancelling_closes_the_unpaid_invoice(client, db_session, stay_store, monkeypatch):
    _, unit, _, _ = stay_store
    monday = _monday()
    payload = _request_payload(unit, monday, monday + dt.timedelta(days=2))
    url = client.post(REQUESTS, json=payload).json()["tracking_url"]
    invoice_id = _invoice(client, monkeypatch, _request_id(db_session)).json()["invoice_id"]
    booking = db_session.query(StayBooking).one()
    token = url.rsplit("/", 1)[1]
    assert client.get("/public/orders/" + token).json()["pay_url"]

    cancelled = client.post(f"/stays/bookings/{booking.id}/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled"
    db_session.expire_all()
    assert db_session.query(models.Invoice).filter_by(invoice_id=invoice_id).one().status == "cancelled"
    tracked = client.get("/public/orders/" + token).json()
    assert tracked["pay_url"] is None and tracked["stay"]["state"] == "cancelled"
    assert client.post(f"/stays/bookings/{booking.id}/cancel").status_code == 409


def test_payment_start_refuses_a_cancelled_booking(db_session, stay_store):
    owner, unit, _, _ = stay_store
    monday = _monday()
    request = models.StorefrontRequest(user_id=owner.id, customer_name="G", amount=1, lines=[], status="invoiced")
    invoice = models.Invoice(invoice_id="STAY-CXL", issuer_id=owner.id,
                             customer=models.Customer(name="Guest"), amount=Decimal("125000"), status="pending")
    db_session.add_all([request, invoice])
    db_session.flush()
    request.invoice_id = invoice.id
    booking, _ = stays.reserve(db_session, owner, unit, monday, monday + dt.timedelta(days=2), 2, request=request)
    booking.status = "cancelled"
    db_session.commit()
    with pytest.raises(HTTPException) as refused:
        stays.hold_for_payment(db_session, invoice)
    assert refused.value.status_code == 409 and refused.value.detail == stays.BOOKING_CLOSED


def test_dead_bookings_cannot_starve_the_checkin_pack_sweep(db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    guest_msgs = []
    monkeypatch.setattr(stay_automation, "notify_guest", lambda req, own, msg, summary: guest_msgs.append(msg) or True)
    monkeypatch.setattr(stay_automation, "BATCH", 2)
    unit.units_available = 10
    db_session.commit()
    monday = _monday()
    long_ago = stays.utcnow() - dt.timedelta(days=30)
    past = stays.lagos_today(long_ago) + dt.timedelta(days=1)
    for i in range(3):  # unpaid, abandoned holds with lower ids than the paid booking
        request = models.StorefrontRequest(user_id=owner.id, customer_name=f"G{i}", amount=1, lines=[],
                                           status="declined" if i == 0 else "pending")
        db_session.add(request)
        db_session.flush()
        stays.reserve(db_session, owner, unit, past if i == 1 else monday, (past if i == 1 else monday)
                      + dt.timedelta(days=2), 2, request=request, now=long_ago)
    db_session.commit()
    paid, _ = stays.reserve(db_session, owner, unit, monday, monday + dt.timedelta(days=2), 2,
                            source="seller", secured=True)
    db_session.commit()

    stats = stay_automation.run(db_session, stays.utcnow())
    assert stats["checkin_packs"] == 1 and len(guest_msgs) == 1
    db_session.refresh(paid)
    assert paid.checkin_pack_sent_at
    statuses = [b.status for b in db_session.query(StayBooking).order_by(StayBooking.id)]
    # Declined → cancelled, past-check-in hold → expired; the future unpaid hold stays active.
    assert statuses == ["cancelled", "expired", "active", "active"]
