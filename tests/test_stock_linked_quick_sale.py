from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from celery import Task
from fastapi.testclient import TestClient

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.db.session import SessionLocal, get_db
from app.models import models
from app.models.inventory_models import Product, StockMovement
from app.services.invoice_components.quota import InvoiceQuotaMixin
from app.services.invoice_components.status import InvoiceStatusMixin
from app.services.invoice_service import InvoiceService
from app.services.notification.service import NotificationService
from app.services.pdf_service import PDFService
from app.utils.feature_gate import platform_fee_kobo


class SalePDF(PDFService):
    def __init__(self):
        pass

    def generate_receipt_pdf(self, invoice):
        return f"https://example.test/receipts/{invoice.invoice_id}.pdf"


@pytest.fixture
def sale_context(monkeypatch):
    from app.api import routes_invoice

    session = SessionLocal()
    owner = models.User(
        name="Shop owner", phone="+2348012345678", email="owner@example.test",
        wallet_balance_kobo=1_000_000,
    )
    session.add(owner)
    session.commit()
    product = Product(
        user_id=owner.id, sku="SOAP", name="Soap", selling_price=Decimal("100.00"),
        cost_price=Decimal("10"), quantity_in_stock=5, track_stock=True,
        is_active=True, fulfilment_type="physical",
    )
    session.add(product)
    session.commit()
    monkeypatch.setattr(
        routes_invoice, "get_invoice_service_for_user", lambda user_id, db: InvoiceService(db, SalePDF())
    )
    monkeypatch.setattr(Task, "apply_async", Mock(return_value=Mock()))
    monkeypatch.setattr(InvoiceQuotaMixin, "_sync_wallet_balance", lambda *args: None)
    monkeypatch.setattr(InvoiceStatusMixin, "_notify_business_with_receipt", lambda *args: None)
    monkeypatch.setattr(InvoiceStatusMixin, "_check_and_send_low_stock_alerts", lambda *args: None)
    monkeypatch.setattr(NotificationService, "send_receipt_notification", AsyncMock(return_value={}))
    old_overrides = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user_id] = lambda: owner.id
    app.dependency_overrides[get_data_owner_id] = lambda: owner.id
    try:
        yield TestClient(app), session, owner, product
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(old_overrides)
        session.close()


def sale_payload(product, *, quantity=2, operation_id=None):
    return {
        "operation_id": operation_id or str(uuid4()),
        "amount": str(Decimal("100.00") * quantity),
        "payment_method": "cash",
        "customer_name": "Returning buyer",
        "lines": [{
            "product_id": product.id, "description": "Soap",
            "quantity": quantity, "unit_price": "100.00",
        }],
    }


def test_catalogue_sale_updates_stock_fee_receipt_and_customer_once(sale_context):
    client, session, owner, product = sale_context
    balance = owner.wallet_balance_kobo
    payload = sale_payload(product)
    result = client.post("/invoices/quick-sale", json=payload)
    assert result.status_code == 200, result.text
    data = result.json()
    session.expire_all()
    assert data["status"] == "paid"
    assert data["receipt_pdf_url"]
    assert data["customer_name"] == "Returning buyer"
    assert product.quantity_in_stock == 3
    assert owner.wallet_balance_kobo == balance - platform_fee_kobo(200, channel="manual")
    movements = session.query(StockMovement).filter_by(product_id=product.id).all()
    assert len(movements) == 1
    assert movements[0].quantity == -2
    replay = client.post("/invoices/quick-sale", json=payload)
    assert replay.status_code == 200, replay.text
    assert replay.json()["invoice_id"] == data["invoice_id"]
    session.expire_all()
    assert product.quantity_in_stock == 3
    assert session.query(models.Invoice).count() == 1
    assert session.query(StockMovement).count() == 1
    assert owner.wallet_balance_kobo == balance - platform_fee_kobo(200, channel="manual")


def test_stock_shortage_rolls_back_sale_wallet_and_earlier_lines(sale_context):
    client, session, owner, product = sale_context
    balance = owner.wallet_balance_kobo
    payload = sale_payload(product, quantity=3)
    payload["lines"] *= 2
    payload["amount"] = "600.00"
    result = client.post("/invoices/quick-sale", json=payload)
    assert result.status_code == 400, result.text
    assert "Insufficient stock" in result.json()["detail"]
    session.expire_all()
    assert product.quantity_in_stock == 5
    assert owner.wallet_balance_kobo == balance
    assert session.query(models.Invoice).count() == 0
    assert session.query(StockMovement).count() == 0


def test_mismatched_total_is_rejected_without_recording_a_sale(sale_context):
    client, session, _, product = sale_context
    payload = sale_payload(product)
    payload["amount"] = "1.00"
    result = client.post("/invoices/quick-sale", json=payload)
    assert result.status_code == 422, result.text
    assert session.query(models.Invoice).count() == 0


def test_same_operation_cannot_be_reused_for_another_sale(sale_context):
    client, session, _, product = sale_context
    payload = sale_payload(product)
    assert client.post("/invoices/quick-sale", json=payload).status_code == 200
    payload["payment_method"] = "transfer"
    result = client.post("/invoices/quick-sale", json=payload)
    assert result.status_code == 409, result.text
    assert session.query(models.Invoice).count() == 1


def test_replay_succeeds_after_the_last_wallet_fee_was_used(sale_context):
    client, session, owner, product = sale_context
    owner.wallet_balance_kobo = platform_fee_kobo(200, channel="manual")
    session.commit()
    payload = sale_payload(product)
    first = client.post("/invoices/quick-sale", json=payload)
    assert first.status_code == 200, first.text
    replay = client.post("/invoices/quick-sale", json=payload)
    assert replay.status_code == 200, replay.text
    assert replay.json()["invoice_id"] == first.json()["invoice_id"]
    session.expire_all()
    assert owner.wallet_balance_kobo == 0
    assert product.quantity_in_stock == 3


def test_identical_genuine_sales_with_different_operations_remain_distinct(sale_context):
    client, session, _, product = sale_context
    first = client.post("/invoices/quick-sale", json=sale_payload(product))
    second = client.post("/invoices/quick-sale", json=sale_payload(product))
    assert first.status_code == second.status_code == 200
    assert first.json()["invoice_id"] != second.json()["invoice_id"]
    session.expire_all()
    assert product.quantity_in_stock == 1
    assert session.query(StockMovement).count() == 2


@pytest.mark.parametrize("invalid", ["inactive", "missing", "foreign"])
def test_rejects_products_outside_the_active_business_catalogue(sale_context, invalid):
    client, session, owner, product = sale_context
    balance = owner.wallet_balance_kobo
    payload = sale_payload(product)
    if invalid == "inactive":
        product.is_active = False
    elif invalid == "missing":
        payload["lines"][0]["product_id"] = 99999
    else:
        other = models.User(name="Another owner", phone="+2348012345679")
        session.add(other)
        session.flush()
        product.user_id = other.id
    session.commit()
    response = client.post("/invoices/quick-sale", json=payload)
    assert response.status_code == 400, response.text
    session.expire_all()
    assert owner.wallet_balance_kobo == balance
    assert product.quantity_in_stock == 5
    assert session.query(models.Invoice).count() == 0
    assert session.query(StockMovement).count() == 0


def test_catalogue_services_do_not_require_stock_or_bank_details(sale_context):
    client, session, owner, product = sale_context
    product.track_stock = False
    product.quantity_in_stock = 0
    session.commit()
    assert owner.bank_name is None
    response = client.post("/invoices/quick-sale", json=sale_payload(product))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "paid"
    session.expire_all()
    assert product.quantity_in_stock == 0
    assert session.query(StockMovement).count() == 0
    assert session.query(models.InvoiceLine).one().product_id == product.id


def test_member_sale_charges_owner_and_tracks_the_member(sale_context):
    client, session, owner, product = sale_context
    member = models.User(name="Shop staff", phone="+2348012345679", wallet_balance_kobo=0)
    session.add(member)
    session.commit()
    app.dependency_overrides[get_current_user_id] = lambda: member.id
    before = owner.wallet_balance_kobo
    response = client.post("/invoices/quick-sale", json=sale_payload(product))
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["created_by_user_id"] == member.id
    assert data["status_updated_by_user_id"] == member.id
    session.expire_all()
    assert session.query(models.Invoice).one().issuer_id == owner.id
    assert owner.wallet_balance_kobo == before - platform_fee_kobo(200, channel="manual")
    assert member.wallet_balance_kobo == 0
    assert product.quantity_in_stock == 3


def test_receipt_failure_does_not_repeat_a_committed_sale(sale_context, monkeypatch):
    client, session, owner, product = sale_context
    monkeypatch.setattr(SalePDF, "generate_receipt_pdf", Mock(side_effect=RuntimeError("Renderer unavailable")))
    before = owner.wallet_balance_kobo
    payload = sale_payload(product)
    response = client.post("/invoices/quick-sale", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "paid"
    assert response.json()["receipt_pdf_url"] is None
    replay = client.post("/invoices/quick-sale", json=payload)
    assert replay.status_code == 200, replay.text
    assert replay.json()["invoice_id"] == response.json()["invoice_id"]
    session.expire_all()
    assert session.query(models.Invoice).count() == 1
    assert session.query(StockMovement).count() == 1
    assert product.quantity_in_stock == 3
    assert owner.wallet_balance_kobo == before - platform_fee_kobo(200, channel="manual")


def test_low_wallet_rejection_has_no_stock_or_sale_side_effects(sale_context):
    client, session, owner, product = sale_context
    owner.wallet_balance_kobo = 0
    session.commit()
    response = client.post("/invoices/quick-sale", json=sale_payload(product))
    assert response.status_code == 403, response.text
    session.expire_all()
    assert product.quantity_in_stock == 5
    assert owner.wallet_balance_kobo == 0
    assert session.query(models.Invoice).count() == 0
    assert session.query(StockMovement).count() == 0


def test_large_self_confirmed_sale_preserves_platform_review(sale_context):
    client, session, _, product = sale_context
    payload = sale_payload(product, quantity=1)
    payload["amount"] = "600000.00"
    payload["lines"][0]["unit_price"] = "600000.00"
    response = client.post("/invoices/quick-sale", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "paid"
    assert response.json()["payment_review_status"] == "pending"
    session.expire_all()
    assert product.quantity_in_stock == 4


@pytest.mark.parametrize("change", [
    {"amount": "NaN"}, {"amount": "Infinity"}, {"amount": "1.001"},
    {"lines": []}, {"operation_id": "not-a-uuid"},
])
def test_invalid_sale_values_are_explicitly_rejected(sale_context, change):
    client, session, _, product = sale_context
    payload = sale_payload(product)
    payload.update(change)
    response = client.post("/invoices/quick-sale", json=payload)
    assert response.status_code == 422, response.text
    assert session.query(models.Invoice).count() == 0
