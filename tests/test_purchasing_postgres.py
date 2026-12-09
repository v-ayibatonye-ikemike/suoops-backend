import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
from sqlalchemy import inspect, text
from test_whatsapp_postgres import merchant
from test_whatsapp_postgres import postgres as postgres

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.inventory_models import Product, PurchaseOrder, PurchaseOrderStatus, StockMovement, Supplier
from app.models.inventory_schemas import SupplierCreate
from app.models.models import Invoice, User
from app.services.expense_service import record_expense_invoice
from app.services.inventory import InventoryService
from app.services.inventory.stock_service import StockMovementService

pytestmark = pytest.mark.skipif(
    not os.getenv("WHATSAPP_TEST_DATABASE_URL"), reason="Requires dedicated PostgreSQL regression database",
)


def test_parallel_receiving_adds_each_product_once(request, monkeypatch):
    sessions, _ = request.getfixturevalue("postgres")
    owner = merchant(sessions, 0)
    monkeypatch.setattr(StockMovementService, "_maybe_notify_restock", Mock())
    with sessions() as db:
        products = [Product(
            user_id=owner, sku=f"PG-{index}", name=f"Item {index}",
            selling_price=Decimal(25), cost_price=Decimal(10),
            quantity_in_stock=0, reorder_quantity=2, track_stock=True,
        ) for index in range(2)]
        db.add_all(products)
        db.commit()
        order = InventoryService(db, owner).generate_draft_purchase_order([product.id for product in products])
        order_id = order.id
    barrier = Barrier(8)

    def receive(_):
        barrier.wait(timeout=20)
        with sessions() as db:
            return InventoryService(db, owner).receive_purchase_order(order_id).id

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(receive, range(8)))
    assert set(results) == {order_id}
    with sessions() as db:
        assert db.query(StockMovement).count() == 2
        assert [p.quantity_in_stock for p in db.query(Product).order_by(Product.id)] == [2, 2]
        assert all(line.quantity_received == 2 for line in db.get(PurchaseOrder, order_id).lines)


def test_purchase_expense_migration_preserves_existing_orders(request):
    sessions, engine = request.getfixturevalue("postgres")
    owner = merchant(sessions, 0)
    with sessions() as db:
        order = PurchaseOrder(user_id=owner, order_number="PO-EXISTING")
        db.add(order)
        db.commit()
        order_id = order.id
    path = Path(__file__).parents[1] / "alembic/versions/20261209_purchase_expense_link.py"
    spec = importlib.util.spec_from_file_location("purchase_expense_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE purchase_order DROP COLUMN expense_invoice_id CASCADE"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        constraints = inspect(conn).get_foreign_keys("purchase_order")
        assert any(
            fk["constrained_columns"] == ["expense_invoice_id"]
            and fk["referred_table"] == "invoice" and fk["options"].get("ondelete") == "SET NULL"
            for fk in constraints
        )
        assert any(
            constraint["column_names"] == ["expense_invoice_id"]
            for constraint in inspect(conn).get_unique_constraints("purchase_order")
        )
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
            migration.upgrade()
    with sessions() as db:
        assert db.get(PurchaseOrder, order_id).expense_invoice_id is None


def test_parallel_purchase_expense_retries_save_one_linked_financial_record(request):
    sessions, _ = request.getfixturevalue("postgres")
    owner = merchant(sessions, 0)
    with sessions() as db:
        order = PurchaseOrder(user_id=owner, order_number="PO-PAID", status=PurchaseOrderStatus.RECEIVED)
        db.add(order)
        db.commit()
        order_id = order.id
    barrier = Barrier(8)

    def save(_):
        barrier.wait(timeout=20)
        with sessions() as db:
            return record_expense_invoice(
                db, user_id=owner, amount=20, category="supplies",
                source_message_key=f"po-expense:{order_id}", purchase_order_id=order_id,
            ).id

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(save, range(8)))
    assert len(set(ids)) == 1
    with sessions() as db:
        assert db.query(Invoice).count() == 1
        assert db.get(PurchaseOrder, order_id).expense_invoice_id == ids[0]
        assert db.get(User, owner).wallet_balance_kobo == 0
        db.delete(db.get(Invoice, ids[0]))
        db.commit()
        db.expire_all()
        assert db.get(PurchaseOrder, order_id).expense_invoice_id is None


def test_stale_order_cannot_overwrite_an_expense_link_from_another_transaction(request):
    sessions, _ = request.getfixturevalue("postgres")
    owner = merchant(sessions, 0)
    with sessions() as db:
        order = PurchaseOrder(user_id=owner, order_number="PO-LINKED", status=PurchaseOrderStatus.RECEIVED)
        db.add(order)
        db.commit()
        order_id = order.id
    with sessions() as stale:
        original = stale.get(PurchaseOrder, order_id)
        assert original.expense_invoice_id is None
        with sessions() as writer:
            existing = record_expense_invoice(writer, user_id=owner, amount=20, category="supplies")
            writer.get(PurchaseOrder, order_id).expense_invoice_id = existing.id
            writer.commit()
            expense_id = existing.id
        with pytest.raises(ValueError, match="without a linked expense"):
            record_expense_invoice(
                stale, user_id=owner, amount=20, category="supplies",
                source_message_key=f"po-expense:{order_id}", purchase_order_id=order_id,
            )
    with sessions() as db:
        assert db.query(Invoice).count() == 1
        assert db.get(PurchaseOrder, order_id).expense_invoice_id == expense_id


@pytest.mark.parametrize("kind", ["purchase", "supplier"])
def test_concurrent_bot_confirmations_create_one_record(request, kind):
    sessions, _ = request.getfixturevalue("postgres")
    owner = merchant(sessions, 0)
    with sessions() as db:
        product = Product(
            user_id=owner, name="Soap", sku="SOAP", selling_price=2500, cost_price=1000,
            quantity_in_stock=0, reorder_quantity=2, track_stock=True,
        )
        db.add(product)
        db.commit()
        product_id = product.id
    barrier = Barrier(8)

    def save(_):
        barrier.wait(timeout=20)
        with sessions() as db:
            service = InventoryService(db, owner)
            if kind == "supplier":
                return service.create_supplier(
                    SupplierCreate(name="Wholesaler"), source_message_key="bot-action:same-confirmation",
                ).id
            return service.generate_draft_purchase_order(
                [product_id], quantities={product_id: 3}, source_message_key="bot-action:same-confirmation",
            ).id

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(save, range(8)))
    assert len(set(ids)) == 1
    with sessions() as db:
        assert db.query(Supplier if kind == "supplier" else PurchaseOrder).count() == 1
        assert db.query(StockMovement).count() == db.query(Invoice).count() == 0
        service = InventoryService(db, owner)
        if kind == "supplier":
            another = service.create_supplier(
                SupplierCreate(name="Wholesaler"), source_message_key="bot-action:another-confirmation",
            )
        else:
            assert db.query(PurchaseOrder).one().lines[0].quantity == 3
            another = service.generate_draft_purchase_order(
                [product_id], quantities={product_id: 3}, source_message_key="bot-action:another-confirmation",
            )
        assert another.id not in ids


def test_bot_idempotency_migration_preserves_rows_and_has_owner_scoped_unique_keys(request):
    sessions, engine = request.getfixturevalue("postgres")
    owner = merchant(sessions, 0)
    with sessions() as db:
        db.add_all([
            Supplier(user_id=owner, name="Existing supplier"),
            PurchaseOrder(user_id=owner, order_number="PO-EXISTING"),
        ])
        db.commit()
    path = Path(__file__).parents[1] / "alembic/versions/20261209_bot_workflow_keys.py"
    spec = importlib.util.spec_from_file_location("bot_keys_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as conn:
        for table in ("supplier", "purchase_order"):
            conn.execute(text(f"ALTER TABLE {table} DROP COLUMN source_message_key CASCADE"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        for table in ("supplier", "purchase_order"):
            assert any(
                constraint["column_names"] == ["user_id", "source_message_key"]
                for constraint in inspect(conn).get_unique_constraints(table)
            )
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
            migration.upgrade()
    with sessions() as db:
        assert db.query(Supplier).one().source_message_key is None
        assert db.query(PurchaseOrder).one().source_message_key is None
