import base64
import io
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError
from zoneinfo import ZoneInfo

from app.api import routes_storefront as storefront
from app.api import routes_webhooks as webhooks
from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.core.config import settings
from app.models import models
from app.models.payment_models import PaymentProvider, PaymentStatus, PaymentTransaction
from app.services import escrow_service
from app.services.collections.base import ChargeStatus
from tests.test_store_delivery_fee import _seed_store

REQUESTS = "/public/store/teststore/requests"
INBOX = "/inventory/storefront/requests"
ORDERS = "/inventory/storefront/requests"


def _track(client, url):
    return client.get("/public/orders/" + url.rsplit("/", 1)[1])


def _invoice_request(client, monkeypatch, index=0):
    monkeypatch.setattr(
        "app.services.notification_service.NotificationService.send_invoice_notification",
        AsyncMock(return_value={"email": True, "whatsapp": False}),
    )
    row = client.get(INBOX).json()["items"][index]
    response = client.post("/invoices/", json={
        "customer_name": row["customer_name"], "customer_email": row["customer_email"],
        "amount": row["amount"], "lines": row["lines"], "storefront_request_id": row["id"],
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_buyer_tracks_a_pickup_order_through_fulfilment(client, manual_store, monkeypatch):
    owner, _, payload, notify = manual_store
    needed = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    payload.update(fulfilment_method="pickup", needed_by=needed.isoformat(), delivery_address="Ignored street")
    url = client.post(REQUESTS, json=payload).json()["tracking_url"]
    tracked = _track(client, url).json()
    assert tracked["stage"] == "received" and tracked["store"]["name"] == owner.business_name
    assert payload["customer_email"] not in str(tracked) and "Ignored" not in str(tracked)
    row = client.get(INBOX).json()["items"][0]
    assert row["fulfilment_method"] == "pickup" and row["delivery_address"] is None
    assert datetime.fromisoformat(row["needed_by"]) == needed

    invoice = _invoice_request(client, monkeypatch)
    tracked = _track(client, url).json()
    assert tracked["stage"] == "invoice_sent" and tracked["pay_url"].endswith(invoice["invoice_id"])
    assert client.get(f"/public/invoices/{invoice['invoice_id']}").json()["tracking_url"] == url
    order = client.get(f"{ORDERS}/active").json()["items"][0]
    assert [step["status"] for step in order["next_statuses"]] == ["preparing", "ready", "completed"]
    progress = f"{ORDERS}/{order['id']}/progress"
    assert client.post(progress, json={"status": "out_for_delivery"}).status_code == 409
    assert client.post(progress, json={"status": "preparing"}).json()["stage"] == "preparing"
    assert client.post(progress, json={"status": "preparing"}).status_code == 409
    notify.reset_mock()
    assert client.post(progress, json={"status": "ready"}).json()["stage_label"] == "Ready for pickup"
    assert notify.call_args.args[0] == payload["customer_email"] and url in notify.call_args.args[-1]
    steps = {step["key"]: step["done"] for step in _track(client, url).json()["steps"]}
    assert steps == {
        "received": True, "invoice_sent": True, "paid": False, "preparing": True, "ready": True, "completed": False,
    }
    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
        assert client.post(progress, json={"status": "completed"}).status_code == 404
        assert client.get(f"{ORDERS}/active").json()["total"] == 0
    assert client.post(progress, json={"status": "completed"}).status_code == 200
    assert client.get(f"{ORDERS}/active").json()["total"] == 0
    assert _track(client, url).json()["stage"] == "completed"
    assert client.get("/public/orders/" + "x" * 32).status_code == 404


def test_schedule_groups_items_by_lagos_day(client, db_session, manual_store, monkeypatch):
    _, product, payload, _ = manual_store
    product.track_stock = False
    db_session.commit()
    lagos = ZoneInfo("Africa/Lagos")
    tomorrow = datetime.now(lagos).date() + timedelta(days=1)
    needed = datetime.combine(tomorrow, datetime.min.time(), lagos) + timedelta(minutes=30)
    for email in ("a@example.com", "b@example.com"):
        body = {**payload, "customer_email": email, "needed_by": needed.astimezone(timezone.utc).isoformat()}
        assert client.post(REQUESTS, json=body).status_code == 201
    _invoice_request(client, monkeypatch)
    _invoice_request(client, monkeypatch)
    assert client.get(f"{ORDERS}/schedule").json()["days"] == [{
        "date": tomorrow.isoformat(), "overdue": False, "orders": 2,
        "items": [{"description": "Cake", "quantity": 4}],
    }]


def test_declining_hides_buyer_details_and_tells_the_buyer(client, db_session, manual_store):
    _, _, payload, notify = manual_store
    payload["delivery_address"] = "12 Test Street"
    url = client.post(REQUESTS, json=payload).json()["tracking_url"]
    request_id = client.get(INBOX).json()["items"][0]["id"]
    notify.reset_mock()
    assert client.delete(f"{INBOX}/{request_id}").status_code == 204
    assert client.delete(f"{INBOX}/{request_id}").status_code == 404
    tracked = _track(client, url).json()
    assert tracked["stage"] == "declined" and tracked["steps"] == []
    stored = db_session.get(models.StorefrontRequest, request_id)
    db_session.refresh(stored)
    assert stored.customer_email is None and stored.delivery_address is None
    assert notify.call_args.args[0] == payload["customer_email"] and "could not take" in notify.call_args.args[-1]


def test_request_fulfilment_choices_are_validated(client, db_session, manual_store):
    _, product, payload, _ = manual_store
    now = datetime.now(timezone.utc)
    for invalid in (
        {"fulfilment_method": "delivery"},
        {"needed_by": (now + timedelta(days=1)).replace(tzinfo=None).isoformat()},
        {"needed_by": (now - timedelta(days=1)).isoformat()},
        {"needed_by": (now + timedelta(days=200)).isoformat()},
    ):
        assert client.post(REQUESTS, json={**payload, **invalid}).status_code == 422, invalid
    product.fulfilment_type = "service"
    db_session.commit()
    assert client.post(REQUESTS, json={**payload, "fulfilment_method": "pickup"}).status_code == 422
    assert client.post(REQUESTS, json=payload).status_code == 201
    assert client.get(INBOX).json()["items"][0]["fulfilment_method"] is None


@pytest.fixture
def manual_store(db_session, monkeypatch):
    owner, product = _seed_store(db_session)
    owner.online_terms_v1_at = None
    owner.wallet_balance_kobo = 20000
    owner.email = "store@example.com"
    product.track_stock = True
    product.quantity_in_stock = 2
    product.storefront_discount_percent = 10
    db_session.commit()
    owner_id = owner.id
    for dep in (get_current_user_id, get_data_owner_id):
        monkeypatch.setitem(app.dependency_overrides, dep, lambda: owner_id)
    notify = Mock(return_value=True)
    monkeypatch.setattr("app.utils.smtp.send_smtp_email", notify)
    payload = {
        "customer_name": "Buyer", "customer_email": "buyer@example.com",
        "items": [{"product_id": product.id, "quantity": 2}], "expected_total_kobo": 1800000,
    }
    return owner, product, payload, notify


def test_manual_visibility_is_distinct_from_search(client, manual_store, db_session):
    owner, product, _, _ = manual_store
    status = client.get("/inventory/storefront").json()
    assert status["link_active"] and not status["live_in_search"]
    product.image_url = None
    db_session.commit()
    status = client.get("/inventory/storefront").json()
    assert status["listable_product_count"] == 0 and not status["live_in_search"]
    owner.store_status = "suspended"
    db_session.commit()
    assert not client.get("/inventory/storefront").json()["link_active"]


def _photo(color):
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, "PNG")
    return base64.b64encode(buffer.getvalue()).decode()


def test_reference_photos_are_private_and_distinct(client, manual_store, monkeypatch):
    owner, _, payload, _ = manual_store
    for invalid in ("bad", "YWJj", "x" * 600001):
        assert client.post(REQUESTS, json={**payload, "reference_photo": invalid}).status_code == 422
    for color in ("red", "blue"):
        assert client.post(REQUESTS, json={**payload, "reference_photo": _photo(color)}).status_code == 201
    inbox = client.get(INBOX).json()
    assert inbox["total"] == 2
    monkeypatch.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
    assert client.get(f"{INBOX}/{inbox['items'][0]['id']}/photo").status_code == 404


def test_request_to_manual_invoice_once(client, db_session, manual_store, monkeypatch):
    owner, product, payload, notify = manual_store
    payload["delivery_address"] = "12 Test Street, Ikeja"
    payload["reference_photo"] = _photo("red")
    urls = set()
    for _ in range(2):
        response = client.post(REQUESTS, json=payload)
        assert response.status_code == 201, response.text
        assert response.json()["received"] is True
        urls.add(response.json()["tracking_url"])
    assert len(urls) == 1
    seller = [call for call in notify.call_args_list if call.args[0] == owner.email]
    buyer = [call for call in notify.call_args_list if call.args[0] == payload["customer_email"]]
    assert len(seller) == len(buyer) == 1
    assert "/dashboard/storefront/orders" in seller[0].args[-1]
    assert payload["delivery_address"] not in seller[0].args[-1]
    assert urls.pop() in buyer[0].args[-1]
    assert not db_session.query(models.Invoice).count()
    assert not db_session.query(models.StorefrontOrderEscrow).count()
    assert not db_session.query(models.Customer).count()
    db_session.refresh(owner)
    assert owner.wallet_balance_kobo == 20000
    inbox = client.get(INBOX).json()
    assert inbox["total"] == 1
    row = inbox["items"][0]
    assert row["customer_email"] is None and row["customer_phone"] is None and row["delivery_address"] is None
    assert row["has_email"] and not row["has_phone"] and row["delivery_area"] == "Ikeja"
    assert payload["customer_email"] not in str(row) and "12 Test" not in str(row)
    assert row["has_photo"] and "reference_photo" not in row
    photo_url = f"{INBOX}/{row['id']}/photo"
    photo = client.get(photo_url).json()["reference_photo"]
    assert Image.open(io.BytesIO(base64.b64decode(photo))).format == "WEBP"
    assert row["lines"] == [{"product_id": product.id, "description": "Cake", "quantity": 2, "unit_price": 9000}]
    send = AsyncMock(return_value={"email": True, "whatsapp": False})
    monkeypatch.setattr("app.services.notification_service.NotificationService.send_invoice_notification", send)
    invoice = {
        "customer_name": row["customer_name"], "customer_email": "someone-else@example.com",
        "amount": row["amount"], "lines": row["lines"], "storefront_request_id": row["id"],
    }
    response = client.post("/invoices/", json=invoice)
    assert response.status_code == 200, response.text
    assert response.json()["delivery_status"]["email"] == "accepted"
    assert send.await_args.kwargs["customer_email"] == payload["customer_email"]
    active = client.get(f"{INBOX}/active").json()["items"][0]
    assert active["customer_email"] == payload["customer_email"]
    assert active["delivery_address"] == payload["delivery_address"]
    assert client.get(INBOX).json()["total"] == 0
    assert client.post("/invoices/", json=invoice).status_code == 400
    send.assert_awaited_once()
    saved = db_session.query(models.Invoice).one()
    assert saved.status == "pending" and saved.online_fee_kobo is None
    detail = client.get(f"/invoices/{saved.invoice_id}").json()
    assert detail["storefront_delivery_address"] == payload["delivery_address"]
    assert detail["storefront_photo"] == photo
    assert client.get(photo_url).status_code == 404
    public = client.get(f"/public/invoices/{saved.invoice_id}")
    assert public.status_code == 200 and payload["delivery_address"] not in public.text
    assert photo not in public.text
    db_session.refresh(owner)
    db_session.refresh(product)
    assert owner.wallet_balance_kobo == 15000
    assert product.quantity_in_stock == 2


def test_phone_request_is_private_and_dismissible(client, manual_store, monkeypatch):
    owner, _, payload, _ = manual_store
    payload.update(customer_email=None, customer_phone="08012345678")
    assert client.post(REQUESTS, json=payload).status_code == 201
    row = client.get(INBOX).json()["items"][0]
    assert row["customer_phone"] is None and row["has_phone"] and not row["has_email"]
    assert row["delivery_area"] is None
    path = f"{INBOX}/{row['id']}"
    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
        assert client.get(INBOX).json()["items"] == []
        assert client.delete(path).status_code == 404
    assert client.delete(path).status_code == 204
    assert client.get(INBOX).json()["total"] == 0


def test_request_alert_uses_whatsapp_only_inside_the_free_window(client, db_session, manual_store, monkeypatch):
    owner, _, payload, notify = manual_store
    owner.phone_verified = True
    db_session.commit()
    send = Mock(return_value=True)
    open_chats: set[str] = set()
    monkeypatch.setattr(settings, "WHATSAPP_API_KEY", "test")
    monkeypatch.setattr("app.bot.whatsapp_client.WhatsAppClient.send_text", send)
    monkeypatch.setattr("app.bot.conversation_window.is_window_open", lambda phone: phone in open_chats)
    assert client.post(REQUESTS, json=payload).status_code == 201
    send.assert_not_called()
    assert notify.call_args_list[0].args[0] == owner.email
    notify.reset_mock()
    open_chats.add(owner.phone.lstrip("+"))
    assert client.post(REQUESTS, json={**payload, "customer_email": "second@example.com"}).status_code == 201
    send.assert_called_once()
    assert send.call_args.args[0] == owner.phone.lstrip("+")
    assert "No payment has been made" in send.call_args.args[1]
    assert owner.email not in [call.args[0] for call in notify.call_args_list]


def test_request_checks_contact_stock_price_and_payment_mode(client, db_session, manual_store):
    owner, _, payload, notify = manual_store
    assert client.post(REQUESTS, json={**payload, "customer_email": None}).status_code == 422
    assert client.post(REQUESTS, json={**payload, "delivery_address": "x" * 201}).status_code == 422
    assert client.post(REQUESTS, json={**payload, "expected_total_kobo": 1}).status_code == 409
    payload["items"][0]["quantity"] = 3
    assert client.post(REQUESTS, json=payload).status_code == 400
    owner.online_terms_v1_at = models.utcnow()
    db_session.commit()
    assert client.post(REQUESTS, json=payload).status_code == 409
    notify.assert_not_called()
    assert client.get(INBOX).json()["total"] == 0


def test_failed_manual_conversion_preserves_request(client, db_session, manual_store):
    owner, _, payload, _ = manual_store
    assert client.post(REQUESTS, json=payload).status_code == 201
    row = client.get(INBOX).json()["items"][0]
    owner.wallet_balance_kobo = 0
    db_session.commit()
    data = {"storefront_request_id": row["id"], "amount": row["amount"], "customer_email": row["customer_email"]}
    assert client.post("/invoices/", json=data).status_code == 403
    owner.wallet_balance_kobo = 20000
    owner.online_terms_v1_at = models.utcnow()
    db_session.commit()
    assert client.post("/invoices/", json=data).status_code == 400
    assert client.get(INBOX).json()["total"] == 1
    assert not db_session.query(models.Invoice).count()


@pytest.fixture
def checkout(db_session, monkeypatch):
    owner, product = _seed_store(db_session)
    monkeypatch.setattr(settings, "ESCROW_ENABLED", True)
    monkeypatch.setattr(escrow_service, "is_trusted_seller", lambda *a: False)
    monkeypatch.setattr(escrow_service, "detect_order_collusion", lambda *a, **kw: None)
    monkeypatch.setattr(escrow_service, "seller_velocity_hold_reason", lambda *a: None)
    monkeypatch.setattr(escrow_service, "send_delivery_code", Mock())
    start = AsyncMock(return_value={"authorization_url": "https://pay.example.test/order"})
    monkeypatch.setattr("app.services.invoice_payment_service.start_invoice_payment", start)
    payload = {
        "customer_name": "Buyer",
        "customer_phone": "+2348161111111",
        "items": [{"product_id": product.id, "quantity": 1}],
        "delivery_note": "12 Test St, Ikeja; blue gate",
    }
    return owner, payload, start


def test_payment_starts_only_after_protection_is_persisted(client, db_session, checkout):
    _, payload, start = checkout

    async def initialize(db, invoice, owner, **kwargs):
        row = db.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one_or_none()
        assert row is not None, "A payable link must never precede the protection record"
        assert row.status == "pending"
        assert row.confirmation_code
        return {"authorization_url": "https://pay.example.test/order"}

    start.side_effect = initialize
    response = client.post("/public/store/teststore/order", json=payload)
    assert response.status_code == 200, response.text


def test_protection_failure_never_initializes_payment(client, db_session, checkout, monkeypatch):
    _, payload, start = checkout
    monkeypatch.setattr(escrow_service, "create_order_escrow", Mock(side_effect=RuntimeError("database unavailable")))
    response = client.post("/public/store/teststore/order", json=payload)
    assert response.status_code == 503, response.text
    assert "protection" in response.json()["detail"].lower()
    start.assert_not_awaited()

    invoice = db_session.query(models.Invoice).filter_by(channel="storefront").one()
    retry = client.post(f"/public/invoices/{invoice.invoice_id}/pay")
    assert retry.status_code == 409
    start.assert_not_awaited()


def test_separate_checkouts_do_not_share_invoice_or_release_code(client, db_session, checkout):
    _, payload, _ = checkout
    first = client.post("/public/store/teststore/order", json=payload)
    second = client.post("/public/store/teststore/order", json={**payload, "delivery_note": "24 Other Street"})
    assert first.status_code == second.status_code == 200
    assert first.json()["invoice_id"] != second.json()["invoice_id"]
    assert first.json()["delivery_code"] != second.json()["delivery_code"]


def test_duplicate_product_lines_cannot_bypass_quantity_or_stock_limits():
    with pytest.raises(ValidationError, match="once"):
        storefront.StoreOrderIn(
            customer_name="Buyer", customer_phone="08012345678",
            items=[{"product_id": 1, "quantity": 50}, {"product_id": 1, "quantity": 50}],
        )


def _record_payment(db, owner, invoice_id, provider_name):
    invoice = db.query(models.Invoice).filter_by(invoice_id=invoice_id).one()
    transaction = PaymentTransaction(
        user_id=owner.id, reference=f"INVPAY-{invoice_id}-RETRY", amount=1030000, currency="NGN",
        plan_before="free", plan_after="free", provider=PaymentProvider.PAYSTACK,
        status=PaymentStatus.PENDING, customer_email="buyer@example.test",
        payment_metadata={"invoice_id": invoice_id, "collector": provider_name},
    )
    db.add(transaction)
    db.commit()
    return invoice, transaction


@pytest.mark.parametrize("provider_name", ["paystack", "flutterwave"])
@pytest.mark.parametrize("recovery_path", ["webhook", "checkout_return"])
def test_payment_retry_recovers_after_invoice_commit(
    client, db_session, checkout, monkeypatch, provider_name, recovery_path,
):
    owner, payload, _ = checkout
    response = client.post("/public/store/teststore/order", json=payload)
    invoice_id = response.json()["invoice_id"]
    invoice, transaction = _record_payment(db_session, owner, invoice_id, provider_name)
    collector = Mock()
    collector.verify_charge.return_value = ChargeStatus(
        status="successful", amount_kobo=1030000, currency="NGN", raw={},
    )
    select_collector = Mock(return_value=collector)
    monkeypatch.setattr("app.services.collections.get_collection_provider_named", select_collector)
    real_activate = escrow_service.activate_escrow_on_payment
    activate = Mock(side_effect=RuntimeError("temporary activation failure"))
    monkeypatch.setattr(escrow_service, "activate_escrow_on_payment", activate)
    data = {"reference": transaction.reference, "tx_ref": transaction.reference, "status": "successful"}
    event = {"event": "charge.success" if provider_name == "paystack" else "charge.completed", "data": data}
    handler = (
        webhooks._handle_paystack_invoice_payment
        if provider_name == "paystack" else webhooks._handle_flutterwave_invoice_payment
    )
    with pytest.raises(HTTPException) as failure:
        handler(event, db_session, None)
    assert failure.value.status_code == 503
    db_session.refresh(invoice)
    db_session.refresh(transaction)
    assert invoice.status == "paid"
    assert transaction.status == PaymentStatus.PENDING
    assert db_session.query(models.WebhookEvent).filter_by(external_id=transaction.reference).count() == 1

    monkeypatch.setattr(escrow_service, "activate_escrow_on_payment", real_activate)
    if recovery_path == "webhook":
        assert handler(event, db_session, None)["status"] == "success"
    else:
        response = client.post(f"/public/invoices/{invoice_id}/verify", params={"reference": transaction.reference})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "paid"
    select_collector.assert_called_with(provider_name)
    row = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
    assert row.status == "held"
    assert row.charge_reference == transaction.reference
    db_session.refresh(transaction)
    assert transaction.status == PaymentStatus.SUCCESS
    assert handler(event, db_session, None)["status"] == "duplicate"


@pytest.mark.parametrize("provider_name", ["paystack", "flutterwave"])
def test_temporary_verification_failure_requests_provider_retry(
    db_session, checkout, monkeypatch, provider_name,
):
    collector = Mock()
    collector.verify_charge.side_effect = TimeoutError("temporary verification outage")
    monkeypatch.setattr("app.services.collections.get_collection_provider_named", lambda name: collector)
    handler = (
        webhooks._handle_paystack_invoice_payment
        if provider_name == "paystack" else webhooks._handle_flutterwave_invoice_payment
    )
    payload = {
        "event": "charge.success" if provider_name == "paystack" else "charge.completed",
        "data": {
            "reference": "INVPAY-RETRY", "tx_ref": "INVPAY-RETRY", "status": "successful",
            "metadata": {"invoice_id": "INV-1"}, "meta": {"invoice_id": "INV-1"},
        },
    }
    with pytest.raises(HTTPException) as failure:
        handler(payload, db_session, None)
    assert failure.value.status_code == 503


@pytest.mark.parametrize("provider_name", ["paystack", "flutterwave"])
@pytest.mark.parametrize("amount,currency", [(100, "NGN"), (1030000, "USD"), (None, "NGN"), (1030000, None)])
def test_checkout_return_rejects_incomplete_or_mismatched_charge(
    client, db_session, checkout, monkeypatch, provider_name, amount, currency,
):
    owner, payload, _ = checkout
    invoice_id = client.post("/public/store/teststore/order", json=payload).json()["invoice_id"]
    invoice, transaction = _record_payment(db_session, owner, invoice_id, provider_name)
    collector = Mock()
    collector.verify_charge.return_value = ChargeStatus(status="successful", amount_kobo=amount, currency=currency)
    monkeypatch.setattr("app.services.collections.get_collection_provider_named", lambda name: collector)
    response = client.post(f"/public/invoices/{invoice_id}/verify", params={"reference": transaction.reference})
    assert response.status_code == 409, response.text
    db_session.refresh(invoice)
    db_session.refresh(transaction)
    assert invoice.status == "pending"
    assert transaction.status == PaymentStatus.PENDING
    assert db_session.query(models.WebhookEvent).count() == 0


@pytest.mark.parametrize("reference", ["INVPAY-UNKNOWN", "INVPAY-OTHER-INVOICE-RETRY"])
def test_checkout_return_requires_a_reference_for_this_invoice(client, db_session, checkout, monkeypatch, reference):
    owner, payload, _ = checkout
    invoice_id = client.post("/public/store/teststore/order", json=payload).json()["invoice_id"]
    _, transaction = _record_payment(db_session, owner, invoice_id, "paystack")
    transaction.reference = "INVPAY-OTHER-INVOICE-RETRY"
    transaction.payment_metadata = {"invoice_id": "INV-OTHER"}
    db_session.commit()
    select_collector = Mock()
    monkeypatch.setattr("app.services.collections.get_collection_provider_named", select_collector)
    response = client.post(f"/public/invoices/{invoice_id}/verify", params={"reference": reference})
    assert response.status_code == 400
    select_collector.assert_not_called()


def test_changed_checkout_total_requires_buyer_review(client, db_session, checkout):
    _, payload, start = checkout
    response = client.post("/public/store/teststore/order", json={**payload, "expected_total_kobo": 1030001})
    assert response.status_code == 409
    assert "Prices or delivery fees have changed" in response.json()["detail"]
    start.assert_not_awaited()
    assert db_session.query(models.Invoice).count() == 0

    response = client.post("/public/store/teststore/order", json={**payload, "expected_total_kobo": 1030000})
    assert response.status_code == 200, response.text
    assert start.await_args.kwargs["charge_amount_kobo"] == 1030000
