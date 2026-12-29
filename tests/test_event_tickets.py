import datetime as dt
from unittest.mock import AsyncMock

import pytest

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.db.session import SessionLocal
from app.models import models
from app.models.inventory_models import Product
from app.models.ticket_models import EventTicket, TicketEvent
from app.services import tickets
from tests.test_storefront_checkout_safety import INBOX, REQUESTS
from tests.test_storefront_checkout_safety import manual_store as manual_store  # noqa: F401


@pytest.fixture(autouse=True)
def _quiet_invoice_delivery(monkeypatch):
    monkeypatch.setattr(
        "app.services.notification_service.NotificationService.send_invoice_notification",
        AsyncMock(return_value={"email": True, "whatsapp": False}),
    )


def _future(days=7):
    return (dt.datetime.now(dt.UTC) + dt.timedelta(days=days)).isoformat()


def _make_event(client, product_id, **extra):
    body = {"starts_at": _future(), "venue": "Eko Hotel, Lagos", "capacity": 5, **extra}
    response = client.put(f"/tickets/events/{product_id}", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _paid_order(client, payload):
    assert client.post(REQUESTS, json=payload).status_code == 201
    row = client.get(INBOX).json()["items"][0]
    invoice = client.post("/invoices/", json={
        "customer_name": "Ada Obi", "customer_email": row["customer_email"],
        "amount": row["amount"], "lines": row["lines"], "storefront_request_id": row["id"],
    })
    assert invoice.status_code == 200, invoice.text
    invoice_id = invoice.json()["invoice_id"]
    assert client.patch(f"/invoices/{invoice_id}", json={"status": "paid"}).status_code == 200
    return invoice_id


def _as(owner_id, monkeypatch):
    for dep in (get_current_user_id, get_data_owner_id):
        monkeypatch.setitem(app.dependency_overrides, dep, lambda: owner_id)


def test_paid_invoice_issues_one_ticket_per_unit_exactly_once(client, db_session, manual_store):  # noqa: F811
    owner, product, payload, notify = manual_store
    event = _make_event(client, product.id)
    assert event["remaining"] == 5 and event["sale_state"] == "on_sale"
    listed = client.get("/public/store/teststore").json()["products"][0]
    assert listed["in_stock"] and listed["event"]["venue"] == "Eko Hotel, Lagos"

    invoice_id = _paid_order(client, payload)
    issued = db_session.query(EventTicket).all()
    assert sorted(t.seq for t in issued) == [1, 2]
    assert len({t.code for t in issued}) == 2 and all(len(t.code) == 20 for t in issued)
    assert any("/ticket/" in str(call) for call in notify.call_args_list)

    invoice = db_session.query(models.Invoice).filter_by(invoice_id=invoice_id).one()
    assert tickets.issue_for_invoice(db_session, invoice) == []
    assert tickets.sync_event(db_session, db_session.query(TicketEvent).one()) == 0
    assert db_session.query(EventTicket).count() == 2

    assert client.get(f"/public/invoices/{invoice_id}").json()["has_tickets"] is True
    links = client.get(f"/public/tickets/invoice/{invoice_id}").json()["items"]
    assert len(links) == 2 and links[0]["event_name"] == product.name
    page = client.get(f"/public/tickets/{links[0]['display_code']}")
    body = page.json()
    assert page.status_code == 200 and page.headers["X-Robots-Tag"].startswith("noindex")
    assert body["status"] == "valid" and body["holder_first_name"] == "Ada" and body["qr_png"]
    assert "Obi" not in page.text and "buyer@example.com" not in page.text

    attendees = client.get(f"/tickets/events/{product.id}/attendees").json()
    assert attendees["event"]["sold"] == 2 and attendees["event"]["remaining"] == 3
    assert client.get(f"/tickets/events/{product.id}/attendees.csv").text.count("\n") == 3


def test_missing_tickets_are_healed_without_duplicates(client, db_session, manual_store, monkeypatch):  # noqa: F811
    _, product, payload, _ = manual_store
    _make_event(client, product.id)
    monkeypatch.setattr(tickets, "issue_for_invoice", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    invoice_id = _paid_order(client, payload)
    assert db_session.query(EventTicket).count() == 0
    monkeypatch.undo()
    _as(product.user_id, monkeypatch)
    assert len(client.get(f"/tickets/events/{product.id}/attendees").json()["items"]) == 2
    assert len(client.get(f"/public/tickets/invoice/{invoice_id}").json()["items"]) == 2
    assert db_session.query(EventTicket).count() == 2


def test_check_in_is_single_use_even_when_racing(client, db_session, manual_store):  # noqa: F811
    _, product, payload, _ = manual_store
    _make_event(client, product.id)
    _paid_order(client, payload)
    first, second = db_session.query(EventTicket).order_by(EventTicket.seq).all()
    url = f"/tickets/events/{product.id}/check-in"

    scanned = f"https://suoops.com/ticket/{first.code}"
    ok = client.post(url, json={"code": scanned}).json()
    assert ok["result"] == "valid" and ok["holder_name"] == "Ada Obi" and ok["checked_in_at"]
    again = client.post(url, json={"code": tickets.display_code(first.code).lower()}).json()
    assert again["result"] == "already_used" and again["checked_in_at"] == ok["checked_in_at"]
    assert client.post(url, json={"code": "NOPE"}).json() == {"result": "not_found"}

    # A second door scanner loaded the ticket before the first one checked it in.
    stale = SessionLocal()
    try:
        event = stale.get(TicketEvent, second.event_id)
        stale.query(EventTicket).filter_by(id=second.id).one()
        assert client.post(url, json={"code": second.code}).json()["result"] == "valid"
        assert tickets.check_in(stale, product.user_id, product.user_id, event, second.code)["result"] == "already_used"
    finally:
        stale.close()
    assert client.get(f"/tickets/events/{product.id}/attendees").json()["event"]["checked_in"] == 2


def test_tickets_are_scoped_to_their_owner_and_event(client, db_session, manual_store, monkeypatch):  # noqa: F811
    owner, product, payload, _ = manual_store
    _make_event(client, product.id)
    other_event = Product(user_id=owner.id, sku="GALA-2", name="Gala night", selling_price=5000, is_active=True)
    db_session.add(other_event)
    db_session.commit()
    _make_event(client, other_event.id)
    _paid_order(client, payload)
    code = db_session.query(EventTicket).first().code
    wrong = client.post(f"/tickets/events/{other_event.id}/check-in", json={"code": code}).json()
    assert wrong["result"] == "wrong_event" and wrong["event_name"] == product.name

    rival = models.User(phone="+2348160000099", name="Rival", business_name="Rival Events")
    db_session.add(rival)
    db_session.commit()
    rival_product = Product(user_id=rival.id, sku="R-1", name="Rival show", selling_price=5000, is_active=True)
    db_session.add(rival_product)
    db_session.commit()
    _as(rival.id, monkeypatch)
    assert client.get(f"/tickets/events/{product.id}/attendees").status_code == 404
    assert client.post(f"/tickets/events/{product.id}/check-in", json={"code": code}).status_code == 404
    assert client.put(f"/tickets/events/{product.id}", json={"starts_at": _future(), "venue": "X"}).status_code == 404
    _make_event(client, rival_product.id)
    assert client.post(f"/tickets/events/{rival_product.id}/check-in", json={"code": code}).json() == {
        "result": "not_found"
    }
    assert client.get("/tickets/events").json()["items"][0]["product_id"] == rival_product.id
    assert db_session.query(EventTicket).filter(EventTicket.checked_in_at.isnot(None)).count() == 0


def test_sales_close_once_the_event_starts(client, db_session, manual_store):  # noqa: F811
    _, product, payload, _ = manual_store
    _make_event(client, product.id)
    event = db_session.query(TicketEvent).one()
    event.starts_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
    db_session.commit()
    listed = client.get("/public/store/teststore").json()["products"][0]
    assert not listed["in_stock"] and listed["event"]["sale_state"] == "started"
    closed = client.post(REQUESTS, json=payload)
    assert closed.status_code == 409 and "sales have closed" in closed.json()["detail"]
    event.starts_at = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
    db_session.commit()
    assert client.get("/public/store/teststore").json()["products"] == []


def test_refunded_or_cancelled_tickets_are_void(client, db_session, manual_store):  # noqa: F811
    _, product, payload, _ = manual_store
    _make_event(client, product.id)
    invoice_id = _paid_order(client, payload)
    ticket = db_session.query(EventTicket).first()
    db_session.add(models.StorefrontOrderEscrow(
        invoice_id=ticket.invoice_id, seller_id=product.user_id, gross_kobo=1, status="refunded",
    ))
    db_session.commit()
    assert client.post(f"/tickets/events/{product.id}/check-in", json={"code": ticket.code}).json()["result"] == "void"
    page = client.get(f"/public/tickets/{ticket.code}").json()
    assert page["status"] == "void" and page["qr_png"] is None
    db_session.query(models.StorefrontOrderEscrow).delete()
    db_session.query(models.Invoice).filter_by(invoice_id=invoice_id).update({"status": "cancelled"})
    db_session.commit()
    assert client.get(f"/public/tickets/{ticket.code}").json()["status"] == "void"


def test_unpaid_checkouts_hold_seats_so_the_last_seat_is_not_sold_twice(client, db_session, manual_store):  # noqa: F811
    _, product, payload, _ = manual_store
    _make_event(client, product.id)  # capacity 5
    held = client.post("/invoices/", json={
        "customer_name": "Ada Obi", "customer_email": "ada@example.com", "amount": 40000,
        "lines": [{"description": product.name, "quantity": 4, "unit_price": 10000, "product_id": product.id}],
    })
    assert held.status_code == 200, held.text
    blocked = client.post(REQUESTS, json=payload)
    assert blocked.status_code == 409 and "only 1 ticket(s) left" in blocked.json()["detail"]

    invoice = db_session.query(models.Invoice).filter_by(invoice_id=held.json()["invoice_id"]).one()
    invoice.created_at = dt.datetime.now(dt.UTC) - tickets.SEAT_HOLD - dt.timedelta(minutes=1)
    db_session.commit()
    assert client.post(REQUESTS, json=payload).status_code == 201

    invoice.status = "awaiting_confirmation"  # the buyer says they paid: their seats stay held
    db_session.commit()
    assert client.post(REQUESTS, json=payload).status_code == 409


def test_a_mistaken_check_in_can_be_undone(client, db_session, manual_store):  # noqa: F811
    _, product, payload, _ = manual_store
    _make_event(client, product.id)
    _paid_order(client, payload)
    ticket = db_session.query(EventTicket).order_by(EventTicket.seq).first()
    url = f"/tickets/events/{product.id}/check-in"
    assert client.post(f"{url}/undo", json={"code": ticket.code}).json()["result"] == "not_checked_in"
    assert client.post(url, json={"code": ticket.code}).json()["result"] == "valid"
    assert client.post(f"{url}/undo", json={"code": ticket.code}).json()["result"] == "undone"
    assert client.post(url, json={"code": ticket.code}).json()["result"] == "valid"
    assert client.post(f"{url}/undo", json={"code": "NOPE"}).json() == {"result": "not_found"}


def test_paying_after_the_event_sells_out_issues_only_the_seats_left(client, db_session, manual_store, monkeypatch):  # noqa: F811
    _, product, payload, _ = manual_store
    _make_event(client, product.id, capacity=5)
    alerts = []
    monkeypatch.setattr(
        "app.services.storefront_orders.notify_seller", lambda *args: alerts.append(args) or True,
    )
    assert client.post(REQUESTS, json=payload).status_code == 201
    row = client.get(INBOX).json()["items"][0]
    invoice = client.post("/invoices/", json={
        "customer_name": "Ada Obi", "customer_email": row["customer_email"],
        "amount": row["amount"], "lines": row["lines"], "storefront_request_id": row["id"],
    })
    invoice_id = invoice.json()["invoice_id"]
    db_session.refresh(product)
    product.quantity_in_stock = 1  # other buyers paid first; one seat left for this order of two
    db_session.commit()

    assert client.patch(f"/invoices/{invoice_id}", json={"status": "paid"}).status_code == 200
    assert [t.seq for t in db_session.query(EventTicket).all()] == [1]
    db_session.refresh(product)
    assert product.quantity_in_stock == 0
    sold_out = [a for a in alerts if "sold out" in a[2]]
    assert len(sold_out) == 1 and invoice_id in sold_out[0][-1] and "refund" in sold_out[0][-1]

    paid = db_session.query(models.Invoice).filter_by(invoice_id=invoice_id).one()
    assert tickets.issue_for_invoice(db_session, paid) == []
    assert db_session.query(EventTicket).count() == 1


def _ticket_invoice(client, product, quantity):
    response = client.post("/invoices/", json={
        "customer_name": "Ada Obi", "customer_email": "ada@example.com", "amount": 10000 * quantity,
        "lines": [{"description": product.name, "quantity": quantity, "unit_price": 10000, "product_id": product.id}],
    })
    assert response.status_code == 200, response.text
    return response.json()["invoice_id"]


def test_stale_order_cannot_start_paying_once_its_seats_were_resold(client, db_session, manual_store):  # noqa: F811
    _, product, _, _ = manual_store
    _make_event(client, product.id)  # capacity 5
    stale_id = _ticket_invoice(client, product, 4)
    stale = db_session.query(models.Invoice).filter_by(invoice_id=stale_id).one()
    stale.created_at = dt.datetime.now(dt.UTC) - tickets.SEAT_HOLD - dt.timedelta(minutes=1)
    db_session.commit()
    _ticket_invoice(client, product, 2)  # the lapsed hold let someone else take seats

    response = client.post(f"/public/invoices/{stale_id}/confirm-transfer")
    assert response.status_code == 409 and "sold out while your order was waiting" in response.json()["detail"]
    db_session.expire_all()
    stale = db_session.query(models.Invoice).filter_by(invoice_id=stale_id).one()
    assert stale.status == "pending" and stale.seats_held_at is None
    with pytest.raises(tickets.HTTPException) as exc:
        tickets.hold_for_payment(db_session, stale)
    assert exc.value.status_code == 409 and "You have not been charged" in exc.value.detail


def test_stale_order_with_seats_left_is_re_held_when_paying_starts(client, db_session, manual_store):  # noqa: F811
    _, product, payload, _ = manual_store
    _make_event(client, product.id)  # capacity 5
    stale_id = _ticket_invoice(client, product, 4)
    stale = db_session.query(models.Invoice).filter_by(invoice_id=stale_id).one()
    stale.created_at = dt.datetime.now(dt.UTC) - tickets.SEAT_HOLD - dt.timedelta(minutes=1)
    db_session.commit()
    assert tickets.held_seats(db_session, product.id) == 0

    tickets.hold_for_payment(db_session, stale)
    assert stale.seats_held_at is not None
    assert tickets.held_seats(db_session, product.id) == 4
    assert tickets.held_seats(db_session, product.id, exclude_invoice_id=stale.id) == 0
    blocked = client.post(REQUESTS, json=payload)  # 2 wanted, only 1 left now the order is held again
    assert blocked.status_code == 409 and "only 1 ticket(s) left" in blocked.json()["detail"]
    assert client.post(f"/public/invoices/{stale_id}/confirm-transfer").status_code == 200


def test_free_registration_is_a_zero_invoice_paid_by_the_organisers_fee(client, db_session, manual_store):  # noqa: F811
    owner, product, payload, notify = manual_store
    product.selling_price = 0
    db_session.commit()
    _make_event(client, product.id)
    free = {**payload, "expected_total_kobo": 0}
    owner.wallet_balance_kobo = 0
    db_session.commit()
    notify.reset_mock()
    paused = client.post(REQUESTS, json=free)
    assert paused.status_code == 409 and "Registration is paused" in paused.json()["detail"]
    assert db_session.query(models.Invoice).count() == 0 and db_session.query(EventTicket).count() == 0
    assert any("Top up" in str(call) for call in notify.call_args_list)

    owner.wallet_balance_kobo = 20_000
    db_session.commit()
    registered = client.post(REQUESTS, json=free)
    assert registered.status_code == 201, registered.text
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=registered.json()["invoice_id"]).one()
    assert invoice.amount == 0 and invoice.status == "paid" and invoice.platform_fee_kobo == 5_000
    db_session.refresh(owner)
    assert owner.wallet_balance_kobo == 15_000
    assert db_session.query(EventTicket).filter_by(invoice_id=invoice.id).count() == 2
    assert any("/ticket/" in str(call) for call in notify.call_args_list)
    assert db_session.query(models.StorefrontRequest).count() == 0

    again = client.post(REQUESTS, json=free)
    assert again.status_code == 409 and "already registered" in again.json()["detail"]
    db_session.refresh(owner)
    assert owner.wallet_balance_kobo == 15_000


def test_free_items_that_are_not_tickets_keep_the_minimum_sale(client, db_session, manual_store):  # noqa: F811
    _, product, payload, _ = manual_store
    product.selling_price = 0
    db_session.commit()
    response = client.post(REQUESTS, json={**payload, "expected_total_kobo": 0})
    assert response.status_code == 400 and "greater than zero" in response.json()["detail"]


def test_online_store_free_registration_pays_the_wallet_fee_not_checkout(client, db_session, manual_store):  # noqa: F811
    owner, product, payload, _ = manual_store
    product.selling_price = 0
    owner.online_terms_v1_at = models.utcnow()
    owner.paystack_subaccount_active, owner.paystack_subaccount_code = True, "ACCT_test"
    db_session.commit()
    _make_event(client, product.id)
    assert owner.online_payments_active
    registered = client.post(REQUESTS, json={**payload, "expected_total_kobo": 0})
    assert registered.status_code == 201, registered.text
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=registered.json()["invoice_id"]).one()
    assert invoice.status == "paid" and invoice.platform_fee_kobo == 5_000 and invoice.online_fee_kobo is None
    db_session.refresh(owner)
    assert owner.wallet_balance_kobo == 15_000
