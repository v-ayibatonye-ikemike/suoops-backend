import datetime as dt
from unittest.mock import AsyncMock, Mock

import pytest

from app.models import models
from app.services.order_chat_draft import OrderChatDraftService, rule_based_draft
from tests.test_storefront_checkout_safety import (
    INBOX,
    _track,
    manual_store,  # noqa: F401 - shared fixture
)

LOG = f"{INBOX}/log"


@pytest.fixture(autouse=True)
def _quiet_invoice_delivery(monkeypatch):
    monkeypatch.setattr(
        "app.services.notification_service.NotificationService.send_invoice_notification",
        AsyncMock(return_value={"email": True, "whatsapp": False}),
    )


def _order(product_id, **extra):
    return {
        "customer_name": "Ada Obi", "customer_phone": "0803 123 4567",
        "items": [
            {"product_id": product_id, "quantity": 2, "unit_price": "9500"},
            {"description": "Delivery to Lekki", "quantity": 1, "unit_price": "2000"},
        ],
        "fulfilment_method": "delivery", "delivery_address": "5 Admiralty Way, Lekki, Lagos",
        **extra,
    }


def _mark_paid(db_session, invoice_id):
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=invoice_id).one()
    invoice.status = "paid"
    db_session.commit()


def _invoice(client, row):
    response = client.post("/invoices/", json={
        "customer_name": row["customer_name"], "amount": row["amount"], "lines": row["lines"],
        "storefront_request_id": row["id"],
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_seller_logs_and_invoices_an_order_without_storefront_or_manual_payments(client, db_session, manual_store):  # noqa: F811
    owner, product, _, _ = manual_store
    owner.storefront_enabled = False
    owner.online_terms_v1_at = models.utcnow()  # online payments on: buyers would normally check out online
    db_session.commit()
    assert client.post(LOG, json={**_order(product.id), "customer_phone": None}).status_code == 422
    assert client.post(LOG, json={**_order(product.id), "items": [{"product_id": 999, "quantity": 1,
                                                                     "unit_price": "5000"}]}).status_code == 422
    response = client.post(LOG, json=_order(product.id))
    assert response.status_code == 201, response.text
    logged = response.json()
    assert client.post(LOG, json=_order(product.id)).json()["id"] == logged["id"]  # double tap
    assert logged["source"] == "seller" and float(logged["amount"]) == 21000
    assert logged["customer_phone"] == "+2348031234567" and logged["delivery_address"].startswith("5 Admiralty")

    row = client.get(INBOX).json()["items"][0]
    assert row["id"] == logged["id"] and row["customer_phone"] == "+2348031234567"
    assert row["lines"][1] == {"description": "Delivery to Lekki", "quantity": 1, "unit_price": 2000,
                               "product_id": None}
    invoice = _invoice(client, row)
    assert _track(client, logged["tracking_url"]).json()["pay_url"].endswith(invoice["invoice_id"])
    order = client.get(f"{INBOX}/active").json()["items"][0]
    assert order["source"] == "seller" and order["customer_phone"] == "+2348031234567"


def test_store_requests_still_need_online_checkout(client, db_session, manual_store):  # noqa: F811
    owner, product, payload, _ = manual_store
    assert client.post("/public/store/teststore/requests", json=payload).status_code == 201
    owner.online_terms_v1_at = models.utcnow()
    db_session.commit()
    row = client.get(INBOX).json()["items"][0]
    assert row["source"] == "store" and row["customer_email"] is None
    response = client.post("/invoices/", json={
        "customer_name": "Buyer", "amount": row["amount"], "lines": row["lines"], "storefront_request_id": row["id"],
    })
    assert response.status_code == 400 and "check out online" in response.text


def test_rider_link_runs_the_delivery_and_shares_only_the_latest_location(client, db_session, manual_store):  # noqa: F811
    owner, product, _, _ = manual_store
    logged = client.post(LOG, json=_order(
        product.id, pickup_address="12 Herbert Macaulay Way, Yaba, Lagos", rider_name="Musa Bello",
        rider_phone="08051112222",
    )).json()
    link = client.post(f"{INBOX}/{logged['id']}/rider-link", json={}).json()
    token = link["rider_url"].rsplit("/", 1)[1]
    assert link["share_url"].startswith("https://wa.me/2348051112222?text=")
    ride = f"/public/ride/{token}"
    view = client.get(ride).json()
    assert view["confirmed"] is False and view["actions"] == [] and view["is_job"]
    assert view["pickup_address"].startswith("12 Herbert") and view["customer_phone"] == "+2348031234567"
    assert client.post(f"{ride}/location", json={"lat": 6.5, "lng": 3.3}).status_code == 409

    invoice = _invoice(client, client.get(INBOX).json()["items"][0])
    assert client.get(ride).json()["actions"] == ["out_for_delivery", "completed"]
    assert client.post(f"{ride}/status", json={"status": "out_for_delivery"}).json()["sharing"] is True
    assert client.post(f"{ride}/location", json={"lat": 6.4281, "lng": 3.4219}).json()["saved"] is True
    assert client.post(f"{ride}/location", json={"lat": 6.43, "lng": 3.43}).json()["saved"] is False
    tracked = _track(client, logged["tracking_url"]).json()
    delivery = tracked["delivery"]
    assert delivery["pickup_area"] == "Yaba, Lagos" and delivery["dropoff_area"] == "Lekki, Lagos"
    assert delivery["location"]["lat"] == 6.4281 and delivery["rider_name"] == "Musa"
    assert "Admiralty" not in str(tracked) and "+2348031234567" not in str(tracked)

    # Regenerating invalidates the old link; completing clears the position and hides contact details.
    new = client.post(f"{INBOX}/{logged['id']}/rider-link", json={"regenerate": True}).json()["rider_url"]
    assert client.get(ride).status_code == 404
    ride = "/public/ride/" + new.rsplit("/", 1)[1]
    unpaid = client.post(f"{ride}/status", json={"status": "completed"})
    assert unpaid.status_code == 409 and "isn't paid yet" in unpaid.json()["detail"]
    _mark_paid(db_session, invoice["invoice_id"])
    assert client.post(f"{ride}/status", json={"status": "completed"}).status_code == 200
    stored = db_session.get(models.StorefrontRequest, logged["id"])
    db_session.refresh(stored)
    assert stored.fulfilment_status == "completed" and stored.rider_lat is None and stored.rider_located_at is None
    done = client.get(ride).json()
    assert done["stage"] == "completed" and done["customer_phone"] is None and done["dropoff_address"] is None
    assert client.post(f"{ride}/status", json={"status": "completed"}).status_code == 409
    assert client.get(f"{INBOX.rsplit('/', 1)[0]}/riders").json()["riders"] == [
        {"name": "Musa Bello", "phone": "+2348051112222"},
    ]
    assert client.delete(f"{INBOX}/{logged['id']}/rider-link").status_code == 204
    assert client.get(ride).status_code == 404


def test_seller_is_told_when_the_rider_marks_the_order_delivered(client, db_session, manual_store, monkeypatch):  # noqa: F811,E501
    from app.services import storefront_orders

    alerts = Mock(return_value=True)
    monkeypatch.setattr(storefront_orders, "notify_seller", alerts)
    owner, product, _, _ = manual_store
    logged = client.post(LOG, json=_order(product.id, rider_name="Musa Bello", rider_phone="08051112222")).json()
    invoice = _invoice(client, client.get(INBOX).json()["items"][0])
    token = client.post(f"{INBOX}/{logged['id']}/rider-link", json={}).json()["rider_url"].rsplit("/", 1)[1]

    assert client.post(f"/public/ride/{token}/status", json={"status": "out_for_delivery"}).status_code == 200
    assert client.post(f"/public/ride/{token}/status", json={"status": "completed"}).status_code == 409
    alerts.assert_not_called()
    _mark_paid(db_session, invoice["invoice_id"])
    client.post(f"/public/ride/{token}/status", json={"status": "completed"})
    alerts.assert_called_once()
    email, _phone, subject, message = alerts.call_args.args
    assert email == owner.email and subject == "Order delivered"
    assert f"Musa Bello marked order #{logged['id']}" in message and "/dashboard/storefront/orders" in message


def test_pickup_orders_cannot_get_a_rider_link(client, manual_store):  # noqa: F811
    _, product, _, _ = manual_store
    body = {**_order(product.id), "fulfilment_method": "pickup"}
    logged = client.post(LOG, json=body).json()
    assert logged["delivery_address"] is None
    assert client.post(f"{INBOX}/{logged['id']}/rider-link", json={}).status_code == 409
    assert client.post(LOG, json={**body, "rider_name": "Musa"}).status_code == 422


def test_rule_based_draft_reads_a_whatsapp_chat(db_session, manual_store):  # noqa: F811
    owner, product, _, _ = manual_store
    now = dt.datetime(2026, 12, 29, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=1)))
    chat = (
        "[29/12/2026, 8:41 AM] Chioma Eze: Good morning, I want 2 cakes for my daughter's birthday\n"
        "[29/12/2026, 8:42 AM] Store Biz: Ok ma, delivery or pickup?\n"
        "[29/12/2026, 8:43 AM] Chioma Eze: Deliver to 14 Bode Thomas Street, Surulere by 4pm tomorrow\n"
        "[29/12/2026, 8:44 AM] Chioma Eze: my number is 0809 555 1234\n"
    )
    draft = rule_based_draft(chat, [product], {"store biz"}, now)
    assert draft.customer_name == "Chioma Eze" and draft.customer_phone == "08095551234"
    assert [(i.product_id, i.quantity) for i in draft.items] == [(product.id, 2)]
    assert draft.fulfilment_method == "delivery" and draft.delivery_address == "14 Bode Thomas Street, Surulere"
    assert draft.needed_by_local == "2026-12-30T16:00"

    notes = (
        "Call from Tunde. Pick up from 3 Allen Avenue, Ikeja and drop off at 7 Akin Adesola, VI. "
        "Package: documents. 3.5k"
    )
    job = rule_based_draft(notes, [], set(), now)
    assert job.pickup_address == "3 Allen Avenue, Ikeja" and job.delivery_address == "7 Akin Adesola, VI"
    assert job.items[0].description == "Delivery: documents" and job.items[0].unit_price == 3500
    free = rule_based_draft("Small chops tray - 25k\n2 x Zobo @ 1,500", [], set(), now)
    assert [(i.description, i.quantity, i.unit_price) for i in free.items] == [
        ("Small chops tray", 1, 25000), ("Zobo", 2, 1500),
    ]


async def test_ai_draft_keeps_contacts_from_the_original_text_and_checks_products(db_session, manual_store):  # noqa: F811
    from app.core.config import settings
    from app.services.order_chat_draft import _AIDraft, _AIItem

    owner, product, _, _ = manual_store
    gateway = AsyncMock()
    gateway.generate_structured.return_value = _AIDraft(
        customer_name="[PHONE_REDACTED]", fulfilment_method="pickup", needed_by_local="2026-12-31T10:30",
        items=[_AIItem(product_id=product.id, description="cake", quantity=3), _AIItem(product_id=12345,
               description="Candles", quantity=1, unit_price=500)],
    )
    settings.AI_ORDER_DRAFT_ENABLED, previous = True, settings.AI_ORDER_DRAFT_ENABLED
    try:
        result = await OrderChatDraftService(db_session, gateway=gateway).draft(
            "Name: Ada. 3 cakes and candles, I'll pick up 31st Dec 10:30am. ada@example.com 08031234567",
            owner=owner, actor_user_id=owner.id,
        )
    finally:
        settings.AI_ORDER_DRAFT_ENABLED = previous
    draft = result["draft"]
    assert result["ai_generated"] and draft["customer_name"] == "Ada"
    assert draft["customer_email"] == "ada@example.com" and draft["customer_phone"] == "08031234567"
    assert draft["items"][0] == {"product_id": product.id, "description": "Cake", "quantity": 3,
                                 "unit_price": "10000.00"}
    assert draft["items"][1]["product_id"] is None and draft["needed_by_local"] == "2026-12-31T10:30"
    assert not db_session.query(models.StorefrontRequest).count()


def test_draft_from_chat_endpoint_falls_back_without_ai(client, db_session, manual_store):  # noqa: F811
    response = client.post(f"{INBOX}/draft-from-chat", json={"text": "Tunde 08031234567: 2 cakes, I'll pick up today"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ai_generated"] is False and body["draft"]["customer_phone"] == "08031234567"
    assert body["draft"]["fulfilment_method"] == "pickup" and body["draft"]["items"][0]["quantity"] == 2
    assert not db_session.query(models.StorefrontRequest).count()


RIDER = "2348051112222"


def _wa(kind: str, sender: str = RIDER, **body) -> dict:
    message = {"from": sender, "id": f"wamid.{kind}.{sender}", "type": kind, **body}
    return {"entry": [{"changes": [{"value": {"messages": [message]}}]}]}


def _pin(lat: float, lng: float, sender: str = RIDER) -> dict:
    return _wa("location", sender, location={"latitude": lat, "longitude": lng, "name": "Lekki Phase 1"})


async def _deliver(db_session, payload: dict) -> Mock:
    from app.bot.whatsapp_adapter import WhatsAppHandler

    bot = Mock()
    await WhatsAppHandler(bot, Mock(), db_session).handle_incoming(payload)
    return bot.send_text


def _job(client, product_id, customer: str, needed_by: str | None = None) -> dict:
    logged = client.post(LOG, json=_order(
        product_id, customer_name=customer, rider_name="Musa Bello", rider_phone="0805 111 2222", needed_by=needed_by,
    )).json()
    _invoice(client, client.get(INBOX).json()["items"][0])
    return logged


async def test_rider_whatsapp_pin_never_starts_a_job_and_updates_every_job_on_the_way(
    client, db_session, manual_store,  # noqa: F811
):
    _, product, _, _ = manual_store
    soon = dt.datetime.now(dt.UTC) + dt.timedelta(days=2)
    later = _job(client, product.id, "Ada Obi", (soon + dt.timedelta(hours=3)).isoformat())
    sooner = _job(client, product.id, "Bola Ade", soon.isoformat())
    req = models.StorefrontRequest

    # Not on the way yet: a pin (which anyone could send from the rider's number) starts nothing.
    send = await _deliver(db_session, _pin(6.4281, 3.4219))
    assert "Out for delivery" in send.call_args.args[1] and "Location updated" not in send.call_args.args[1]
    db_session.expire_all()
    for job_id in (sooner["id"], later["id"]):
        row = db_session.get(req, job_id)
        assert row.fulfilment_status is None and row.rider_lat is None

    # Started from the rider link: a pin only updates the job that is on the way.
    db_session.get(req, sooner["id"]).fulfilment_status = "out_for_delivery"
    db_session.commit()
    send = await _deliver(db_session, _pin(6.4281, 3.4219))
    assert send.call_args.args == (f"+{RIDER}", "Location updated for Bola's delivery. "
                                   "Send your current location again anytime to update it.")
    db_session.expire_all()
    first, second = db_session.get(req, sooner["id"]), db_session.get(req, later["id"])
    assert first.fulfilment_status == "out_for_delivery" and first.rider_lat == 6.4281
    assert second.fulfilment_status is None and second.rider_lat is None
    tracked = _track(client, sooner["tracking_url"]).json()["delivery"]
    assert tracked["location"]["lat"] == 6.4281 and tracked["location"]["updated_at"]

    # Both on the way: one rider, one position, so a new pin moves both (no 10s throttle for pins).
    db_session.get(req, later["id"]).fulfilment_status = "out_for_delivery"
    db_session.commit()
    send = await _deliver(db_session, _pin(6.44, 3.43))
    assert "for Bola and Ada's deliveries" in send.call_args.args[1]
    db_session.expire_all()
    assert {db_session.get(req, i).rider_lat for i in (sooner["id"], later["id"])} == {6.44}

    send = await _deliver(db_session, _wa("unsupported", errors=[{"code": 131051}]))
    assert send.call_args.args[1].startswith("Live location can't be read by SuoOps")


async def test_whatsapp_location_from_someone_who_is_not_an_active_rider_changes_nothing(
    client, db_session, manual_store,  # noqa: F811
):
    _, product, _, _ = manual_store
    logged = client.post(LOG, json=_order(product.id, rider_name="Musa", rider_phone=RIDER)).json()  # not invoiced
    send = await _deliver(db_session, _pin(6.5, 3.3))
    send_stranger = await _deliver(db_session, _pin(6.5, 3.3, sender="2348090000000"))
    unsupported = await _deliver(db_session, _wa("unsupported", sender="2348090000000"))
    for reply in (send, send_stranger, unsupported):
        assert "Location updated" not in reply.call_args.args[1] and "Live location" not in reply.call_args.args[1]
    db_session.expire_all()
    row = db_session.get(models.StorefrontRequest, logged["id"])
    assert row.rider_lat is None and row.fulfilment_status is None


def test_rider_link_message_and_page_mention_whatsapp_location(client, manual_store):  # noqa: F811
    _, product, _, _ = manual_store
    logged = client.post(LOG, json=_order(product.id, rider_phone="08051112222")).json()
    link = client.post(f"{INBOX}/{logged['id']}/rider-link", json={}).json()
    assert "send%20your%20current%20location%20to%20SuoOps%20on%20WhatsApp" in link["share_url"]
    view = client.get("/public/ride/" + link["rider_url"].rsplit("/", 1)[1]).json()
    assert view["suoops_whatsapp"] == "2348106865807"


def test_read_only_team_member_cannot_log_orders_or_manage_rider_links(client, db_session, manual_store):  # noqa: F811
    from app.api.main import app
    from app.api.routes_auth import get_current_user_id
    from app.models.team_models import Team, TeamMember

    owner, product, _, _ = manual_store
    logged = client.post(LOG, json=_order(product.id)).json()
    member = models.User(name="Member", phone="+2348012345699")
    team = Team(name="Shop team", admin_user_id=owner.id)
    db_session.add_all([member, team])
    db_session.flush()
    db_session.add(TeamMember(user_id=member.id, team_id=team.id))
    db_session.commit()
    app.dependency_overrides[get_current_user_id] = lambda: member.id
    assert client.get(INBOX).status_code == 200
    assert client.post(LOG, json=_order(product.id, customer_name="Other")).status_code == 403
    assert client.post(f"{INBOX}/{logged['id']}/rider-link", json={}).status_code == 403
    assert client.delete(f"{INBOX}/{logged['id']}/rider-link").status_code == 403
