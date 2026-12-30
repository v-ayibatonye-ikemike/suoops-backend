# ruff: noqa: F811 - pytest fixtures imported from tests.test_stays
import datetime as dt
from decimal import Decimal

import pytest

from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models import models
from app.models.hotel_models import StayGuestRegister, StayHousekeepingTask, StayNightlyReport, StayRoom
from app.models.inventory_models import Product
from app.models.stay_models import StayBooking
from app.models.team_models import Team, TeamMember
from app.services import business_niche, hotel, stay_automation, stays
from tests.test_stays import (  # noqa: F401
    REQUESTS,
    _invoice,
    _lagos,
    _make_unit,
    _monday,
    _request_id,
    _request_payload,
    manual_store,
    stay_store,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture
def files(monkeypatch):
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(hotel, "put_private", lambda content, key, ctype: stored.__setitem__(key, content))
    monkeypatch.setattr(hotel, "get_private", lambda key: stored.get(key))
    monkeypatch.setattr(hotel, "delete_private", lambda key: stored.pop(key, None))
    return stored


def _member(db, owner, monkeypatch):
    member = models.User(name="Housekeeper", email="hk@example.com")
    db.add(member)
    db.flush()
    team = Team(name="T", admin_user_id=owner.id)
    db.add(team)
    db.flush()
    db.add(TeamMember(team_id=team.id, user_id=member.id))
    db.commit()
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: member.id)
    return member


def _seller_booking(db, owner, unit, ci, co, *, name="Ada", phone="+2348011111111", units=1):
    lines = [{**line, "unit_price": str(line["unit_price"])}
             for line in stays.quote(unit, ci, co, 1, units, enforce_rules=False).lines()]
    request = models.StorefrontRequest(
        user_id=owner.id, source="seller", status="pending", customer_name=name, customer_phone=phone,
        amount=sum(Decimal(line["unit_price"]) * line["quantity"] for line in lines), lines=lines,
        tracking_token=f"tok-{name}-{ci.isoformat()}-{units}".ljust(24, "x"),
    )
    db.add(request)
    db.flush()
    booking, _ = stays.reserve(db, owner, unit, ci, co, 1, units, request=request, source="seller",
                               secured=True, enforce_rules=False)
    db.commit()
    return booking


def _rooms(client, unit, *names):
    response = client.post(f"/stays/units/{unit.id}/rooms", json={"names": list(names)})
    assert response.status_code == 201, response.text
    return [r["id"] for r in response.json()["rooms"]]


# ── Price rules ───────────────────────────────────────────────────────────────


def test_price_rules_and_long_stay_discounts_are_applied_server_side(client, db_session, stay_store):
    _, unit, _, _ = stay_store
    monday = _monday()
    settings = {
        "price_rules": [{"label": "Detty December", "start_date": monday.isoformat(),
                         "end_date": (monday + dt.timedelta(days=1)).isoformat(), "nightly_price": "80000"}],
        "long_stay_discounts": [{"min_nights": 7, "percent": 10}, {"min_nights": 3, "percent": 5}],
    }
    assert client.put(f"/stays/units/{unit.id}/settings", json=settings).status_code == 200
    quote = client.get(f"/public/stays/teststore/units/{unit.id}/quote", params={
        "check_in": monday.isoformat(), "check_out": (monday + dt.timedelta(days=7)).isoformat(), "guests": 2,
    }).json()
    # Mon+Tue at the rule price, Wed/Thu/Sun weekday, Fri/Sat weekend: 450,000 before 10% off.
    assert [n.get("rule") for n in quote["nightly"][:3]] == ["Detty December", "Detty December", None]
    assert quote["nights_subtotal"] == "450000.00"
    assert quote["long_stay_discount"] == {"percent": 10, "min_nights": 7, "amount": "45000.00"}
    assert quote["total"] == "430000.00"  # 405,000 + 5,000 cleaning + 20,000 caution
    short = stays.quote(unit, monday + dt.timedelta(days=2), monday + dt.timedelta(days=4), 2)
    assert short.nights_total == Decimal("100000") and short.long_stay_discount == 0

    created = client.post(REQUESTS, json=_request_payload(unit, monday, monday + dt.timedelta(days=7)))
    assert created.status_code == 201, created.text
    assert db_session.query(StayBooking).one().nights_total == Decimal("405000")

    overlapping = settings | {"price_rules": settings["price_rules"] * 2}
    assert client.put(f"/stays/units/{unit.id}/settings", json=overlapping).status_code == 422
    calendar = client.get(f"/public/stays/teststore/units/{unit.id}/calendar").json()
    assert calendar["long_stay_discounts"][0] == {"min_nights": 3, "percent": 5} and calendar["requires_id"] is False


# ── Rooms ─────────────────────────────────────────────────────────────────────


def test_out_of_order_room_reduces_availability_without_cancelling(client, db_session, stay_store):
    owner, unit, _, _ = stay_store
    unit.units_available = 2
    db_session.commit()
    first, _second = _rooms(client, unit, "101", "102")
    assert client.post(f"/stays/units/{unit.id}/rooms", json={"names": ["103"]}).status_code == 422
    monday = _monday()
    booking = _seller_booking(db_session, owner, unit, monday, monday + dt.timedelta(days=2))
    assert client.post(f"/stays/bookings/{booking.id}/rooms", json={"room_ids": [first]}).status_code == 200

    assert client.patch(f"/stays/rooms/{first}/status", json={"status": "out_of_order"}).status_code == 422
    broke = client.patch(f"/stays/rooms/{first}/status", json={
        "status": "out_of_order", "reason": "AC broken", "start": monday.isoformat(),
        "until": (monday + dt.timedelta(days=3)).isoformat(),
    })
    assert broke.status_code == 200 and "Move them" in broke.json()["warnings"][0]
    db_session.expire_all()
    assert not stays.is_available(db_session, unit, monday, monday + dt.timedelta(days=1), 1)  # 1 booked + 1 broken
    assert stays.is_available(db_session, unit, monday + dt.timedelta(days=2), monday + dt.timedelta(days=3), 1)
    assert not stays.is_available(db_session, unit, monday + dt.timedelta(days=2), monday + dt.timedelta(days=3), 2)
    assert stays.is_available(db_session, unit, monday + dt.timedelta(days=3), monday + dt.timedelta(days=4), 2)
    assert db_session.get(StayBooking, booking.id).status == "active"
    report = hotel.nightly_report(db_session, owner.id, monday)
    assert report["sellable"] == 1 and report["out_of_order"][0]["reason"] == "AC broken"

    # A planned (future) period: the room is usable today, with a note, and out of order only then.
    board = client.get("/stays/rooms", params={"date": (monday - dt.timedelta(days=1)).isoformat()}).json()
    room = next(r for r in board["rooms"] if r["id"] == first)
    assert room["status"] != "out_of_order" and room["out_of_order_planned"] is True
    assert room["out_of_order_from"] == monday.isoformat()
    during = client.get("/stays/rooms", params={"date": monday.isoformat()}).json()
    assert next(r for r in during["rooms"] if r["id"] == first)["status"] == "out_of_order"

    # Marking it ready keeps a planned period; cancelling it frees the nights again.
    assert client.patch(f"/stays/rooms/{first}/status", json={"status": "ready"}).status_code == 200
    db_session.expire_all()
    assert not stays.is_available(db_session, unit, monday + dt.timedelta(days=2), monday + dt.timedelta(days=3), 2)
    assert client.patch(f"/stays/rooms/{first}/status",
                        json={"status": "ready", "cancel_out_of_order": True}).status_code == 200
    db_session.expire_all()
    assert stays.is_available(db_session, unit, monday + dt.timedelta(days=2), monday + dt.timedelta(days=3), 2)


def test_a_room_is_never_given_to_two_overlapping_bookings(client, db_session, stay_store):
    owner, unit, _, _ = stay_store
    unit.units_available = 2
    db_session.commit()
    r101, r102 = _rooms(client, unit, "101", "102")
    monday = _monday()
    a = _seller_booking(db_session, owner, unit, monday, monday + dt.timedelta(days=3), name="A")
    b = _seller_booking(db_session, owner, unit, monday + dt.timedelta(days=2), monday + dt.timedelta(days=4), name="B")
    later = _seller_booking(db_session, owner, unit, monday + dt.timedelta(days=3), monday + dt.timedelta(days=5),
                            name="C")
    assert client.post(f"/stays/bookings/{a.id}/rooms", json={"room_ids": [r101]}).status_code == 200
    clash = client.post(f"/stays/bookings/{b.id}/rooms", json={"room_ids": [r101]})
    assert clash.status_code == 409 and "another guest" in clash.json()["detail"]
    assert client.post(f"/stays/bookings/{b.id}/rooms", json={"room_ids": [r101, r102]}).status_code == 422
    assert client.post(f"/stays/bookings/{b.id}/rooms", json={"room_ids": [r102]}).status_code == 200
    assert client.post(f"/stays/bookings/{later.id}/rooms", json={"room_ids": [r101]}).status_code == 200
    got = client.get(f"/stays/bookings/{a.id}").json()
    assert [r["name"] for r in got["rooms"]] == ["101"]


def test_front_desk_check_in_auto_assigns_and_check_out_makes_a_cleaning_task(client, db_session, stay_store):
    owner, unit, _, _ = stay_store
    owner.wallet_balance_kobo = 10_000_000
    unit.units_available = 2
    db_session.commit()
    r101, r102 = _rooms(client, unit, "101", "102")
    client.patch(f"/stays/rooms/{r101}/status", json={"status": "dirty"})
    today = stays.lagos_today()
    first = _seller_booking(db_session, owner, unit, today, today + dt.timedelta(days=2), name="First")
    second = _seller_booking(db_session, owner, unit, today, today + dt.timedelta(days=1), name="Second")

    desk = client.get("/stays/front-desk").json()
    assert {b["id"] for b in desk["arrivals"]} == {first.id, second.id}
    checked = client.post(f"/stays/bookings/{first.id}/check-in", json={})
    assert checked.status_code == 200, checked.text
    assert [r["id"] for r in checked.json()["rooms"]] == [r102] and checked.json()["checked_in_at"]
    not_ready = client.post(f"/stays/bookings/{second.id}/check-in", json={"room_ids": [r101]})
    assert not_ready.status_code == 412  # front desk is warned the room is dirty
    forced = client.post(f"/stays/bookings/{second.id}/check-in", json={"room_ids": [r101], "override": True})
    assert forced.status_code == 200 and forced.json()["rooms"][0]["id"] == r101
    assert client.post(f"/stays/bookings/{second.id}/check-in", json={}).status_code == 409
    assert {b["id"] for b in client.get("/stays/front-desk").json()["in_house"]} == {first.id, second.id}

    out = client.post(f"/stays/bookings/{first.id}/check-out")
    assert out.status_code == 200 and out.json()["checked_out_at"]
    assert client.post(f"/stays/bookings/{first.id}/check-out").status_code == 409
    assert db_session.get(StayRoom, r102).status == "dirty"
    tasks = client.get("/stays/housekeeping").json()["tasks"]
    assert len(tasks) == 1 and tasks[0]["room_name"] == "102"
    assert client.patch(f"/stays/rooms/{r102}/status", json={"status": "ready"}).status_code == 200
    assert client.get("/stays/housekeeping").json()["tasks"] == []


def test_walk_in_books_and_checks_in_and_extend_bills_extra_nights(client, db_session, stay_store, monkeypatch):
    from app.workers.tasks import stay_tasks

    monkeypatch.setattr(stay_tasks.send_checkin_pack, "delay", lambda booking_id: None)
    owner, unit, _, _ = stay_store
    owner.wallet_balance_kobo = 10_000_000
    db_session.commit()
    (r101,) = _rooms(client, unit, "101")
    today = stays.lagos_today()
    walk = client.post("/stays/front-desk/walk-in", json={
        "product_id": unit.id, "customer_name": "Tunde", "customer_phone": "08022222222",
        "check_out": (today + dt.timedelta(days=1)).isoformat(), "room_ids": [r101],
    })
    assert walk.status_code == 201, walk.text
    body = walk.json()
    assert body["checked_in_at"] and body["rooms"][0]["id"] == r101 and body["source"] == "seller"
    again = client.post("/stays/front-desk/walk-in", json={
        "product_id": unit.id, "customer_name": "Bola", "customer_phone": "08033333333",
        "check_out": (today + dt.timedelta(days=1)).isoformat(),
    })
    assert again.status_code == 409  # the only unit is taken

    extended = client.post(f"/stays/bookings/{body['id']}/extend", json={
        "check_out": (today + dt.timedelta(days=3)).isoformat(), "unit_price": "40000",
    })
    assert extended.status_code == 200, extended.text
    got = extended.json()
    assert got["check_out"] == (today + dt.timedelta(days=3)).isoformat() and got["extra_amount"] == "80000.00"
    assert got["extra_invoice_ids"] == [got["extra_invoice_id"]]
    assert not stays.is_available(db_session, unit, today + dt.timedelta(days=2), today + dt.timedelta(days=3), 1)


# ── Guest ID check ────────────────────────────────────────────────────────────


def test_guest_id_upload_is_token_scoped_and_gates_the_address(client, db_session, stay_store, monkeypatch, files):
    owner, unit, _, notify = stay_store
    from app.workers.tasks import stay_tasks

    def run_pack(booking_id):
        db_session.expire_all()  # the task runs in its own session in production
        return stay_automation.send_checkin_pack(db_session, booking_id)

    monkeypatch.setattr(stay_tasks.send_checkin_pack, "delay", run_pack)
    assert client.put(f"/stays/units/{unit.id}/settings", json={"require_guest_id": True}).status_code == 200
    monday = _monday()
    url = client.post(REQUESTS, json=_request_payload(unit, monday, monday + dt.timedelta(days=2))).json()[
        "tracking_url"]
    token = url.rsplit("/", 1)[1]
    invoiced = _invoice(client, monkeypatch, _request_id(db_session))
    assert client.patch(f"/invoices/{invoiced.json()['invoice_id']}", json={"status": "paid"}).status_code == 200
    db_session.expire_all()
    booking = db_session.query(StayBooking).one()
    assert booking.secured_at and booking.checkin_pack_sent_at is None and booking.id_request_sent_at
    tracked = client.get(f"/public/orders/{token}").json()["stay"]
    assert tracked["state"] == "secured" and tracked["address"] is None and tracked["id_check"]["status"] == "required"
    assert not any("12 Secret Close" in str(c) for c in notify.call_args_list)

    upload = f"/public/stays/bookings/{token}/guest-id"
    png = {"file": ("id.png", PNG, "image/png")}
    assert client.post("/public/stays/bookings/" + "x" * 30 + "/guest-id", files=png).status_code == 404
    assert client.post(upload, files={"file": ("id.txt", b"hello", "text/plain")}).status_code == 400
    assert client.post(upload, files={"file": ("id.png", b"not a png", "image/png")}).status_code == 400
    assert client.post(upload, files={"file": ("id.png", PNG + b"\0" * (5 * 1024 * 1024), "image/png")}
                       ).status_code == 400
    assert client.post(upload, files=png).status_code == 200
    assert list(files) and all(k.startswith(f"stay-guest-ids/{owner.id}/") for k in files)
    assert "stay-guest-ids" not in str(client.get(f"/public/orders/{token}").json())

    member = _member(db_session, owner, monkeypatch)
    assert client.get(f"/stays/bookings/{booking.id}/guest-id").status_code == 403
    assert client.post(f"/stays/bookings/{booking.id}/guest-id/review", json={"approve": True}).status_code == 403
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: owner.id)
    assert member.id != owner.id
    image = client.get(f"/stays/bookings/{booking.id}/guest-id")
    assert image.status_code == 200 and image.content == PNG and "no-store" in image.headers["cache-control"]

    approved = client.post(f"/stays/bookings/{booking.id}/guest-id/review", json={"approve": True})
    assert approved.status_code == 200 and approved.json()["id_check"]["status"] == "approved"
    tracked = client.get(f"/public/orders/{token}").json()["stay"]
    assert tracked["address"] == "12 Secret Close, Lekki"
    assert sum("12 Secret Close" in str(c) for c in notify.call_args_list) == 1
    assert client.post(upload, files=png).status_code == 409  # nothing more to upload


# ── Balance before arrival ────────────────────────────────────────────────────


def test_balance_reminders_are_sent_once_each(db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    guest_msgs, host_msgs = [], []
    monkeypatch.setattr(stay_automation, "notify_guest", lambda req, own, msg, summary: guest_msgs.append(msg) or True)
    monkeypatch.setattr(stay_automation, "notify_host", lambda own, subject, msg: host_msgs.append(subject) or True)
    monday = _monday()
    request = models.StorefrontRequest(
        user_id=owner.id, customer_name="G", customer_email="g@example.com", amount=1, lines=[], status="invoiced",
        tracking_token="tok-balance-reminders-xx", order_total=Decimal("125000"), deposit_amount=Decimal("50000"),
    )
    deposit = models.Invoice(invoice_id="STAY-DEP", issuer_id=owner.id, customer=models.Customer(name="G"),
                             amount=Decimal("50000"), status="paid")
    db_session.add_all([request, deposit])
    db_session.flush()
    request.invoice_id = deposit.id
    db_session.commit()
    created = _lagos(monday - dt.timedelta(days=7), 9)
    booking, _ = stays.reserve(db_session, owner, unit, monday, monday + dt.timedelta(days=2), 2,
                               request=request, now=created, secured=True)
    booking.checkin_pack_sent_at = booking.pre_arrival_sent_at = created
    booking.balance_auto_at = created  # the automatic balance invoice couldn't be made: the host is nudged
    db_session.commit()
    due = _lagos(monday, 14) - dt.timedelta(hours=48)

    def sweep(at):
        stay_automation.run(db_session, at)
        stay_automation.run(db_session, at)

    sweep(due - dt.timedelta(hours=30))
    assert host_msgs == [] and guest_msgs == []
    sweep(due - dt.timedelta(hours=20))  # balance invoice not sent yet: nudge the host once
    assert host_msgs == ["Send the stay balance"] and guest_msgs == []
    balance = models.Invoice(invoice_id="STAY-BAL", issuer_id=owner.id, customer=models.Customer(name="G"),
                             amount=Decimal("75000"), status="pending")
    db_session.add(balance)
    db_session.flush()
    request.balance_invoice = balance
    db_session.commit()
    out = stays.booking_out(booking, request, deposit, unit, due - dt.timedelta(hours=19))
    assert out["balance"]["status"] == "due" and out["balance"]["amount"] == "75000.00"
    sweep(due - dt.timedelta(hours=19))
    assert len(guest_msgs) == 1 and "/pay/STAY-BAL" in guest_msgs[0]
    sweep(due + dt.timedelta(minutes=5))
    assert len(guest_msgs) == 2 and "overdue" in " ".join(host_msgs) and len(host_msgs) == 2
    sweep(due + dt.timedelta(hours=5))
    assert len(guest_msgs) == 2 and len(host_msgs) == 2
    balance.status = "paid"
    db_session.commit()
    assert stays.balance_info(booking, request, deposit, unit)["status"] == "paid"


# ── Guest register & flags ────────────────────────────────────────────────────


def test_guest_register_is_owner_only_masked_and_purgeable(client, db_session, stay_store, monkeypatch, files):
    owner, _, _, _ = stay_store
    today = stays.lagos_today()
    entry = {
        "full_name": "Chioma Obi", "phone": "08012345678", "id_type": "nin", "id_number": "12345678901",
        "nationality": "Nigerian", "arriving_from": "Abuja", "next_destination": "Lagos", "guests_count": 2,
        "arrival_date": today.isoformat(), "signature_name": "Chioma Obi", "consent": True,
    }
    assert client.post("/stays/register", json=entry | {"consent": False}).status_code == 422
    created = client.post("/stays/register", json=entry)
    assert created.status_code == 201 and created.json()["id_number"] == "12345678901"
    assert "no-store" in created.headers["cache-control"]
    entry_id = created.json()["id"]
    assert client.post(f"/stays/register/{entry_id}/photo",
                       files={"file": ("id.pdf", b"%PDF-1.4", "application/pdf")}).status_code == 400
    assert client.post(f"/stays/register/{entry_id}/photo", files={"file": ("id.png", PNG, "image/png")}
                       ).status_code == 200
    listed = client.get("/stays/register").json()["entries"]
    assert listed[0]["id_number"] == "•••••••8901" and listed[0]["has_id_photo"]
    old = client.post("/stays/register", json=entry | {"arrival_date": (today - dt.timedelta(days=200)).isoformat(),
                                                       "full_name": "Old Guest"}).json()

    _member(db_session, owner, monkeypatch)
    for method, path in [("get", "/stays/register"), ("get", f"/stays/register/{entry_id}"),
                         ("get", f"/stays/register/{entry_id}/photo"), ("delete", f"/stays/register/{entry_id}")]:
        assert getattr(client, method)(path).status_code == 403, path
    assert client.post("/stays/register/purge", json={"older_than_months": 1}).status_code == 403
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: owner.id)

    purged = client.post("/stays/register/purge", json={"older_than_months": 3}).json()
    assert purged["entries_deleted"] == 1
    assert db_session.get(StayGuestRegister, old["id"]) is None and db_session.get(StayGuestRegister, entry_id)
    assert client.delete(f"/stays/register/{entry_id}").status_code == 204
    assert files == {}


def test_flagged_guest_shows_on_their_next_booking(client, db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    monday = _monday()
    first = _seller_booking(db_session, owner, unit, monday, monday + dt.timedelta(days=2), phone="+2348055555555")
    flagged = client.post(f"/stays/bookings/{first.id}/flags", json={"reason": "damage", "note": "Broke the TV"})
    assert flagged.status_code == 201
    later = _seller_booking(db_session, owner, unit, monday + dt.timedelta(days=7), monday + dt.timedelta(days=9),
                            name="Ada again", phone="0805 555 5555")
    stranger = _seller_booking(db_session, owner, unit, monday + dt.timedelta(days=14),
                               monday + dt.timedelta(days=16), name="Other", phone="08066666666")
    assert client.get(f"/stays/bookings/{later.id}").json()["flags"][0]["note"] == "Broke the TV"
    assert client.get(f"/stays/bookings/{stranger.id}").json()["flags"] == []
    assert "Broke the TV" not in str(client.get("/public/store/teststore").json())
    _member(db_session, owner, monkeypatch)  # housekeeping staff never see private flags
    assert client.get(f"/stays/bookings/{later.id}").json()["flags"] == []
    assert "Broke the TV" not in str(client.get("/stays/front-desk").json())
    assert client.get("/stays/flags").status_code == 403


# ── Nightly report & niche ────────────────────────────────────────────────────


def test_nightly_report_is_sent_once_per_night(db_session, stay_store, monkeypatch):
    owner, unit, _, _ = stay_store
    owner.business_niche = "hotel"
    db_session.commit()
    sent = []
    monkeypatch.setattr(stay_automation, "notify_host", lambda own, subject, msg: sent.append(msg) or True)
    today = stays.lagos_today()
    _seller_booking(db_session, owner, unit, today, today + dt.timedelta(days=2))
    at = _lagos(today, 23)
    assert hotel.send_nightly_reports(db_session, at) == 1
    assert hotel.send_nightly_reports(db_session, at + dt.timedelta(minutes=5)) == 0
    assert len(sent) == 1 and "1 of 1 rooms occupied (100%)" in sent[0]
    row = db_session.query(StayNightlyReport).one()
    assert row.sent_at and row.data["arrivals"] == 1


def test_hotel_niche_is_suggested_from_hotel_words(db_session):
    owner = models.User(name="H", email="hotel-niche@example.com")
    db_session.add(owner)
    db_session.flush()
    db_session.add(Product(user_id=owner.id, sku="H1", name="Deluxe room", description="Palm Guest House",
                           selling_price=1, fulfilment_type="stay"))
    db_session.commit()
    assert "hotel" in business_niche.NICHES
    assert business_niche.suggest(db_session, owner.id) == "hotel"
    assert db_session.query(StayHousekeepingTask).count() == 0


# ── Every stay sale goes through a sent, fee-charged invoice ──────────────────


@pytest.fixture
def sent(monkeypatch):
    from app.workers.tasks import stay_tasks

    monkeypatch.setattr(stay_tasks.send_checkin_pack, "delay", lambda booking_id: None)
    out: list[str] = []
    monkeypatch.setattr(stay_automation, "send_invoice", lambda db, invoice: out.append(invoice.invoice_id) or {})
    return out


def _stay_invoices(db, owner):
    db.expire_all()
    return db.query(models.Invoice).filter_by(issuer_id=owner.id).order_by(models.Invoice.id).all()


def test_paid_deposit_creates_and_sends_the_balance_invoice_once(client, db_session, stay_store, monkeypatch, sent):
    owner, unit, _, _ = stay_store
    owner.wallet_balance_kobo = 10_000_000
    db_session.commit()
    monday = _monday()
    assert client.post(REQUESTS, json=_request_payload(unit, monday, monday + dt.timedelta(days=2))).status_code == 201
    deposit_id = _invoice(client, monkeypatch, _request_id(db_session), deposit_amount="50000").json()["invoice_id"]
    assert client.patch(f"/invoices/{deposit_id}", json={"status": "paid"}).status_code == 200
    booking = db_session.query(StayBooking).one()
    wallet = db_session.get(models.User, owner.id).wallet_balance_kobo

    first = stay_automation.create_balance_invoice(db_session, booking.id, notify=False)
    assert stay_automation.create_balance_invoice(db_session, booking.id, notify=False) is None
    stay_automation.run(db_session)  # the sweep never makes a second one
    balances = [i for i in _stay_invoices(db_session, owner) if i.invoice_id != deposit_id]
    assert [b.invoice_id for b in balances] == [first.invoice_id] and sent == [first.invoice_id]
    assert balances[0].amount == Decimal("75000") and balances[0].caution_amount == Decimal("20000")
    assert db_session.get(models.User, owner.id).wallet_balance_kobo < wallet  # the normal invoice fee applies

    url = f"/stays/bookings/{booking.id}/balance"
    assert client.post(url, json={"waive": True}).status_code == 422  # the caution fee rides on the balance
    assert client.post(url, json={"amount": "10000"}).status_code == 422
    edited = client.post(url, json={"amount": "30000"})
    assert edited.status_code == 200, edited.text
    rows = {i.invoice_id: i for i in _stay_invoices(db_session, owner)}
    assert rows[first.invoice_id].status == "cancelled"
    new = rows[edited.json()["balance_invoice_id"]]
    assert new.amount == Decimal("30000") and new.status == "pending" and sent[-1] == new.invoice_id
    assert edited.json()["balance"]["amount"] == "30000.00"


def _log_body(unit, day, **extra):
    return {
        "customer_name": "Caller", "customer_phone": "+2348011111111",
        "items": [{"product_id": unit.id, "quantity": 1, "unit_price": "90000"}],
        "check_in": day.isoformat(), "check_out": (day + dt.timedelta(days=1)).isoformat(), "guests": 2, **extra,
    }


def test_logged_stays_are_always_invoiced_and_sent(client, db_session, stay_store, sent):
    owner, unit, _, _ = stay_store
    owner.wallet_balance_kobo = 10_000_000
    db_session.commit()
    monday = _monday()
    unpaid = client.post("/inventory/storefront/requests/log", json=_log_body(unit, monday))
    assert unpaid.status_code == 201, unpaid.text
    (invoice,) = _stay_invoices(db_session, owner)
    assert invoice.status == "pending" and invoice.amount == Decimal("115000") and sent == [invoice.invoice_id]
    assert db_session.query(StayBooking).one().secured_at is None  # secured once the guest pays

    paid = client.post("/inventory/storefront/requests/log", json=_log_body(
        unit, monday + dt.timedelta(days=3), confirmed=True, paid_via="cash"))
    assert paid.status_code == 201, paid.text
    cash = _stay_invoices(db_session, owner)[-1]
    assert cash.status == "paid" and cash.payment_method == "cash" and sent[-1] == cash.invoice_id
    assert db_session.query(StayBooking).filter_by(request_id=paid.json()["id"]).one().secured_at
    bad = client.post("/inventory/storefront/requests/log", json=_log_body(unit, monday, paid_via="cash"))
    assert bad.status_code == 422  # a payment method only with a confirmed (paid) stay

    owner.online_terms_v1_at = dt.datetime.now(dt.timezone.utc)
    owner.online_payments_opt_in = True
    owner.account_name = owner.account_name or "Test Store"
    db_session.commit()
    assert owner.online_payments_active
    online = client.post("/inventory/storefront/requests/log", json=_log_body(
        unit, monday + dt.timedelta(days=6), confirmed=True, paid_via="transfer"))
    assert online.status_code == 409 and "invoice link" in online.json()["detail"]
    assert len(_stay_invoices(db_session, owner)) == 2 and db_session.query(StayBooking).count() == 2


def test_walk_ins_are_invoiced_and_early_check_out_adjusts_the_invoice(client, db_session, stay_store, sent):
    owner, unit, _, _ = stay_store
    owner.wallet_balance_kobo = 10_000_000
    unit.weekend_price = None  # same price every night, so the result doesn't depend on today's weekday
    unit.units_available = 2
    db_session.commit()
    today = stays.lagos_today()
    walk = {"product_id": unit.id, "customer_name": "Tunde", "customer_phone": "08022222222",
            "check_out": (today + dt.timedelta(days=3)).isoformat(), "unit_price": "120000"}
    unpaid = client.post("/stays/front-desk/walk-in", json=walk)
    assert unpaid.status_code == 201, unpaid.text
    assert unpaid.json()["checked_in_at"]
    (first,) = _stay_invoices(db_session, owner)
    assert first.status == "pending" and sent == [first.invoice_id]
    paid = client.post("/stays/front-desk/walk-in", json=walk | {"customer_name": "Bola", "paid_via": "pos"})
    assert paid.status_code == 201, paid.text
    pos = _stay_invoices(db_session, owner)[-1]
    assert pos.status == "paid" and pos.payment_method == "pos" and sent[-1] == pos.invoice_id

    # Leaving after one night: the unpaid invoice is reissued (and sent) for the night used.
    report = client.post(f"/stays/bookings/{unpaid.json()['id']}/check-out", json={})
    assert report.status_code == 200 and report.json()["early_checkout"]["unused_nights"] == 2
    assert report.json()["early_checkout"]["released"] is False
    booking = db_session.get(StayBooking, paid.json()["id"])
    db_session.expire_all()
    out = client.post(f"/stays/bookings/{booking.id}/check-out", json={"release_unused_nights": True}).json()
    early = out["early_checkout"]
    assert early["released"] and early["unused_amount"] == "80000.00" and early["refund_due"] == "80000.00"
    assert out["check_out"] == (today + dt.timedelta(days=1)).isoformat()
    assert _stay_invoices(db_session, owner)[-1].status == "paid"  # paid invoices are never edited
    assert stays.is_available(db_session, unit, today + dt.timedelta(days=1), today + dt.timedelta(days=3), 1)


def test_early_check_out_reissues_an_unpaid_stay_invoice(client, db_session, stay_store, sent):
    owner, unit, _, _ = stay_store
    owner.wallet_balance_kobo = 10_000_000
    unit.weekend_price = None  # same price every night, so the result doesn't depend on today's weekday
    db_session.commit()
    today = stays.lagos_today()
    walk = client.post("/stays/front-desk/walk-in", json={
        "product_id": unit.id, "customer_name": "Tunde", "customer_phone": "08022222222",
        "check_out": (today + dt.timedelta(days=3)).isoformat(), "unit_price": "120000",
    }).json()
    (old,) = _stay_invoices(db_session, owner)
    wallet = db_session.get(models.User, owner.id).wallet_balance_kobo
    out = client.post(f"/stays/bookings/{walk['id']}/check-out", json={"release_unused_nights": True})
    assert out.status_code == 200, out.text
    early = out.json()["early_checkout"]
    assert early["credited"] == "80000.00" and early["refund_due"] == "0.00"
    rows = _stay_invoices(db_session, owner)
    assert rows[0].status == "cancelled" and rows[1].status == "pending"
    assert rows[1].amount == old.amount - Decimal("80000") and sent[-1] == rows[1].invoice_id
    # The reissued invoice is charged like any other; cancelling the first never refunds its fee.
    assert db_session.get(models.User, owner.id).wallet_balance_kobo < wallet
