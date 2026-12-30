import datetime as dt
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.models import models
from app.services import storefront_orders
from tests.test_storefront_checkout_safety import INBOX, REQUESTS, _track
from tests.test_storefront_checkout_safety import manual_store as manual_store

ACTIVE = f"{INBOX}/active"


@pytest.fixture(autouse=True)
def _quiet_invoice_delivery(monkeypatch):
    monkeypatch.setattr(
        "app.services.notification_service.NotificationService.send_invoice_notification",
        AsyncMock(return_value={"email": True, "whatsapp": False}),
    )


def _convert(client, row, **extra):
    response = client.post("/invoices/", json={
        "customer_name": row["customer_name"], "customer_email": row["customer_email"],
        "amount": row["amount"], "lines": row["lines"], "storefront_request_id": row["id"], **extra,
    })
    return response


def test_deposit_then_balance_invoices_track_payment_and_move_stock_once(client, db_session, request):
    owner, product, payload, _ = request.getfixturevalue("manual_store")
    url = client.post(REQUESTS, json=payload).json()["tracking_url"]
    row = client.get(INBOX).json()["items"][0]
    assert _convert(client, row, deposit_amount="18000").status_code == 400
    deposit = _convert(client, row, deposit_amount="5000").json()
    detail = client.get(f"/invoices/{deposit['invoice_id']}").json()
    assert detail["amount"] == "5000.00" and detail["lines"][0]["description"] == f"Deposit for order #{row['id']}"
    assert "balance of ₦13,000.00" in detail["notes"]
    balance_body = {"customer_name": "Buyer", "customer_email": payload["customer_email"], "amount": "1",
                    "storefront_request_id": row["id"], "request_balance": True}
    assert client.post("/invoices/", json=balance_body).status_code == 400

    tracked = _track(client, url).json()
    assert tracked["amount"] == "18000.00" and tracked["pay_url"].endswith(deposit["invoice_id"])
    labels = [step["label"] for step in tracked["steps"]]
    assert labels[1:4] == ["Deposit invoice sent", "Deposit received", "Paid in full"]
    assert client.patch(f"/invoices/{deposit['invoice_id']}", json={"status": "paid"}).status_code == 200
    order = client.get(ACTIVE).json()["items"][0]
    assert order["stage"] == "deposit_paid" and order["can_send_balance"] and order["balance_due"] == "13000.00"
    db_session.refresh(product)
    assert product.quantity_in_stock == 2

    response = client.post("/invoices/", json=balance_body)
    assert response.status_code == 200, response.text
    balance = response.json()
    detail = client.get(f"/invoices/{balance['invoice_id']}").json()
    assert detail["amount"] == "13000.00" and detail["lines"][0]["description"] == f"Balance for order #{row['id']}"
    assert client.post("/invoices/", json=balance_body).status_code == 400
    assert _track(client, url).json()["pay_url"].endswith(balance["invoice_id"])
    assert client.get(f"/public/invoices/{balance['invoice_id']}").json()["tracking_url"] == url
    assert client.patch(f"/invoices/{balance['invoice_id']}", json={"status": "paid"}).status_code == 200
    tracked = _track(client, url).json()
    assert tracked["stage"] == "paid" and tracked["pay_url"] is None
    db_session.refresh(product)
    db_session.refresh(owner)
    assert product.quantity_in_stock == 0
    assert owner.wallet_balance_kobo == 20000 - 5000 * 2


def test_service_bookings_must_fall_within_opening_hours(client, db_session, request):
    owner, product, payload, _ = request.getfixturevalue("manual_store")
    product.fulfilment_type = "service"
    owner.storefront_hours = {"0": {"open": "09:00", "close": "17:00"}}
    db_session.commit()
    lagos = storefront_orders._lagos()
    monday = dt.datetime.now(lagos).date() + dt.timedelta(days=7 - dt.datetime.now(lagos).weekday())
    at = lambda hour: dt.datetime.combine(monday, dt.time(hour), lagos).isoformat()  # noqa: E731
    closed = client.post(REQUESTS, json={**payload, "needed_by": at(18)})
    assert closed.status_code == 422 and "Mon 09:00–17:00" in closed.json()["detail"]
    assert client.post(REQUESTS, json={**payload, "needed_by": at(10)}).status_code == 201


def test_slots_come_from_hours_duration_and_capacity(db_session, request):
    from app.services import booking_slots

    owner, _, _, _ = request.getfixturevalue("manual_store")
    owner.storefront_hours = {"0": {"open": "09:00", "close": "12:00"}}
    db_session.commit()
    lagos = storefront_orders._lagos()
    sunday = dt.datetime(2026, 12, 27, 8, 0, tzinfo=lagos)
    monday = dt.date(2026, 12, 28)
    assert booking_slots.free_slots(db_session, owner, monday, 60, now=sunday) == [
        "09:00", "09:30", "10:00", "10:30", "11:00",
    ]
    assert booking_slots.free_slots(db_session, owner, monday, 120, now=sunday) == ["09:00", "09:30", "10:00"]
    # The lead time hides slots less than an hour away; closed days have none.
    soon = dt.datetime(2026, 12, 28, 9, 10, tzinfo=lagos)
    assert booking_slots.free_slots(db_session, owner, monday, 60, now=soon) == ["10:30", "11:00"]
    assert booking_slots.free_slots(db_session, owner, monday + dt.timedelta(days=1), 60, now=sunday) == []

    booked = models.StorefrontRequest(
        user_id=owner.id, customer_name="A", amount=1, lines=[], status="pending",
        needed_by=dt.datetime(2026, 12, 28, 9, 0, tzinfo=dt.UTC), duration_minutes=60,  # 10:00 in Lagos
    )
    db_session.add(booked)
    db_session.commit()
    assert booking_slots.free_slots(db_session, owner, monday, 60, now=sunday) == ["09:00", "11:00"]
    owner.booking_capacity = 2
    db_session.commit()
    assert booking_slots.free_slots(db_session, owner, monday, 60, now=sunday)[2] == "10:00"
    owner.booking_capacity = 1
    booked.status = "declined"
    db_session.commit()
    assert "10:00" in booking_slots.free_slots(db_session, owner, monday, 60, now=sunday)


def test_bookings_need_a_free_slot_and_cannot_double_book(client, db_session, request):
    owner, product, payload, _ = request.getfixturevalue("manual_store")
    product.fulfilment_type = "service"
    product.duration_minutes = 30
    owner.storefront_hours = {str(day): {"open": "09:00", "close": "17:00"} for day in range(7)}
    db_session.commit()
    lagos = storefront_orders._lagos()
    day = dt.datetime.now(lagos).date() + dt.timedelta(days=2)
    at = lambda hhmm: dt.datetime.combine(day, dt.time.fromisoformat(hhmm), lagos).isoformat()  # noqa: E731

    catalog = client.get("/public/store/teststore").json()
    assert catalog["products"][0]["duration_minutes"] == 30
    slots = client.get(f"/public/store/teststore/slots?date={day}&minutes=60").json()["slots"]
    assert slots[0] == "09:00" and slots[-1] == "16:00" and "10:00" in slots

    assert client.post(REQUESTS, json=payload).json()["detail"] == "Choose a date and time for your booking."
    assert client.post(REQUESTS, json={**payload, "needed_by": at("10:15")}).status_code == 409
    first = client.post(REQUESTS, json={**payload, "needed_by": at("10:00")})
    assert first.status_code == 201
    assert client.post(REQUESTS, json={**payload, "needed_by": at("10:00")}).json() == first.json()
    taken = client.post(REQUESTS, json={**payload, "customer_email": "other@example.com", "needed_by": at("10:30")})
    assert taken.status_code == 409 and "no longer available" in taken.json()["detail"]
    slots = client.get(f"/public/store/teststore/slots?date={day}&minutes=60").json()["slots"]
    assert {"09:30", "10:00", "10:30"}.isdisjoint(slots) and {"09:00", "11:00"} <= set(slots)
    row = db_session.query(models.StorefrontRequest).one()
    assert row.duration_minutes == 60

    client.delete(f"{INBOX}/{row.id}")
    retry = {**payload, "customer_email": "other@example.com", "needed_by": at("10:30")}
    assert client.post(REQUESTS, json=retry).status_code == 201


def test_measurements_are_private_to_each_business(client, db_session, request, monkeypatch):
    owner, _, payload, _ = request.getfixturevalue("manual_store")
    client.post(REQUESTS, json=payload)
    request_id = client.get(INBOX).json()["items"][0]["id"]
    path = f"{INBOX}/{request_id}/measurements"
    assert client.get(path).json()["entries"] == []
    entries = [{"name": "Chest", "value": "40 in"}, {"name": "Sleeve", "value": "25 in"}]
    assert client.put(path, json={"entries": entries}).json()["entries"] == entries
    client.post(REQUESTS, json={**payload, "items": [{**payload["items"][0], "quantity": 1}],
                                "expected_total_kobo": 900000})
    repeat = client.get(INBOX).json()["items"][0]["id"]
    assert client.get(f"{INBOX}/{repeat}/measurements").json()["entries"] == entries
    assert client.put(path, json={"entries": [{"name": "x" * 41, "value": "1"}]}).status_code == 422
    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
        assert client.get(path).status_code == 404
    assert client.delete(f"{INBOX}/{request_id}").status_code == 204
    assert client.get(path).status_code == 404


def test_top_customers_rank_paid_sales(client, request):
    _, _, payload, _ = request.getfixturevalue("manual_store")
    for email in ("small@example.com", "big@example.com"):
        client.post(REQUESTS, json={**payload, "customer_email": email})
    big, small = client.get(INBOX).json()["items"]
    _convert(client, small)
    invoice = _convert(client, big).json()
    client.patch(f"/invoices/{invoice['invoice_id']}", json={"status": "paid"})
    top = client.get("/inventory/storefront/top-customers").json()
    assert [c["email"] for c in top["customers"]] == ["big@example.com"]
    assert top["customers"][0]["orders"] == 1 and top["store_link"].endswith("/store/teststore")


def test_share_cards_render_for_live_priced_products(client, db_session, request, monkeypatch):
    import io

    owner, product, _, _ = request.getfixturevalue("manual_store")
    for layout, size in (("story", (1080, 1920)), ("square", (1080, 1080))):
        response = client.get(f"/inventory/products/{product.id}/share-card?layout={layout}")
        assert response.status_code == 200 and response.headers["content-type"] == "image/png"
        assert Image.open(io.BytesIO(response.content)).size == size
    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
        assert client.get(f"/inventory/products/{product.id}/share-card").status_code == 404
    owner.storefront_enabled = False
    db_session.commit()
    assert client.get(f"/inventory/products/{product.id}/share-card").status_code == 400


def test_store_business_card_renders_the_whole_store(client, db_session, request):
    import io

    from PIL import Image

    from app.services.share_cards import hours_summary

    assert hours_summary({
        "0": {"open": "09:00", "close": "17:00"}, "1": {"open": "09:00", "close": "17:00"},
        "2": {"open": "09:00", "close": "17:00"}, "5": {"open": "10:00", "close": "16:00"},
    }) == "Mon-Wed 09:00-17:00, Sat 10:00-16:00"
    assert hours_summary(None) is None

    owner, _, _, _ = request.getfixturevalue("manual_store")
    owner.storefront_description = "Custom celebration cakes and small chops for every occasion"
    db_session.commit()
    for layout, size in (("story", (1080, 1920)), ("square", (1080, 1080))):
        response = client.get(f"/inventory/storefront/share-card?layout={layout}")
        assert response.status_code == 200 and response.headers["content-type"] == "image/png"
        assert Image.open(io.BytesIO(response.content)).size == size
    owner.storefront_enabled = False
    db_session.commit()
    assert client.get("/inventory/storefront/share-card").status_code == 400


def test_reminders_nudge_buyers_and_sellers_once(client, db_session, request):
    owner, _, payload, notify = request.getfixturevalue("manual_store")
    now = models.utcnow()
    soon = (now + dt.timedelta(hours=6)).isoformat()
    for email in ("due@example.com", "unpaid@example.com", "waiting@example.com"):
        body = {**payload, "customer_email": email, **({"needed_by": soon} if email == "due@example.com" else {})}
        client.post(REQUESTS, json=body)
    _waiting, unpaid, due = client.get(INBOX).json()["items"]
    _convert(client, due)
    _convert(client, unpaid)
    stale = now - dt.timedelta(hours=72)
    for request in db_session.query(models.StorefrontRequest):
        if request.customer_email == "unpaid@example.com":
            request.invoice.created_at = stale
        # The unanswered request is inside its 72-hour window; the invoiced ones are older.
        request.created_at = now - dt.timedelta(hours=24) if request.status == "pending" else stale
    db_session.commit()
    notify.reset_mock()
    stats = storefront_orders.send_reminders(db_session, now)
    assert stats == {"due_soon": 1, "unpaid": 1, "seller_digests": 1, "expired": 0}
    sent = {call.args[0]: call.args[-1] for call in notify.call_args_list}
    assert "is due" in sent["due@example.com"] and "still unpaid" in sent["unpaid@example.com"]
    assert "1 storefront order request is waiting with a draft invoice ready" in sent[owner.email]
    notify.reset_mock()
    assert storefront_orders.send_reminders(db_session, now) == {
        "due_soon": 0, "unpaid": 0, "seller_digests": 0, "expired": 0,
    }
    notify.assert_not_called()
