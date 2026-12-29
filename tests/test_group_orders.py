import datetime as dt
from unittest.mock import AsyncMock

import pytest

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models import models
from app.models.group_order_models import GroupOrder
from app.models.ticket_models import TicketEvent
from tests.test_storefront_checkout_safety import manual_store as manual_store  # noqa: F401

GROUPS = "/group-orders"


@pytest.fixture(autouse=True)
def _quiet_invoice_delivery(monkeypatch):
    monkeypatch.setattr(
        "app.services.notification_service.NotificationService.send_invoice_notification",
        AsyncMock(return_value={"email": True, "whatsapp": False}),
    )


@pytest.fixture
def store(db_session, manual_store):  # noqa: F811
    owner, product, _, _ = manual_store
    owner.wallet_balance_kobo = 10_000_000
    db_session.commit()
    return owner, product


def _future(days=7):
    return (dt.datetime.now(dt.UTC) + dt.timedelta(days=days)).isoformat()


def _create(client, **extra):
    body = {
        "title": "Tolu & Femi wedding asoebi", "unit_price": "15000", "options": ["Gold", "Wine", "gold "],
        "deadline": _future(), "organiser_name": "Aunty Bisi", "organiser_phone": "0803 000 1111", **extra,
    }
    response = client.post(GROUPS, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _public(group):
    return "/public/group/" + group["join_url"].rsplit("/", 1)[1]


def _join(client, group, **extra):
    body = {"name": "Ada Obi", "phone": "0803 123 4567", "option": "gold", "quantity": 2, **extra}
    return client.post(_public(group) + "/join", json=body)


def _as(owner_id, monkeypatch):
    for dep in (get_current_user_id, get_data_owner_id):
        monkeypatch.setitem(app.dependency_overrides, dep, lambda: owner_id)


def test_members_join_get_their_own_invoice_and_paid_status_comes_from_it(client, db_session, store):
    owner, _ = store
    group = _create(client)
    assert group["options"] == ["Gold", "Wine"] and group["state"] == "open"
    assert group["organiser_phone"] == "+2348030001111" and group["share_url"].startswith("https://wa.me/?text=")

    joined = _join(client, group)
    assert joined.status_code == 201, joined.text
    first = joined.json()
    assert first["option"] == "Gold" and first["amount"] == "30000.00" and first["status"] == "unpaid"
    assert first["pay_url"].endswith(f"/pay/{first['invoice_id']}")
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=first["invoice_id"]).one()
    assert invoice.issuer_id == owner.id and invoice.invoice_type == "revenue" and invoice.status == "pending"
    assert invoice.customer.phone == "+2348031234567" and invoice.lines[0].description.endswith("(Gold)")

    again = _join(client, group)  # double tap returns the same invoice
    assert again.status_code == 200 and again.json()["invoice_id"] == first["invoice_id"]
    assert _join(client, group, name="Someone Else").status_code == 409
    assert _join(client, group, option="Blue").status_code == 422
    second = _join(client, group, name="Chidi Eze", phone="08051112222", option="Wine", quantity=1).json()

    public = client.get(_public(group))
    assert public.status_code == 200 and public.headers["cache-control"] == "no-store"
    view = public.json()
    assert view["joined"] == 2 and view["store"]["name"] == "Store Biz" and view["unit_price"] == "15000.00"
    assert "Ada" not in public.text and "Chidi" not in public.text and "2348031234567" not in public.text

    assert client.patch(f"/invoices/{first['invoice_id']}", json={"status": "paid"}).status_code == 200
    detail = client.get(f"{GROUPS}/{group['id']}").json()
    assert (detail["joined"], detail["paid"], detail["unpaid"]) == (2, 1, 1)
    assert detail["collected"] == "30000.00" and detail["outstanding"] == "15000.00"
    assert detail["by_option"] == {"Gold": 2, "Wine": 1}
    assert [m["status"] for m in detail["members"]] == ["paid", "unpaid"]
    listed = client.get(GROUPS).json()["items"][0]
    assert listed["paid"] == 1 and listed["collected"] == "30000.00"

    reminders = client.get(f"{GROUPS}/{group['id']}/reminders").json()["items"]
    assert [r["name"] for r in reminders] == ["Chidi Eze"]
    assert reminders[0]["whatsapp_url"].startswith("https://wa.me/2348051112222?text=")
    assert second["invoice_id"] in reminders[0]["whatsapp_url"]

    csv = client.get(f"{GROUPS}/{group['id']}/members.csv")
    assert csv.status_code == 200 and "Ada Obi" in csv.text and "paid" in csv.text

    organiser = client.get("/public/group/organiser/" + group["organiser_url"].rsplit("/", 1)[1]).json()
    assert [(m["name"], m["status"]) for m in organiser["members"]] == [("Ada Obi", "paid"), ("Chidi Eze", "unpaid")]
    assert "2348031234567" not in str(organiser) and organiser["paid"] == 1

    # A cancelled invoice drops out of the totals and the member can join again.
    assert client.patch(f"/invoices/{second['invoice_id']}", json={"status": "cancelled"}).status_code == 200
    assert client.get(f"{GROUPS}/{group['id']}").json()["outstanding"] == "0"
    rejoined = _join(client, group, name="Chidi Eze", phone="08051112222", option="Wine", quantity=1)
    assert rejoined.status_code == 201 and rejoined.json()["invoice_id"] != second["invoice_id"]


def test_groups_are_scoped_to_their_owner(client, db_session, store, monkeypatch):
    group = _create(client)
    rival = models.User(phone="+2348160000099", name="Rival", business_name="Rival Fabrics")
    db_session.add(rival)
    db_session.commit()
    _as(rival.id, monkeypatch)
    base = f"{GROUPS}/{group['id']}"
    assert client.get(GROUPS).json()["items"] == []
    assert client.get(base).status_code == 404
    assert client.patch(base, json={"status": "closed"}).status_code == 404
    assert client.get(f"{base}/members.csv").status_code == 404
    assert client.get(f"{base}/reminders").status_code == 404
    assert db_session.get(GroupOrder, group["id"]).status == "open"


def test_joins_are_refused_once_closed_or_past_the_deadline(client, db_session, store):
    group = _create(client)
    base = f"{GROUPS}/{group['id']}"
    assert client.patch(base, json={"status": "closed"}).json()["state"] == "closed"
    refused = _join(client, group)
    assert refused.status_code == 409 and "closed" in refused.json()["detail"]
    assert client.patch(base, json={"status": "open"}).status_code == 200
    row = db_session.get(GroupOrder, group["id"])
    row.deadline = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    db_session.commit()
    assert client.get(_public(group)).json()["state"] == "ended"
    refused = _join(client, group)
    assert refused.status_code == 409 and "deadline" in refused.json()["detail"]
    assert client.post(GROUPS, json={"title": "Late", "unit_price": "5000",
                                     "deadline": _future(-1)}).status_code == 422
    assert client.get("/public/group/" + "x" * 32).status_code == 404


def test_product_stock_is_respected_including_unpaid_members(client, db_session, store):
    _, product = store  # tracks stock: 2 left
    group = _create(client, product_id=product.id, unit_price=None, options=[])
    assert group["unit_price"] == "10000.00" and group["product_name"] == "Cake"
    assert client.get(_public(group)).json()["available"] == 2

    too_many = _join(client, group, option=None, quantity=3)
    assert too_many.status_code == 409 and "Only 2 left" in too_many.json()["detail"]
    first = _join(client, group, option=None, quantity=2)
    assert first.status_code == 201, first.text
    assert client.get(_public(group)).json()["available"] == 0
    sold_out = _join(client, group, name="Chidi Eze", phone="08051112222", option=None, quantity=1)
    assert sold_out.status_code == 409 and "sold out" in sold_out.json()["detail"]

    assert client.patch(f"/invoices/{first.json()['invoice_id']}", json={"status": "paid"}).status_code == 200
    db_session.refresh(product)
    assert product.quantity_in_stock == 0
    assert client.get(_public(group)).json()["available"] == 0


def test_event_ticket_groups_close_when_sales_close(client, db_session, store):
    owner, product = store
    product.quantity_in_stock = 10
    db_session.add(TicketEvent(
        user_id=owner.id, product_id=product.id, starts_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5),
        venue="Eko Hotel",
    ))
    db_session.commit()
    group = _create(client, product_id=product.id, options=[])
    refused = _join(client, group, option=None, quantity=1)
    assert refused.status_code == 409 and "sales have closed" in refused.json()["detail"]
