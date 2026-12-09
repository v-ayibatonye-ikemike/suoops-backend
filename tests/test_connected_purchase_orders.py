from decimal import Decimal
from unittest.mock import Mock

import pytest

from app.db.session import SessionLocal
from app.models.inventory_models import Product, PurchaseOrderStatus, StockMovement
from app.models.models import User
from app.services.inventory import InventoryService
from app.services.inventory.stock_service import StockMovementService


@pytest.fixture
def purchasing(monkeypatch):
    with SessionLocal() as db:
        owner = User(name="Shop", phone="+2348012345678", wallet_balance_kobo=0)
        db.add(owner)
        db.flush()
        products = [
            Product(user_id=owner.id, sku=f"P-{index}", name=f"Item {index}",
                    selling_price=Decimal("25"), cost_price=Decimal("10"),
                    quantity_in_stock=0, reorder_quantity=2, track_stock=True)
            for index in range(2)
        ]
        db.add_all(products)
        db.commit()
        service = InventoryService(db, owner.id)
        monkeypatch.setattr(StockMovementService, "_maybe_notify_restock", Mock())
        yield db, service, products


def test_receiving_is_atomic_when_a_later_product_fails(purchasing, monkeypatch):
    db, service, products = purchasing
    order = service._purchase_orders.generate_draft([product.id for product in products])
    original = service._stock.record_purchase

    def receive_line(*args, **kwargs):
        if kwargs["product_id"] == products[1].id:
            raise ValueError("Receiving failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(service._stock, "record_purchase", receive_line)
    with pytest.raises(ValueError, match="Receiving failed"):
        service._purchase_orders.receive(order.id)
    db.expire_all()
    assert [product.quantity_in_stock for product in products] == [0, 0]
    assert db.query(StockMovement).count() == 0
    assert order.status == PurchaseOrderStatus.DRAFT
    assert [line.quantity_received for line in order.lines] == [0, 0]


def test_received_order_retry_does_not_add_stock_twice(purchasing):
    db, service, products = purchasing
    order = service._purchase_orders.generate_draft([products[0].id])
    service._purchase_orders.receive(order.id)
    service._purchase_orders.receive(order.id)
    db.expire_all()
    assert products[0].quantity_in_stock == 2
    assert db.query(StockMovement).count() == 1
    assert db.query(StockMovement).one().reference_type == "purchase_order"


@pytest.fixture
def purchasing_client(purchasing, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api.dependencies import get_data_owner_id
    from app.api.main import app
    from app.api.routes_auth import get_current_user_id
    from app.db.session import get_db
    from app.services.invoice_service import InvoiceService

    db, service, products = purchasing
    old = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user_id] = lambda: service._user_id
    app.dependency_overrides[get_data_owner_id] = lambda: service._user_id
    monkeypatch.setattr(InvoiceService, "_generate_pdf", lambda *args: None)
    try:
        yield TestClient(app), db, service, products
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(old)


def test_existing_suppliers_orders_stock_and_expenses_are_connected(purchasing_client):
    from app.models.models import Invoice

    client, db, service, products = purchasing_client
    supplier = client.post("/inventory/suppliers", json={"name": "Wholesaler", "phone": "+2348011111111"})
    assert supplier.status_code == 201, supplier.text
    created = client.post("/inventory/purchase-orders", json={
        "product_ids": [products[0].id], "quantities": {str(products[0].id): 3},
    })
    assert created.status_code == 201, created.text
    order_id = created.json()["id"]
    assigned = client.patch(f"/inventory/purchase-orders/{order_id}", json={"supplier_id": supplier.json()["id"]})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["supplier_name"] == "Wholesaler"
    received = client.post(f"/inventory/purchase-orders/{order_id}/receive")
    assert received.status_code == 200, received.text
    assert received.json()["lines"][0]["quantity_received"] == 3
    assert client.post(f"/inventory/purchase-orders/{order_id}/receive").status_code == 200
    assert db.query(Invoice).filter_by(invoice_type="expense").count() == 0
    assert db.query(StockMovement).one().supplier_id == supplier.json()["id"]
    assert db.query(StockMovement).one().reference_id == created.json()["order_number"]
    payment = {
        "amount": "30.00", "expense_date": "2026-12-09", "category": "supplies",
        "description": f"Stock purchase {created.json()['order_number']}", "merchant": "Wholesaler",
    }
    expense = client.post(f"/inventory/purchase-orders/{order_id}/expense", json=payment)
    assert expense.status_code == 201, expense.text
    retry = client.post(f"/inventory/purchase-orders/{order_id}/expense", json=payment)
    assert retry.status_code == 201, retry.text
    assert retry.json()["id"] == expense.json()["id"]
    assert db.query(Invoice).filter_by(invoice_type="expense").count() == 1
    assert client.get("/inventory/purchase-orders").json()["orders"][0]["expense_id"] == expense.json()["id"]
    stats = client.get("/expenses/stats/overview?period_type=month&year=2026&month=12")
    assert stats.status_code == 200, stats.text
    assert stats.json()["total_expenses"] == 30
    db.expire_all()
    assert products[0].quantity_in_stock == 3
    assert db.query(StockMovement).count() == 1
    assert db.get(User, service._user_id).wallet_balance_kobo == 0
    payment["amount"] = "31.00"
    assert client.post(f"/inventory/purchase-orders/{order_id}/expense", json=payment).status_code == 409


def test_draft_purchase_does_not_create_spending_or_receive_cancelled_goods(purchasing_client):
    from app.models.models import Invoice

    client, db, _, products = purchasing_client
    order = client.post("/inventory/purchase-orders", json={"product_ids": [products[0].id]}).json()
    payload = {"amount": 20, "expense_date": "2026-12-09", "category": "supplies"}
    assert client.post(f"/inventory/purchase-orders/{order['id']}/expense", json=payload).status_code == 400
    assert client.post(f"/inventory/purchase-orders/{order['id']}/cancel").status_code == 200
    assert client.post(f"/inventory/purchase-orders/{order['id']}/receive").status_code == 400
    assert db.query(StockMovement).count() == db.query(Invoice).count() == 0


def test_foreign_catalogue_and_supplier_ids_are_rejected(purchasing_client):
    from app.models.inventory_models import Supplier

    client, db, _, products = purchasing_client
    other = User(name="Another business", phone="+2348012345679")
    db.add(other)
    db.flush()
    foreign = Supplier(user_id=other.id, name="Private supplier")
    db.add(foreign)
    db.commit()
    order = client.post("/inventory/purchase-orders", json={"product_ids": [products[0].id]}).json()
    response = client.patch(f"/inventory/purchase-orders/{order['id']}", json={"supplier_id": foreign.id})
    assert response.status_code == 400, response.text
    products[1].user_id = other.id
    db.commit()
    assert client.post("/inventory/purchase-orders", json={"product_ids": [products[1].id]}).status_code == 400


def test_link_existing_expense_preserves_original_record_and_prevents_duplicate_spending(purchasing_client):
    from app.models.models import Invoice

    client, db, _, products = purchasing_client
    order = client.post("/inventory/purchase-orders", json={"product_ids": [products[0].id]}).json()
    assert client.post(f"/inventory/purchase-orders/{order['id']}/receive").status_code == 200
    data = {"amount": 20, "expense_date": "2026-12-09", "category": "supplies", "description": "Already paid"}
    saved = client.post("/expenses/", json=data)
    assert saved.status_code == 201, saved.text
    invoice = db.get(Invoice, saved.json()["id"])
    invoice.source_message_key = "whatsapp:original-expense"
    db.commit()
    result = client.post(f"/inventory/purchase-orders/{order['id']}/expense/link", json={"expense_id": invoice.id})
    assert result.status_code == 200, result.text
    assert result.json()["expense_id"] == invoice.id
    assert client.post(f"/inventory/purchase-orders/{order['id']}/expense/link",
                       json={"expense_id": invoice.id}).status_code == 200
    assert db.query(Invoice).count() == 1
    assert invoice.source_message_key == "whatsapp:original-expense"
    assert client.post(f"/inventory/purchase-orders/{order['id']}/expense", json=data).status_code == 409
    assert client.delete(f"/expenses/{invoice.id}").status_code == 204
    db.expire_all()
    assert client.get("/inventory/purchase-orders").json()["orders"][0]["expense_id"] is None
    assert products[0].quantity_in_stock == 2


def test_link_rejects_foreign_revenue_and_already_linked_expenses(purchasing_client):
    from app.models.models import Invoice

    client, db, service, products = purchasing_client
    orders = [service.generate_draft_purchase_order([product.id]) for product in products]
    for order in orders:
        service.receive_purchase_order(order.id)
    data = {"amount": 20, "expense_date": "2026-12-09", "category": "supplies"}
    expense_id = client.post("/expenses/", json=data).json()["id"]
    link = f"/inventory/purchase-orders/{orders[0].id}/expense/link"
    invoice = db.get(Invoice, expense_id)
    invoice.invoice_type = "revenue"
    db.commit()
    assert client.post(link, json={"expense_id": expense_id}).status_code == 404
    invoice.invoice_type = "expense"
    other = User(name="Other", phone="+2348012345690")
    db.add(other)
    db.flush()
    invoice.issuer_id = other.id
    db.commit()
    assert client.post(link, json={"expense_id": expense_id}).status_code == 404
    invoice.issuer_id = service._user_id
    db.commit()
    assert client.post(link, json={"expense_id": expense_id}).status_code == 200
    assert client.post(f"/inventory/purchase-orders/{orders[1].id}/expense/link",
                       json={"expense_id": expense_id}).status_code == 409
    assert db.query(Invoice).count() == 1


def test_members_read_owner_orders_but_cannot_receive_link_or_modify_them(purchasing_client):
    from app.api.main import app
    from app.api.routes_auth import get_current_user_id
    from app.models.team_models import Team, TeamMember

    client, db, service, products = purchasing_client
    order = service.generate_draft_purchase_order([products[0].id])
    member = User(name="Member", phone="+2348012345691")
    team = Team(name="Shop team", admin_user_id=service._user_id)
    db.add_all([member, team])
    db.flush()
    db.add(TeamMember(user_id=member.id, team_id=team.id))
    db.commit()
    app.dependency_overrides[get_current_user_id] = lambda: member.id
    assert client.get("/inventory/purchase-orders").json()["orders"][0]["id"] == order.id
    assert client.post("/inventory/purchase-orders", json={"product_ids": [products[0].id]}).status_code == 403
    assert client.patch(f"/inventory/purchase-orders/{order.id}", json={"supplier_id": None}).status_code == 403
    for action, data in [
        ("receive", None), ("cancel", None), ("expense/link", {"expense_id": 1}),
        ("expense", {"amount": 20, "expense_date": "2026-12-09", "category": "supplies"}),
    ]:
        assert client.post(f"/inventory/purchase-orders/{order.id}/{action}", json=data).status_code == 403
