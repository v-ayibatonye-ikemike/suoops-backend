import datetime as dt
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models import models
from app.models.group_order_models import GroupOrder
from app.models.integrity_models import WalletEntry
from app.models.ops_models import DeliveryCash, OpsSettings
from app.models.team_models import Team, TeamMember
from app.models.whatsapp_models import WhatsAppOutbound
from app.services import cod, ops_board
from tests.test_storefront_checkout_safety import (
    INBOX,
    manual_store,  # noqa: F401 - shared fixture
)

LOG = f"{INBOX}/log"
LAGOS = ops_board.LAGOS


@pytest.fixture(autouse=True)
def _quiet_invoice_delivery(monkeypatch):
    monkeypatch.setattr(
        "app.services.notification_service.NotificationService.send_invoice_notification",
        AsyncMock(return_value={"email": True, "whatsapp": False}),
    )


def _lagos_noon(days: int) -> str:
    day = ops_board.lagos_today() + dt.timedelta(days=days)
    return dt.datetime.combine(day, dt.time(12), LAGOS).isoformat()


def _log(client, product_id, **extra):
    body = {
        "customer_name": "Ada Obi", "customer_phone": "0803 123 4567", "customer_email": "ada@example.com",
        "items": [{"product_id": product_id, "quantity": 2, "unit_price": "9500"}],
        "fulfilment_method": "delivery", "delivery_address": "5 Admiralty Way, Lekki, Lagos",
        "rider_name": "Musa Bello", "rider_phone": "08051112222", **extra,
    }
    response = client.post(LOG, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _invoice(client, logged):
    row = next(item for item in client.get(INBOX).json()["items"] if item["id"] == logged["id"])
    response = client.post("/invoices/", json={
        "customer_name": row["customer_name"], "amount": row["amount"], "lines": row["lines"],
        "storefront_request_id": row["id"],
    })
    assert response.status_code == 200, response.text
    return response.json()


def _ride(client, request_id):
    link = client.post(f"{INBOX}/{request_id}/rider-link", json={}).json()
    return f"/public/ride/{link['rider_url'].rsplit('/', 1)[1]}"


def _card(board, key):
    return next(item for item in board["items"] if item["key"] == key)


def _user(db_session, email, name):
    user = models.User(email=email, name=name, phone=None)
    db_session.add(user)
    db_session.flush()
    return user


def _act_as(monkeypatch, user_id):
    for dep in (get_current_user_id, get_data_owner_id):
        monkeypatch.setitem(app.dependency_overrides, dep, lambda: user_id)


# ── Pure board logic ──────────────────────────────────────────────────────────


def test_due_buckets_and_at_risk_use_lagos_days():
    today = dt.date(2026, 3, 10)
    late_night_utc = dt.datetime(2026, 3, 10, 23, 30, tzinfo=dt.UTC)  # already 11 March in Lagos
    assert ops_board.days_left(late_night_utc, today) == 1
    assert [ops_board.due_bucket(days, "todo") for days in (-1, 0, 1, 2, 6, 7, None)] == [
        "overdue", "today", "tomorrow", "this_week", "this_week", "later", "no_date",
    ]
    assert ops_board.due_bucket(-3, "done") == "later"  # finished work is never overdue
    assert ops_board.is_at_risk(2, "todo", 2) and ops_board.is_at_risk(0, "todo", 0)
    assert not ops_board.is_at_risk(3, "todo", 2)
    assert not ops_board.is_at_risk(1, "in_progress", 2)  # started
    assert not ops_board.is_at_risk(-1, "todo", 2)  # overdue is its own flag
    assert not ops_board.is_at_risk(None, "todo", 2)


def test_settlement_variance_math():
    handover = Mock(amount=Decimal("5000"), id=1, method="cash", note=None, created_at=None)
    rider = cod.RiderDay(key="2348051112222", name="Musa", jobs=[
        cod.Job(1, Decimal("10000"), Decimal("8000"), "cash"),
        cod.Job(2, Decimal("5000"), Decimal("6000"), "transfer"),
        cod.Job(3, Decimal("3000")),
    ], handovers=[handover])
    out = cod.summarise(rider)
    assert out["expected"] == "18000.00" and out["expected_delivered"] == "15000.00"
    assert out["collected_cash"] == "8000.00" and out["collected_transfer"] == "6000.00"
    assert out["short"] == "2000.00" and out["over"] == "1000.00"
    assert out["to_hand_over"] == "3000.00"  # only cash is with the rider
    assert set(out["flags"]) == {"short", "over", "cash_with_rider", "not_delivered"} and not out["settled"]

    clean = cod.summarise(cod.RiderDay(key="k", name="Ife", jobs=[cod.Job(1, Decimal("100"), Decimal("100"), "cash")],
                                       handovers=[Mock(amount=Decimal("100"), id=2, method="cash", note=None,
                                                       created_at=None)]))
    assert clean["flags"] == [] and clean["settled"]


def test_delivery_code_is_hashed_and_locks_after_five_wrong_tries():
    cash = DeliveryCash(request_id=7, user_id=1, code_failures=0)
    cash.code_hash = cod.code_hash(7, "0420")
    assert "0420" not in cash.code_hash and len(cash.code_hash) == 64
    assert cash.code_hash != cod.code_hash(8, "0420")  # bound to the delivery
    assert cod.check_code(cash, 7, None) == "missing" and cash.code_failures == 0
    assert [cod.check_code(cash, 7, "1111") for _ in range(4)] == ["wrong"] * 4
    assert cod.check_code(cash, 7, "2222") == "locked"
    assert cod.check_code(cash, 7, "0420") == "locked"  # the right code no longer works once locked
    cash.code_failures = 0
    assert cod.check_code(cash, 8, "0420") == "wrong"
    assert cod.check_code(cash, 7, "04-20") == "ok" and cash.code_verified_at is not None


def test_bulk_parse_reads_from_the_right_and_reports_bad_rows():
    text = (
        "12 Allen Avenue, Ikeja, Lagos, 08031234567, 15000, 2500\n"
        "3 Bode Thomas, Surulere, 0805 111 2222, 0\n"
        "Nowhere, notaphone, 100, 200\n"
    )
    rows, errors = cod.parse_bulk(text, Decimal("2000"))
    assert [r["address"] for r in rows] == ["12 Allen Avenue, Ikeja, Lagos", "3 Bode Thomas, Surulere"]
    assert rows[0]["phone"] == "+2348031234567" and rows[0]["cod_amount"] == "15000.00" and rows[0]["fee"] == "2500.00"
    assert rows[1]["cod_amount"] is None and rows[1]["fee"] == "2000.00"  # merchant's default fee
    assert errors == [{"line": 3, "error": "Use: address, receiver phone, COD amount, fee."}]

    tabbed, errors = cod.parse_bulk(
        "Name\tPhone\tAddress\tCOD\tFee\nIfe\t08031234567\t4 Awolowo Rd, Ikoyi\t₦7,500\t1500"
    )
    assert errors == [] and tabbed[0]["name"] == "Ife" and tabbed[0]["cod_amount"] == "7500.00"


# ── Board API ─────────────────────────────────────────────────────────────────


def test_board_groups_moves_and_flags_at_risk(client, db_session, manual_store):  # noqa: F811
    owner, product, _, _ = manual_store
    logged = _log(client, product.id, needed_by=_lagos_noon(1))
    board = client.get("/ops/board").json()
    card = _card(board, f"order:{logged['id']}")
    assert card["stage"] == "todo" and card["payment"] == "not_invoiced" and card["moves"] == []
    assert card["due_bucket"] == "tomorrow" and card["at_risk"] and card["blocked_reason"]
    assert client.post(f"/ops/board/items/order/{logged['id']}/stage", json={"stage": "in_progress"}).status_code == 409

    _invoice(client, logged)
    card = _card(client.get("/ops/board").json(), f"order:{logged['id']}")
    assert card["payment"] == "unpaid" and card["moves"] == ["in_progress", "ready", "done"]

    move = f"/ops/board/items/order/{logged['id']}/stage"
    assert client.post(move, json={"stage": "in_progress"}).json() == {"stage": "in_progress"}
    row = db_session.get(models.StorefrontRequest, logged["id"])
    db_session.refresh(row)
    assert row.fulfilment_status == "preparing"
    assert not _card(client.get("/ops/board").json(), f"order:{logged['id']}")["at_risk"]

    # A delivery order is "ready" on the board while the rider can still start the run.
    assert client.post(move, json={"stage": "ready"}).json() == {"stage": "ready"}
    db_session.refresh(row)
    assert row.fulfilment_status == "preparing"
    ride = _ride(client, logged["id"])
    assert client.get(ride).json()["actions"][0] == "out_for_delivery"
    assert client.post(move, json={"stage": "todo"}).json() == {"stage": "todo"}
    db_session.refresh(row)
    assert row.fulfilment_status is None

    assert client.put("/ops/settings", json={"at_risk_days": 0}).json()["at_risk_days"] == 0
    assert not _card(client.get("/ops/board").json(), f"order:{logged['id']}")["at_risk"]
    assert client.put("/ops/settings", json={"at_risk_days": 99}).status_code == 422


def test_group_orders_are_on_the_board(client, db_session, manual_store):  # noqa: F811
    owner, _, _, _ = manual_store
    group = GroupOrder(user_id=owner.id, title="Aso ebi for Tola's wedding", unit_price=Decimal("25000"),
                       options=[], token="g" * 30, organiser_token="o" * 30,
                       deadline=dt.datetime.now(dt.UTC) - dt.timedelta(days=2))
    db_session.add(group)
    db_session.commit()
    card = _card(client.get("/ops/board").json(), f"group:{group.id}")
    assert card["kind"] == "group" and card["due_bucket"] == "overdue" and card["overdue"]
    path = f"/ops/board/items/group/{group.id}"
    assert client.post(f"{path}/stage", json={"stage": "in_progress"}).json() == {"stage": "in_progress"}
    assert client.put(f"{path}/due", json={"due_at": _lagos_noon(5)}).status_code == 200
    card = _card(client.get("/ops/board").json(), f"group:{group.id}")
    assert card["stage"] == "in_progress" and card["due_bucket"] == "this_week"


def test_assignees_are_team_members_and_my_jobs_filter(client, db_session, manual_store, monkeypatch):  # noqa: F811
    owner, product, _, _ = manual_store
    member = _user(db_session, "tailor@example.com", "Bisi Tailor")
    stranger = _user(db_session, "other@example.com", "Other Shop")
    team = Team(name="Shop", admin_user_id=owner.id)
    db_session.add(team)
    db_session.flush()
    db_session.add(TeamMember(user_id=member.id, team_id=team.id))
    db_session.commit()
    first = _log(client, product.id)
    second = _log(client, product.id, customer_name="Kemi")

    assign = f"/ops/board/items/order/{first['id']}/assignee"
    assert client.put(assign, json={"user_id": stranger.id}).status_code == 422
    assert client.put(assign, json={"user_id": member.id}).json()["assignee"]["name"] == "Bisi Tailor"
    keys = [i["key"] for i in client.get(f"/ops/board?assignee={member.id}").json()["items"]]
    assert keys == [f"order:{first['id']}"]
    assert f"order:{second['id']}" in [i["key"] for i in client.get("/ops/board?assignee=unassigned").json()["items"]]

    # The member sees the owner's board and "my jobs"; only the admin can reassign.
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: member.id)
    mine = client.get("/ops/board?assignee=me").json()["items"]
    assert [i["key"] for i in mine] == [f"order:{first['id']}"]
    assert client.put(assign, json={"user_id": None}).status_code == 403


def test_other_businesses_cannot_touch_the_board_or_cash(client, db_session, manual_store, monkeypatch):  # noqa: F811
    owner, product, _, _ = manual_store
    logged = _log(client, product.id)
    _invoice(client, logged)
    stranger = _user(db_session, "rival@example.com", "Rival")
    db_session.commit()
    _act_as(monkeypatch, stranger.id)
    assert client.get("/ops/board").json()["items"] == []
    assert client.post(f"/ops/board/items/order/{logged['id']}/stage", json={"stage": "done"}).status_code == 404
    assert client.put(f"/ops/board/items/order/{logged['id']}/assignee", json={"user_id": None}).status_code == 404
    assert client.put(f"/ops/deliveries/{logged['id']}/cod", json={}).status_code == 404
    assert client.get("/ops/deliveries").json()["deliveries"] == []


# ── Digest ────────────────────────────────────────────────────────────────────


def test_morning_digest_is_sent_once_per_day(client, db_session, manual_store, monkeypatch):  # noqa: F811
    owner, product, _, _ = manual_store
    logged = _log(client, product.id)
    _invoice(client, logged)
    row = db_session.get(models.StorefrontRequest, logged["id"])
    row.needed_by = dt.datetime.fromisoformat(_lagos_noon(-1))
    db_session.commit()
    sent = Mock(return_value=True)
    monkeypatch.setattr(ops_board.orders, "notify_seller", sent)
    now = models.utcnow()
    assert owner.id in ops_board.digest_candidates(db_session, now)
    assert ops_board.send_all_digests(db_session, now) == {"businesses": 1, "sent": 1}
    assert "Overdue (1)" in sent.call_args.args[3] and "Ada Obi" in sent.call_args.args[3]
    assert ops_board.send_digest(db_session, owner.id, now) is False
    assert sent.call_count == 1
    assert db_session.get(OpsSettings, owner.id).digest_sent_on == ops_board.lagos_today(now)
    # The next day it goes again; switching it off stops it.
    tomorrow = now + dt.timedelta(days=1)
    assert ops_board.send_digest(db_session, owner.id, tomorrow) is True
    client.put("/ops/settings", json={"digest_enabled": False})
    assert ops_board.send_digest(db_session, owner.id, tomorrow + dt.timedelta(days=1)) is False
    assert sent.call_count == 2


def test_cancelled_bookings_and_orders_stay_off_the_board_and_digest(client, db_session, manual_store):  # noqa: F811
    owner, product, _, _ = manual_store
    logged = _log(client, product.id)
    _invoice(client, logged)
    row = db_session.get(models.StorefrontRequest, logged["id"])
    row.needed_by = dt.datetime.fromisoformat(_lagos_noon(-1))
    db_session.commit()
    now = models.utcnow()
    assert owner.id in ops_board.digest_candidates(db_session, now)
    row.fulfilment_status = "cancelled"  # e.g. a cancelled or no-show booking
    db_session.commit()
    assert owner.id not in ops_board.digest_candidates(db_session, now)
    keys = [item["key"] for item in client.get("/ops/board").json()["items"]]
    assert f"order:{logged['id']}" not in keys


# ── Cash on delivery ──────────────────────────────────────────────────────────


def test_cod_with_delivery_code_flags_short_cash_and_leaves_the_invoice_open(
    client, db_session, manual_store, monkeypatch,  # noqa: F811
):
    owner, product, _, notify = manual_store
    logged = _log(client, product.id)
    invoice = _invoice(client, logged)
    ride = _ride(client, logged["id"])
    codes = iter(["0420", "7531"])
    monkeypatch.setattr(cod, "new_code", lambda: next(codes))

    response = client.put(f"/ops/deliveries/{logged['id']}/cod", json={"require_code": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["cod_amount"] == "19000.00" and body["code_required"] and body["code_sent_via"] == "email"
    assert "0420" not in response.text  # the seller never sees the code
    assert any("0420" in str(call) for call in notify.call_args_list)
    stored = db_session.query(DeliveryCash).filter_by(request_id=logged["id"]).one()
    assert stored.code_hash == cod.code_hash(logged["id"], "0420")

    view = client.get(ride).json()
    assert view["cod_amount"] == "19000.00" and view["code_required"] and not view["code_locked"]
    assert client.post(f"{ride}/status", json={"status": "out_for_delivery"}).status_code == 200
    assert client.post(f"{ride}/status", json={"status": "completed"}).status_code == 409
    deliver = f"{ride}/deliver"
    cash = {"collected_amount": "15000", "method": "cash"}
    assert client.post(deliver, json=cash).status_code == 422
    wrong = client.post(deliver, json={**cash, "code": "9999"})
    assert wrong.status_code == 403 and "4 tries left" in wrong.text
    for _ in range(4):
        last = client.post(deliver, json={**cash, "code": "9999"})
    assert last.status_code == 423 and client.get(ride).json()["code_locked"]
    assert client.post(deliver, json={**cash, "code": "0420"}).status_code == 423

    assert client.post(f"/ops/deliveries/{logged['id']}/code").json()["code_locked"] is False
    assert client.post(deliver, json={**cash, "code": "0420"}).status_code == 403  # old code is gone
    done = client.post(deliver, json={**cash, "code": "7531"})
    assert done.status_code == 200, done.text
    assert done.json()["stage"] == "completed" and done.json()["variance"] == "-4000.00"

    saved = db_session.query(models.Invoice).filter_by(invoice_id=invoice["invoice_id"]).one()
    db_session.refresh(saved)
    # Short cash isn't booked anywhere: the invoice stays open for the seller to record what they got.
    assert db_session.query(models.InvoicePayment).filter_by(invoice_id=saved.id).count() == 0
    assert saved.status == "pending" and saved.balance_due == Decimal("19000.00")
    assert client.post(deliver, json={**cash, "code": "7531"}).status_code == 409  # can't collect twice

    day = client.get("/ops/settlement").json()
    rider = day["riders"][0]
    assert rider["rider_name"] == "Musa Bello" and rider["short"] == "4000.00"
    assert rider["to_hand_over"] == "15000.00" and "cash_with_rider" in rider["flags"]
    handover = client.post("/ops/settlement/handover", json={
        "rider_key": rider["rider_key"], "rider_name": "Musa Bello", "date": day["date"], "amount": "15000",
    })
    assert handover.status_code == 201
    rider = handover.json()["riders"][0]
    assert rider["to_hand_over"] == "0.00" and rider["flags"] == ["short"]


def test_rider_cash_puts_the_invoice_awaiting_the_sellers_confirmation(client, db_session, manual_store):  # noqa: F811
    owner, product, _, _ = manual_store
    logged = _log(client, product.id)
    invoice = _invoice(client, logged)
    ride = _ride(client, logged["id"])
    active = next(o for o in client.get(f"{INBOX}/active").json()["items"] if o["id"] == logged["id"])
    assert active["cod_pending"] is False and active["cod_amount"] is None
    too_much = client.put(f"/ops/deliveries/{logged['id']}/cod", json={"amount": "25000"})
    assert too_much.status_code == 422 and "its own invoice" in too_much.text
    assert client.put(f"/ops/deliveries/{logged['id']}/cod", json={}).json()["code_required"] is False
    active = next(o for o in client.get(f"{INBOX}/active").json()["items"] if o["id"] == logged["id"])
    assert active["cod_pending"] is True and active["cod_amount"] == "19000.00"
    done = client.post(f"{ride}/deliver", json={"collected_amount": "20000", "method": "transfer"})
    assert done.status_code == 200 and done.json()["variance"] == "1000.00"
    saved = db_session.query(models.Invoice).filter_by(invoice_id=invoice["invoice_id"]).one()
    db_session.refresh(saved)
    # Like a buyer's "I've paid": the seller confirms on the invoice; nothing is booked elsewhere.
    assert saved.status == "awaiting_confirmation" and not saved.amount_paid
    assert db_session.query(models.InvoicePayment).count() == 0
    cash = db_session.query(DeliveryCash).filter_by(request_id=logged["id"]).one()
    assert cash.recorded_payment == Decimal("19000.00") and cash.collected_amount == Decimal("20000.00")
    listed = next(d for d in client.get("/ops/deliveries").json()["deliveries"] if d["id"] == logged["id"])
    assert listed["invoice_id"] == invoice["invoice_id"] and listed["invoice_status"] == "awaiting_confirmation"
    assert client.patch(f"/invoices/{invoice['invoice_id']}", json={"status": "paid"}).status_code == 200
    db_session.refresh(saved)
    assert saved.status == "paid"
    rider = client.get("/ops/settlement").json()["riders"][0]
    assert rider["over"] == "1000.00" and rider["to_hand_over"] == "0.00"  # paid by transfer


def test_rider_token_only_reaches_its_own_delivery(client, db_session, manual_store):  # noqa: F811
    owner, product, _, _ = manual_store
    first = _log(client, product.id)
    second = _log(client, product.id, customer_name="Kemi")
    for logged in (first, second):
        _invoice(client, logged)
        client.put(f"/ops/deliveries/{logged['id']}/cod", json={})
    ride = _ride(client, first["id"])
    assert client.post("/public/ride/" + "x" * 30 + "/deliver", json={}).status_code == 404
    assert client.post(f"{ride}/deliver", json={"collected_amount": "19000", "method": "cash"}).status_code == 200
    untouched = db_session.query(DeliveryCash).filter_by(request_id=second["id"]).one()
    db_session.refresh(untouched)
    assert untouched.collected_at is None
    assert db_session.get(models.StorefrontRequest, second["id"]).fulfilment_status is None


# ── Merchants (dispatch) ──────────────────────────────────────────────────────


def test_merchant_bulk_deliveries_invoice_receivers_and_merchant_before_dispatch(
    client, db_session, manual_store, monkeypatch,  # noqa: F811
):
    owner, _, _, _ = manual_store
    owner = db_session.get(models.User, owner.id)
    owner.wallet_balance_kobo = 100_000
    db_session.commit()
    merchant = client.post("/ops/merchants", json={
        "name": "Ada Fabrics", "phone": "08031112222", "pickup_address": "Balogun Market, Lagos Island",
        "default_fee": "2000",
    })
    assert merchant.status_code == 201, merchant.text
    merchant_id = merchant.json()["id"]
    text = "12 Allen Avenue, Ikeja, 08031234567, 15000, 2500\n3 Bode Thomas, Surulere, 08051112223, 8000"
    bulk = f"/ops/merchants/{merchant_id}/deliveries/bulk"
    preview = client.post(bulk, json={"text": text}).json()
    assert len(preview["rows"]) == 2 and preview["created"] == []
    assert client.post(bulk, json={"text": text + "\nbad row", "dry_run": False}).json()["created"] == []
    assert db_session.query(models.Invoice).count() == 0
    added = client.post(bulk, json={"text": text, "dry_run": False}).json()
    created = added["created"]
    assert len(created) == 2 and added["receiver_invoices"] == 2 and added["receiver_invoice_errors"] == []
    # Cash on delivery is never off-invoice: each receiver got an invoice for their amount.
    receiver = {inv.customer.phone[-4:]: inv for inv in db_session.query(models.Invoice).all()}
    assert {k: inv.amount for k, inv in receiver.items()} == {"4567": Decimal("15000.00"), "2223": Decimal("8000.00")}
    assert all(inv.status == "pending" for inv in receiver.values())

    deliveries = {d["id"]: d for d in client.get("/ops/deliveries").json()["deliveries"]}
    first = deliveries[created[0]]
    assert first["is_merchant_job"] and first["cod_amount"] == "15000.00"
    assert first["merchant"]["name"] == "Ada Fabrics" and first["invoice_id"] == receiver["4567"].invoice_id
    assert first["dispatch_blocked"] == cod.INVOICE_BEFORE_DISPATCH and first["fee_invoice_id"] is None

    ride = _ride(client, created[0])
    blocked = client.post(f"{ride}/status", json={"status": "out_for_delivery"})
    assert blocked.status_code == 409 and "Invoice the merchant" in blocked.text
    assert client.post(f"{ride}/deliver", json={"collected_amount": "15000", "method": "cash"}).status_code == 409
    statement = client.get(f"/ops/merchants/{merchant_id}/statement").json()
    assert statement["totals"]["deliveries_not_invoiced"] == 2 and statement["totals"]["fees_not_invoiced"] == "4500.00"

    billed = client.post(f"/ops/merchants/{merchant_id}/invoice", json={})  # undelivered jobs can be billed
    assert billed.status_code == 200 and billed.json()["deliveries"] == 2, billed.text
    assert client.get("/ops/deliveries").json()["deliveries"][0]["dispatch_blocked"] is None
    assert client.post(f"{ride}/status", json={"status": "out_for_delivery"}).status_code == 200
    assert client.post(f"{ride}/deliver", json={"collected_amount": "15000", "method": "cash"}).status_code == 200
    db_session.refresh(receiver["4567"])
    assert receiver["4567"].status == "awaiting_confirmation"  # the seller confirms it, like a transfer
    assert db_session.query(models.InvoicePayment).count() == 0
    confirm = client.patch(f"/invoices/{receiver['4567'].invoice_id}", json={"status": "paid"})
    assert confirm.status_code == 200, confirm.text
    db_session.refresh(receiver["4567"])
    assert receiver["4567"].status == "paid"

    statement = client.get(f"/ops/merchants/{merchant_id}/statement").json()
    assert statement["totals"] == {
        "deliveries": 2, "delivered": 1, "cod_expected": "23000.00", "cod_collected": "15000.00",
        "fees": "2500.00", "net_to_remit": "12500.00", "fees_not_invoiced": "0.00", "deliveries_not_invoiced": 0,
        "invoice_fee": None,
    }
    csv_response = client.get(f"/ops/merchants/{merchant_id}/statement?format=csv")
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert "Net to remit,12500.00" in csv_response.text

    other = _user(db_session, "rival2@example.com", "Rival")
    db_session.commit()
    _act_as(monkeypatch, other.id)
    assert client.get(f"/ops/merchants/{merchant_id}/statement").status_code == 404
    assert client.get("/ops/merchants").json()["merchants"] == []


def _deposit_order(client, product_id):
    logged = _log(client, product_id)
    row = next(item for item in client.get(INBOX).json()["items"] if item["id"] == logged["id"])
    response = client.post("/invoices/", json={
        "customer_name": row["customer_name"], "amount": row["amount"], "lines": row["lines"],
        "storefront_request_id": row["id"], "deposit_amount": "5000",
    })
    assert response.status_code == 200, response.text
    return logged, response.json()


def _order_payments(db_session, request_id):
    row = db_session.get(models.StorefrontRequest, request_id)
    db_session.refresh(row)
    invoices = [inv for inv in (row.invoice, row.balance_invoice) if inv is not None]
    for inv in invoices:
        db_session.refresh(inv)
    paid = sorted(p.amount for inv in invoices for p in db_session.query(models.InvoicePayment).filter_by(
        invoice_id=inv.id))
    return row, paid


def test_cod_on_paid_deposit_sends_the_balance_invoice_and_confirms_it_once(
    client, db_session, manual_store, monkeypatch,  # noqa: F811
):
    owner, product, _, _ = manual_store
    logged, deposit = _deposit_order(client, product.id)
    assert client.patch(f"/invoices/{deposit['invoice_id']}", json={"status": "paid"}).status_code == 200
    ride = _ride(client, logged["id"])
    listed = next(d for d in client.get("/ops/deliveries").json()["deliveries"] if d["id"] == logged["id"])
    assert listed["balance_invoice_fee"] == "50.00"  # shown before the seller turns on COD
    sent = AsyncMock(return_value={"email": True, "whatsapp": False})
    monkeypatch.setattr("app.services.notification_service.NotificationService.send_invoice_notification", sent)

    response = client.put(f"/ops/deliveries/{logged['id']}/cod", json={})
    assert response.status_code == 200, response.text
    assert response.json()["cod_amount"] == "14000.00"
    row = db_session.get(models.StorefrontRequest, logged["id"])
    db_session.refresh(row)
    assert row.balance_invoice is not None and row.balance_invoice.amount == Decimal("14000.00")
    assert response.json()["balance_invoice_sent"] == row.balance_invoice.invoice_id
    assert response.json()["balance_invoice_fee"] == "50.00"
    assert _fees(db_session, owner.id)[row.balance_invoice.invoice_id] == 5000
    # The receiver gets the balance invoice like any other (no silent invoices).
    assert sent.await_args.kwargs["customer_email"] == "ada@example.com"
    assert sent.await_args.kwargs["invoice"].invoice_id == row.balance_invoice.invoice_id
    balance_id = row.balance_invoice.id
    assert client.put(f"/ops/deliveries/{logged['id']}/cod", json={}).status_code == 200
    db_session.refresh(row)
    assert row.balance_invoice_id == balance_id and sent.await_count == 1

    done = client.post(f"{ride}/deliver", json={"collected_amount": "14000", "method": "cash"})
    assert done.status_code == 200, done.text
    db_session.refresh(row.balance_invoice)
    assert row.balance_invoice.status == "awaiting_confirmation"
    assert client.patch(f"/invoices/{row.balance_invoice.invoice_id}", json={"status": "paid"}).status_code == 200
    db_session.refresh(row.balance_invoice)
    assert row.balance_invoice.status == "paid"
    assert db_session.query(models.InvoicePayment).count() == 0
    assert db_session.query(models.Invoice).filter(models.Invoice.invoice_type == "revenue").count() == 2


def test_cod_on_unpaid_deposit_collects_only_the_deposit_invoice(client, db_session, manual_store):  # noqa: F811
    owner, product, _, _ = manual_store
    logged, deposit = _deposit_order(client, product.id)
    ride = _ride(client, logged["id"])
    assert client.put(f"/ops/deliveries/{logged['id']}/cod", json={"amount": "19000"}).status_code == 422
    response = client.put(f"/ops/deliveries/{logged['id']}/cod", json={})
    assert response.status_code == 200 and response.json()["cod_amount"] == "5000.00"

    done = client.post(f"{ride}/deliver", json={"collected_amount": "5000", "method": "cash"})
    assert done.status_code == 200, done.text
    row = db_session.get(models.StorefrontRequest, logged["id"])
    db_session.refresh(row)
    db_session.refresh(row.invoice)
    assert row.invoice.status == "awaiting_confirmation" and row.balance_invoice is None
    assert db_session.query(models.InvoicePayment).count() == 0


def test_receiver_tracking_shows_what_to_pay_never_the_merchant_fee(client, db_session, manual_store):  # noqa: F811
    merchant_id = client.post("/ops/merchants", json={"name": "Ada Fabrics", "default_fee": "2750"}).json()["id"]
    text = "12 Allen Avenue, Ikeja, 08031234567, 15000, 2650\n3 Bode Thomas, Surulere, 08051112223, 0, 3150"
    created = client.post(f"/ops/merchants/{merchant_id}/deliveries/bulk",
                          json={"text": text, "dry_run": False}).json()["created"]
    tracked = []
    for request_id in created:
        token = db_session.get(models.StorefrontRequest, request_id).tracking_token
        response = client.get(f"/public/orders/{token}")
        assert response.status_code == 200, response.text
        assert "2650" not in response.text and "3150" not in response.text and "2750" not in response.text
        tracked.append(response.json())
    assert tracked[0]["merchant_job"] and tracked[0]["amount"] == "15000.00"
    assert tracked[0]["cod_amount"] == "15000.00" and tracked[0]["already_paid"] is False
    assert tracked[1]["amount"] == "0.00" and tracked[1]["cod_amount"] is None and tracked[1]["already_paid"] is True


# ── Merchant fee invoices (every sale goes through a SuoOps invoice) ──────────


def _merchant_jobs(client, text, **merchant):
    body = {"name": "Ada Fabrics", "phone": "08031112222", "email": "ada.fabrics@example.com", **merchant}
    merchant_id = client.post("/ops/merchants", json=body).json()["id"]
    created = client.post(
        f"/ops/merchants/{merchant_id}/deliveries/bulk", json={"text": text, "dry_run": False},
    ).json()["created"]
    return merchant_id, created


def _deliver(client, request_id, collected="0"):
    ride = _ride(client, request_id)
    assert client.post(f"{ride}/status", json={"status": "out_for_delivery"}).status_code == 200
    done = client.post(f"{ride}/deliver", json={"collected_amount": collected, "method": "cash"})
    assert done.status_code == 200, done.text


def _fees(db_session, owner_id):
    return {e.reference: -e.amount_kobo for e in db_session.query(WalletEntry).filter_by(
        user_id=owner_id, kind="invoice_fee")}


def _more_jobs(client, merchant_id, text):
    created = client.post(
        f"/ops/merchants/{merchant_id}/deliveries/bulk", json={"text": text, "dry_run": False},
    ).json()["created"]
    return created


def test_invoice_merchant_bills_each_job_once_with_the_normal_fee(
    client, db_session, manual_store, monkeypatch,  # noqa: F811
):
    owner, _, _, _ = manual_store
    owner = db_session.get(models.User, owner.id)
    owner.wallet_balance_kobo = 100_000
    db_session.commit()
    sent = AsyncMock(return_value={"email": True, "whatsapp": False})
    monkeypatch.setattr("app.services.notification_service.NotificationService.send_invoice_notification", sent)
    text = ("12 Allen Avenue, Ikeja, 08031234567, 0, 2500\n"
            "3 Bode Thomas, Surulere, 08051112223, 0, 1500\n"
            "7 Free Lane, Yaba, 08061112225, 0, 0")
    merchant_id, (first, second, free) = _merchant_jobs(client, text)
    invoice_path = f"/ops/merchants/{merchant_id}/invoice"

    card = _card(client.get("/ops/board").json(), f"order:{first}")
    assert card["invoice_needed"] == "merchant_fee" and card["merchant_id"] == merchant_id
    assert card["blocked_reason"] == "Invoice merchant before dispatch."

    billed = client.post(invoice_path, json={})
    assert billed.status_code == 200, billed.text
    body = billed.json()
    assert body["amount"] == "4000.00" and body["deliveries"] == 3 and body["remaining"] == 0
    assert body["sent_to"] == ["WhatsApp", "email"]
    # The normal wallet fee, charged through the usual invoice path (the free delivery is on it too).
    assert _fees(db_session, owner.id) == {body["invoice_id"]: 5000} and body["suoops_fee"] == "50.00"
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=body["invoice_id"]).one()
    assert invoice.status == "pending" and invoice.customer.name == "Ada Fabrics"
    assert [line.description.split(" on ")[0] for line in invoice.lines] == [
        f"Delivery #{first}", f"Delivery #{second}", f"Delivery #{free}"]
    assert invoice.lines[-1].unit_price == Decimal("0")
    assert sent.await_count == 1 and sent.await_args.kwargs["customer_email"] == "ada.fabrics@example.com"
    assert db_session.query(WhatsAppOutbound).filter_by(invoice_id=invoice.id).count() == 1
    assert client.post(invoice_path, json={}).status_code == 409  # never billed twice
    card = _card(client.get("/ops/board").json(), f"order:{first}")
    assert card["invoice_needed"] is None and card["blocked_reason"] is None
    _deliver(client, first)
    _deliver(client, second)

    statement = client.get(f"/ops/merchants/{merchant_id}/statement").json()
    by_id = {item["request_id"]: item for item in statement["items"]}
    assert by_id[first]["fee_invoice_id"] == body["invoice_id"] and by_id[free]["fee_invoice_id"] == body["invoice_id"]
    assert statement["totals"]["fees_not_invoiced"] == "0.00" and statement["totals"]["invoice_fee"] is None
    assert db_session.query(models.Invoice).count() == 1

    (third,) = _more_jobs(client, merchant_id, "9 Awolowo Road, Ikoyi, 08061112224, 0, 1000")
    totals = client.get(f"/ops/merchants/{merchant_id}/statement").json()["totals"]
    assert totals["deliveries_not_invoiced"] == 1 and totals["invoice_fee"] == "50.00"
    assert client.get("/ops/merchants").json()["invoice_fee_from"] == "50.00"
    again = client.post(invoice_path, json={}).json()
    assert again["amount"] == "1000.00" and again["deliveries"] == 1
    assert client.patch(f"/invoices/{again['invoice_id']}", json={"status": "cancelled"}).status_code == 200
    rebilled = client.post(invoice_path, json={}).json()  # a cancelled invoice frees the job
    assert rebilled["amount"] == "1000.00" and rebilled["invoice_id"] != again["invoice_id"]
    # Cancelling never refunds the SuoOps fee; the new invoice pays its own.
    assert _fees(db_session, owner.id) == {body["invoice_id"]: 5000, again["invoice_id"]: 5000,
                                           rebilled["invoice_id"]: 5000}
    db_session.refresh(owner)
    assert owner.wallet_balance_kobo == 100_000 - 15_000
    _deliver(client, third)


def test_merchant_job_cannot_be_dispatched_or_completed_until_its_fee_is_invoiced(
    client, db_session, manual_store,  # noqa: F811
):
    merchant_id, (job,) = _merchant_jobs(client, "12 Allen Avenue, Ikeja, 08031234567, 0, 2500")
    ride = _ride(client, job)
    progress = f"{INBOX}/{job}/progress"
    move = f"/ops/board/items/order/{job}/stage"
    for attempt in (
        lambda: client.post(f"{ride}/status", json={"status": "out_for_delivery"}),
        lambda: client.post(f"{ride}/status", json={"status": "completed"}),
        lambda: client.post(f"{ride}/deliver", json={"collected_amount": "0", "method": "cash"}),
        lambda: client.post(progress, json={"status": "out_for_delivery"}),
        lambda: client.post(progress, json={"status": "completed"}),
        lambda: client.post(move, json={"stage": "done"}),
    ):
        response = attempt()
        assert response.status_code == 409 and "Invoice the merchant" in response.text, response.text
    assert db_session.get(models.StorefrontRequest, job).fulfilment_status is None
    assert client.post(progress, json={"status": "preparing"}).status_code == 200  # packing is fine

    billed = client.post(f"/ops/merchants/{merchant_id}/invoice", json={}).json()
    assert client.post(progress, json={"status": "out_for_delivery"}).status_code == 200
    # A cancelled fee invoice puts the block back.
    assert client.patch(f"/invoices/{billed['invoice_id']}", json={"status": "cancelled"}).status_code == 200
    assert client.post(move, json={"stage": "done"}).status_code == 409
    client.post(f"/ops/merchants/{merchant_id}/invoice", json={})
    assert client.post(move, json={"stage": "done"}).json() == {"stage": "done"}


def test_merchant_cash_on_delivery_needs_a_sent_receiver_invoice(
    client, db_session, manual_store, monkeypatch,  # noqa: F811
):
    owner, _, _, _ = manual_store
    owner = db_session.get(models.User, owner.id)
    owner.wallet_balance_kobo = 100_000
    db_session.commit()
    merchant_id, (job,) = _merchant_jobs(client, "12 Allen Avenue, Ikeja, 08031234567, 0, 2500")
    client.post(f"/ops/merchants/{merchant_id}/invoice", json={})
    sent = AsyncMock(return_value={"email": True, "whatsapp": False})
    monkeypatch.setattr("app.services.notification_service.NotificationService.send_invoice_notification", sent)

    response = client.put(f"/ops/deliveries/{job}/cod", json={"amount": "9000"})
    assert response.status_code == 200, response.text
    body = response.json()
    receiver = db_session.query(models.Invoice).filter_by(invoice_id=body["receiver_invoice_sent"]).one()
    assert receiver.amount == Decimal("9000.00") and receiver.customer.phone.endswith("1234567")
    assert body["receiver_invoice_fee"] == f"{Decimal(_fees(db_session, owner.id)[receiver.invoice_id]) / 100:.2f}"
    assert db_session.query(WhatsAppOutbound).filter_by(invoice_id=receiver.id).count() == 1
    # Same amount reuses it; a different one, or removing COD, needs the invoice cancelled first.
    again = client.put(f"/ops/deliveries/{job}/cod", json={"amount": "9000"}).json()
    assert again["receiver_invoice_sent"] is None
    assert client.put(f"/ops/deliveries/{job}/cod", json={"amount": "7000"}).status_code == 409
    assert client.delete(f"/ops/deliveries/{job}/cod").status_code == 409

    assert client.patch(f"/invoices/{receiver.invoice_id}", json={"status": "cancelled"}).status_code == 200
    ride = _ride(client, job)
    blocked = client.post(f"{ride}/status", json={"status": "out_for_delivery"})
    assert blocked.status_code == 409 and "receiver" in blocked.text
    replaced = client.put(f"/ops/deliveries/{job}/cod", json={"amount": "7000"}).json()
    assert replaced["receiver_invoice_sent"] not in (None, receiver.invoice_id)

    _deliver(client, job, "7000")
    fresh = db_session.query(models.Invoice).filter_by(invoice_id=replaced["receiver_invoice_sent"]).one()
    db_session.refresh(fresh)
    assert fresh.status == "awaiting_confirmation"
    assert client.patch(f"/invoices/{fresh.invoice_id}", json={"status": "paid"}).status_code == 200
    db_session.refresh(fresh)
    assert fresh.status == "paid"


def test_invoice_merchant_needs_a_contact_and_bank_details(client, db_session, manual_store):  # noqa: F811
    owner, _, _, _ = manual_store
    merchant_id, (job,) = _merchant_jobs(
        client, "12 Allen Avenue, Ikeja, 08031234567, 0, 2500", name="No Contact", phone=None, email=None,
    )
    missing = client.post(f"/ops/merchants/{merchant_id}/invoice", json={})
    assert missing.status_code == 409 and "phone" in missing.text.lower()
    assert client.patch(f"/ops/merchants/{merchant_id}", json={"phone": "08031112222"}).status_code == 200
    owner = db_session.get(models.User, owner.id)
    owner.account_number = None
    db_session.commit()
    no_bank = client.post(f"/ops/merchants/{merchant_id}/invoice", json={})
    assert no_bank.status_code == 409 and "bank" in no_bank.text.lower()
    db_session.expire_all()
    assert db_session.query(DeliveryCash).filter_by(request_id=job).one().fee_invoice_key is None


def test_weekly_merchant_invoices_run_once_per_week(client, db_session, manual_store):  # noqa: F811
    _merchant_jobs(client, "12 Allen Avenue, Ikeja, 08031234567, 0, 2500", auto_invoice=True)
    _merchant_jobs(client, "3 Bode Thomas, Surulere, 08051112223, 0, 1500", name="Manual Only")
    monday = dt.datetime.combine(
        ops_board.lagos_today() + dt.timedelta(days=8), dt.time(8, 5), LAGOS,
    )
    assert cod.run_weekly_merchant_invoices(db_session, monday) == {"invoiced": 1, "nothing": 0, "failed": 0}
    assert cod.run_weekly_merchant_invoices(db_session, monday) == {"invoiced": 0, "nothing": 0, "failed": 0}
    invoices = db_session.query(models.Invoice).all()
    assert len(invoices) == 1 and invoices[0].amount == Decimal("2500.00")
    assert client.get("/ops/merchants").json()["merchants"][0]["auto_invoice"] in (True, False)


def test_board_flags_order_requests_without_an_invoice(client, db_session, manual_store, monkeypatch):  # noqa: F811
    owner, product, _, _ = manual_store
    logged = _log(client, product.id, needed_by=_lagos_noon(1))
    card = _card(client.get("/ops/board").json(), f"order:{logged['id']}")
    assert card["invoice_needed"] == "order"
    request = client.get(f"{INBOX}/{logged['id']}")
    assert request.status_code == 200 and request.json()["id"] == logged["id"]
    _invoice(client, logged)
    assert _card(client.get("/ops/board").json(), f"order:{logged['id']}")["invoice_needed"] is None
    assert client.get(f"{INBOX}/{logged['id']}").status_code == 404  # no longer waiting for an invoice

    second = _log(client, product.id)
    other = _user(db_session, "rival3@example.com", "Rival")
    db_session.commit()
    _act_as(monkeypatch, other.id)
    assert client.get(f"{INBOX}/{second['id']}").status_code == 404


def test_free_deliveries_are_still_invoiced_and_pay_the_minimum_fee(client, db_session, manual_store):  # noqa: F811
    owner, _, _, _ = manual_store
    merchant_id, (free,) = _merchant_jobs(client, "7 Free Lane, Yaba, 08061112225, 0, 0")
    totals = client.get(f"/ops/merchants/{merchant_id}/statement").json()["totals"]
    assert totals["deliveries_not_invoiced"] == 1 and totals["invoice_fee"] == "50.00"
    billed = client.post(f"/ops/merchants/{merchant_id}/invoice", json={})
    assert billed.status_code == 200, billed.text
    body = billed.json()
    assert body["amount"] == "0.00" and body["deliveries"] == 1 and body["suoops_fee"] == "50.00"
    assert _fees(db_session, owner.id) == {body["invoice_id"]: 5000}
    _deliver(client, free)

    _more_jobs(client, merchant_id, "9 Awolowo Road, Ikoyi, 08061112224, 0, 60")
    small_bill = client.post(f"/ops/merchants/{merchant_id}/invoice", json={}).json()
    assert small_bill["amount"] == "60.00" and small_bill["suoops_fee"] == "50.00"
    # The public invoice form still enforces the ₦100 minimum.
    public = client.post("/invoices/", json={"customer_name": "Kemi", "customer_phone": "08031234567", "amount": "60",
                                              "below_minimum_sale": True})
    assert public.status_code in (400, 422)
