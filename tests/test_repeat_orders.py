import datetime as dt
from decimal import Decimal

import pytest

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.models import models
from app.models.repeat_models import RepeatOrder
from app.services import repeat_orders
from tests.test_storefront_checkout_safety import (
    INBOX,
    REQUESTS,
    _track,
    manual_store,  # noqa: F401 - shared fixture
)

REPEATS = "/inventory/storefront/repeats"


@pytest.fixture
def sent_invoices(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(repeat_orders, "send_invoice", lambda _db, invoice, *_a: sent.append(invoice.invoice_id))
    return sent


@pytest.fixture
def weekly(client, db_session, manual_store):  # noqa: F811
    owner, product, payload, notify = manual_store
    product.track_stock = False
    db_session.commit()
    body = {**payload, "repeat_interval": "weekly"}
    assert client.post(REQUESTS, json=body).status_code == 422  # item doesn't allow repeats yet
    product.allow_repeat = True
    db_session.commit()
    response = client.post(REQUESTS, json=body)
    assert response.status_code == 201, response.text
    repeat = db_session.query(RepeatOrder).one()
    return owner, product, payload, notify, repeat, response.json()


def _lagos(day: dt.date, hour: int) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour), repeat_orders.orders._lagos())


def _token(url: str) -> str:
    return url.rsplit("/", 1)[1]


def _cycle_rows(db_session, repeat):
    return db_session.query(models.StorefrontRequest).filter_by(repeat_order_id=repeat.id).order_by(
        models.StorefrontRequest.id).all()


def test_checkout_starts_a_repeat_and_each_cycle_gets_one_order_and_one_charged_invoice(
    client, db_session, weekly, sent_invoices,
):
    owner, product, _, notify, repeat, created = weekly
    today = repeat_orders.lagos_now().date()
    assert repeat.next_run_on == today + dt.timedelta(days=7) and repeat.status == "active"
    assert created["repeat_url"].endswith(repeat.token) and len(repeat.token) >= 32
    first = db_session.query(models.StorefrontRequest).one()
    assert first.repeat_order_id == repeat.id
    assert _track(client, created["tracking_url"]).json()["repeat"]["url"] == created["repeat_url"]

    due = repeat.next_run_on
    wallet = owner.wallet_balance_kobo
    assert repeat_orders.run_due(db_session, _lagos(due, 6)) == {"created": 0, "paused": 0, "skipped": 0}
    notify.reset_mock()
    assert repeat_orders.run_due(db_session, _lagos(due, 7))["created"] == 1
    assert repeat_orders.run_due(db_session, _lagos(due, 8))["created"] == 0
    db_session.refresh(repeat)
    assert repeat.next_run_on == due + dt.timedelta(days=7)
    # Even if the schedule were rolled back (e.g. a retried task), a run date never gets a second order.
    repeat.next_run_on = due
    db_session.commit()
    assert repeat_orders.run_due(db_session, _lagos(due, 9)) == {"created": 0, "paused": 0, "skipped": 1}
    rows = _cycle_rows(db_session, repeat)
    assert len(rows) == 2 and rows[1].repeat_run_on == due and rows[1].status == "invoiced"
    assert rows[1].tracking_token != rows[0].tracking_token

    invoice = db_session.get(models.Invoice, rows[1].invoice_id)
    assert invoice.amount == Decimal("18000.00") and invoice.status == "pending"
    assert [(line.description, line.quantity) for line in invoice.lines] == [("Cake", 2)]
    assert invoice.source_message_key == f"repeat:{repeat.id}:{due.isoformat()}"
    assert db_session.query(models.Invoice).filter_by(issuer_id=owner.id).count() == 1
    db_session.refresh(owner)
    assert invoice.platform_fee_kobo == 5000 and owner.wallet_balance_kobo == wallet - 5000
    assert sent_invoices == [invoice.invoice_id]
    sent = [call.args for call in notify.call_args_list]
    buyer = [args[-1] for args in sent if args[0] == "buyer@example.com"]
    assert any(repeat.token in body and f"/pay/{invoice.invoice_id}" in body for body in buyer)
    assert any("doesn't refund" in args[-1] for args in sent if args[0] == owner.email)

    inbox = client.get(INBOX).json()["items"]
    assert all(item["id"] != rows[1].id for item in inbox)  # already invoiced: nothing left to send


def test_low_wallet_pauses_the_repeat_and_creates_nothing(db_session, weekly, sent_invoices):
    owner, _, _, notify, repeat, _ = weekly
    owner.wallet_balance_kobo = 4000
    db_session.commit()
    notify.reset_mock()
    assert repeat_orders.run_due(db_session, _lagos(repeat.next_run_on, 9))["paused"] == 1
    db_session.refresh(repeat)
    assert repeat.status == "paused" and len(_cycle_rows(db_session, repeat)) == 1
    assert db_session.query(models.Invoice).count() == 0 and sent_invoices == []
    assert any("wallet" in call.args[-1] for call in notify.call_args_list if call.args[0] == owner.email)


def test_small_repeats_still_pay_the_minimum_fee(db_session, weekly, sent_invoices):
    owner, product, _, _, repeat, _ = weekly
    product.selling_price = Decimal("40")
    product.storefront_discount_percent = 0
    db_session.commit()
    wallet = owner.wallet_balance_kobo
    assert repeat_orders.run_due(db_session, _lagos(repeat.next_run_on, 9))["created"] == 1
    invoice = db_session.get(models.Invoice, _cycle_rows(db_session, repeat)[-1].invoice_id)
    db_session.refresh(owner)
    assert invoice.amount == Decimal("80.00") and invoice.platform_fee_kobo == 5000
    assert owner.wallet_balance_kobo == wallet - 5000
    # Without the internal flag the ₦100 minimum sale still applies.
    from app.services.invoice_service import build_invoice_service

    with pytest.raises(ValueError, match="Minimum sale"):
        build_invoice_service(db_session, user_id=owner.id).create_invoice(owner.id, {
            "customer_name": "X", "customer_email": "x@example.com", "amount": Decimal("80"),
            "lines": [{"description": "Cake", "quantity": 1, "unit_price": Decimal("80")}],
        })


def test_run_skips_unavailable_items_and_pauses_when_nothing_is_left(db_session, weekly):
    _, product, _, _, repeat, _ = weekly
    product.allow_repeat = False
    db_session.commit()
    assert repeat_orders.run_due(db_session, _lagos(repeat.next_run_on, 9))["paused"] == 1
    db_session.refresh(repeat)
    assert repeat.status == "paused"


def test_buyer_link_is_scoped_to_one_repeat(client, db_session, weekly, sent_invoices):
    _, _, payload, _, repeat, created = weekly
    other = client.post(REQUESTS, json={**payload, "customer_email": "other@example.com", "repeat_interval": "monthly"})
    other_repeat = db_session.query(RepeatOrder).filter(RepeatOrder.id != repeat.id).one()
    token = _token(created["repeat_url"])
    assert other.status_code == 201

    view = client.get(f"/public/repeats/{token}").json()
    assert view["interval"] == "weekly" and "buyer@example.com" not in str(view) and view["pay_url"] is None
    assert client.get("/public/repeats/" + "x" * 32).status_code == 404
    assert client.post(f"/public/repeats/{token}/confirm").status_code == 422

    repeat_orders.run_due(db_session, _lagos(repeat.next_run_on, 9))
    view = client.get(f"/public/repeats/{token}").json()
    assert view["pay_url"].endswith(view["latest_request"]["invoice_id"])
    assert client.post(f"/public/repeats/{token}/stop").json()["status"] == "stopped"
    db_session.refresh(other_repeat)
    assert other_repeat.status == "active"


def test_skip_moves_the_next_order_on_by_one_cycle(client, db_session, weekly):
    _, _, _, _, repeat, created = weekly
    token = _token(created["repeat_url"])
    before = repeat.next_run_on
    skipped = client.post(f"/public/repeats/{token}/skip").json()
    assert skipped["next_run_on"] == (before + dt.timedelta(days=7)).isoformat()
    assert repeat_orders.run_due(db_session, _lagos(before, 9))["created"] == 0


def test_seller_lists_sets_up_and_controls_repeats_for_their_own_store_only(
    client, db_session, weekly, monkeypatch, sent_invoices,
):
    owner, product, _, _, repeat, _ = weekly
    listed = client.get(REPEATS).json()
    assert listed["total"] == 1 and listed["items"][0]["items"] == ["2 × Cake"]
    start = repeat_orders.lagos_now().date() + dt.timedelta(days=3)
    product.allow_repeat = False  # sellers can set up repeats for any item
    db_session.commit()
    made = client.post(REPEATS, json={
        "customer_name": "Mama Ada", "customer_phone": "0803 000 0000", "interval": "monthly",
        "first_run_on": start.isoformat(), "items": [{"product_id": product.id, "quantity": 1}],
    })
    assert made.status_code == 201, made.text
    assert made.json()["source"] == "seller" and made.json()["customer_phone"] == "+2348030000000"
    assert made.json()["estimate"]["fee"]["naira"] == "50" and "refund" in made.json()["fee_note"]
    preview = client.post(f"{REPEATS}/preview", json={"items": [{"product_id": product.id, "quantity": 3}]}).json()
    assert preview["amount"] == "27000.00" and preview["fee"]["paid_from"] == "wallet"
    assert client.post(REPEATS, json={
        "customer_name": "X", "customer_email": "x@example.com", "interval": "weekly",
        "first_run_on": start.isoformat(), "items": [{"product_id": 999999, "quantity": 1}],
    }).status_code == 422

    path = f"{REPEATS}/{repeat.id}"
    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
        assert client.patch(path, json={"action": "pause"}).status_code == 404
        assert client.get(REPEATS).json()["total"] == 0
    assert client.patch(path, json={"action": "pause"}).json()["status"] == "paused"
    repeat_orders.run_due(db_session, _lagos(repeat.next_run_on, 9))  # runs the seller's repeat only
    assert db_session.query(models.StorefrontRequest).filter_by(repeat_order_id=repeat.id).count() == 1
    assert client.patch(path, json={"action": "resume"}).json()["status"] == "active"
    assert client.patch(path, json={"action": "stop"}).json()["status"] == "stopped"
    assert client.patch(path, json={"action": "resume"}).status_code == 409


def test_monthly_repeats_keep_their_day_of_month():
    first = dt.date(2026, 1, 31)
    feb = repeat_orders.next_date("monthly", first, 31)
    assert feb == dt.date(2026, 2, 28) and repeat_orders.next_date("monthly", feb, 31) == dt.date(2026, 3, 31)
    assert repeat_orders.next_date("biweekly", first, 31) == dt.date(2026, 2, 14)
    assert repeat_orders.next_date("daily", first, 31) == dt.date(2026, 2, 1)


def test_refill_items_get_running_low_copy(db_session, weekly):
    _, _, _, _, repeat, _ = weekly
    lines = [{"description": "12.5kg gas refill", "quantity": 1, "product_id": 1}]
    assert repeat_orders.buyer_message(repeat, "GasCo", lines, 15000, "INV-1").startswith("Running low?")
    cake = [{"description": "Cake", "quantity": 1, "product_id": 1}]
    assert repeat_orders.buyer_message(repeat, "Bakes", cake, 15000, "INV-1").startswith("Your repeat order from Bakes")
