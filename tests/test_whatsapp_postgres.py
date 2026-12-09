from __future__ import annotations

import importlib.util
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
from sqlalchemy import DefaultClause, Enum, MetaData, create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.bot import message_delivery as delivery
from app.bot import message_processing as processing
from app.bot.nlp_service import NLPService
from app.bot.whatsapp_adapter import WhatsAppHandler
from app.bot.whatsapp_client import WhatsAppClient
from app.core.exceptions import InvoiceBalanceExhaustedError
from app.db.base_class import Base
from app.models.inventory_models import Product, StockMovement
from app.models.models import Invoice, User
from app.models.whatsapp_models import WhatsAppConversation, WhatsAppInbound, WhatsAppOutbound
from app.services.invoice_service import InvoiceService
from app.utils.feature_gate import platform_fee_kobo

REAL_SEND_TEXT = WhatsAppClient.send_text

DATABASE_URL = os.getenv("WHATSAPP_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="Requires dedicated PostgreSQL regression database")


@pytest.fixture
def postgres(monkeypatch):
    schema = f"bot_test_{uuid.uuid4().hex}"
    admin = create_engine(DATABASE_URL)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(DATABASE_URL, connect_args={"options": f"-csearch_path={schema}"})
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(processing, "SessionLocal", sessions)
    monkeypatch.setattr(delivery, "SessionLocal", sessions)
    monkeypatch.setattr(InvoiceService, "_generate_pdf", lambda *args: None)
    monkeypatch.setattr(InvoiceService, "_sync_wallet_balance", lambda *args: None)
    monkeypatch.setattr("app.workers.tasks.welcome_tasks.send_daily_professionalism_score.delay", Mock())
    try:
        metadata = MetaData()
        for table in Base.metadata.tables.values():
            table.to_metadata(metadata)
        # Legacy metadata has lowercase defaults for enums whose persisted members are uppercase.
        for table in metadata.tables.values():
            for column in table.c:
                if isinstance(column.type, Enum) and column.server_default is not None:
                    value = str(column.server_default.arg).strip("'")
                    if value not in column.type.enums and value.upper() in column.type.enums:
                        column.server_default = DefaultClause(text(f"'{value.upper()}'"))
        metadata.create_all(engine)
        yield sessions, engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def merchant(sessions, balance):
    with sessions() as db:
        user = User(
            name="Merchant",
            phone="+2348012345678",
            phone_verified=True,
            bank_name="Test Bank",
            account_number="1234567890",
            account_name="Merchant",
            wallet_balance_kobo=balance,
        )
        db.add(user)
        db.commit()
        return user.id


def create_invoice(sessions, merchant_id, source_key):
    with sessions() as db:
        return (
            InvoiceService(db, Mock())
            .create_invoice(
                merchant_id,
                {
                    "customer_name": "Joy",
                    "amount": 6000,
                    "source_message_key": source_key,
                    "channel": "whatsapp",
                    "lines": [{"description": "Shirts", "quantity": 1, "unit_price": 6000}],
                },
            )
            .id
        )


def test_postgres_concurrent_replay_with_last_wallet_fee(postgres):
    sessions, _ = postgres
    merchant_id = merchant(sessions, platform_fee_kobo(6000, channel="manual"))
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(lambda _: create_invoice(sessions, merchant_id, "same-operation"), range(8)))
    assert len(set(ids)) == 1
    with sessions() as db:
        assert db.query(Invoice).count() == 1
        assert db.get(User, merchant_id).wallet_balance_kobo == 0


def test_postgres_distinct_concurrent_sales_cannot_overdraw(postgres):
    sessions, _ = postgres
    merchant_id = merchant(sessions, platform_fee_kobo(6000, channel="manual"))

    def attempt(number):
        try:
            return create_invoice(sessions, merchant_id, f"operation-{number}")
        except InvoiceBalanceExhaustedError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))
    assert sum(result is not None for result in results) == 1
    with sessions() as db:
        assert db.query(Invoice).count() == 1
        assert db.get(User, merchant_id).wallet_balance_kobo == 0


@pytest.mark.parametrize("same_operation", [True, False])
def test_postgres_paid_sales_serialize_stock_and_idempotent_wallet_charges(postgres, monkeypatch, same_operation):
    sessions, _ = postgres
    fee = platform_fee_kobo(6000, channel="manual")
    owner_id = merchant(sessions, fee if same_operation else fee * 8)
    with sessions() as db:
        product = Product(
            user_id=owner_id, sku="STOCK-SALE", name="Stock sale",
            selling_price=Decimal("3000"), quantity_in_stock=5, track_stock=True,
        )
        db.add(product)
        db.commit()
        product_id = product.id
    monkeypatch.setattr(InvoiceService, "_complete_paid_invoice", Mock())
    barrier = Barrier(8)

    def attempt(number):
        barrier.wait(timeout=20)
        with sessions() as db:
            try:
                invoice = InvoiceService(db, Mock()).create_invoice(
                    owner_id,
                    {
                        "source_message_key": f"quick-sale:{0 if same_operation else number}",
                        "channel": "quick_sale", "payment_method": "cash",
                        "customer_name": "Walk-in Customer", "amount": 6000, "currency": "NGN",
                        "lines": [{"product_id": product_id, "description": "Stock sale",
                                   "quantity": 2, "unit_price": 3000}],
                    },
                    settle_paid=True,
                )
                return invoice.id
            except ValueError as exc:
                assert "Insufficient stock" in str(exc)
                return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))
    with sessions() as db:
        count = 1 if same_operation else 2
        assert len({result for result in results if result is not None}) == count
        assert sum(result is not None for result in results) == (8 if same_operation else 2)
        assert db.query(Invoice).filter_by(status="paid").count() == count
        assert db.query(StockMovement).count() == count
        assert db.get(Product, product_id).quantity_in_stock == 5 - count * 2
        assert db.get(User, owner_id).wallet_balance_kobo == (0 if same_operation else fee * 6)


def test_postgres_parallel_callbacks_and_claims_are_unique(postgres):
    sessions, _ = postgres
    payload = {"from": "+2348012345678", "message_id": "wamid.same", "text": "Hello", "type": "text"}
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: processing.accept_payload(payload), range(8)))
    assert len({result[0] for result in results}) == 1
    key = results[0][0]
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: processing.claim_message(key), range(8)))
    assert sum(claim is not None for claim in claims) == 1
    with sessions() as db:
        assert db.query(WhatsAppInbound).count() == 1
        assert db.get(WhatsAppInbound, key).attempts == 1


@pytest.mark.parametrize("reply,amount", [("clarify_total", "6000"), ("clarify_each", "24000")])
async def test_postgres_serialized_clarification_through_handler(postgres, monkeypatch, reply, amount):
    from app.models.support_models import SupportTicket

    sessions, _ = postgres
    merchant_id = merchant(sessions, 1_000_000)
    monkeypatch.setattr(WhatsAppClient, "send_text", REAL_SEND_TEXT)
    monkeypatch.setattr(WhatsAppClient, "mark_read", Mock())
    with sessions() as db:
        initial = {
            "from": "+2348012345678",
            "message_id": "wamid.clarification",
            "type": "text",
            "text": "Invoice Mr Tonye 08012345678, 6000 shirts4",
        }
        key = processing.accept_payload(initial)[0]
        with delivery.message_context(key):
            await WhatsAppHandler(WhatsAppClient("test-key"), NLPService(), db).handle_incoming(initial)
        assert db.query(Invoice).count() == 0
        prompt = db.query(WhatsAppOutbound).one().payload["interactive"]
        button_id = next(
            button["reply"]["id"]
            for button in prompt["action"]["buttons"]
            if button["reply"]["id"].endswith("_" + reply.removeprefix("clarify_"))
        )
    with sessions() as db:
        response = {
            "from": initial["from"],
            "message_id": "wamid.choice",
            "type": "interactive",
            "button_id": button_id,
        }
        key = processing.accept_payload(response)[0]
        with delivery.message_context(key):
            await WhatsAppHandler(WhatsAppClient("test-key"), NLPService(), db).handle_incoming(response)
        assert db.query(SupportTicket).count() == 0
        invoice = db.query(Invoice).one()
        assert invoice.amount == Decimal(amount)
        assert invoice.lines[0].quantity == 4
        assert db.get(User, merchant_id).wallet_balance_kobo == 1_000_000 - platform_fee_kobo(amount, channel="manual")


def test_postgres_migration_preserves_existing_invoice_and_reverses(postgres):
    sessions, engine = postgres
    merchant_id = merchant(sessions, 1_000_000)
    invoice_id = create_invoice(sessions, merchant_id, "existing-before-migration")
    path = Path(__file__).parents[1] / "alembic" / "versions" / "20261208_whatsapp_reliability.py"
    spec = importlib.util.spec_from_file_location("whatsapp_reliability_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn:
        WhatsAppOutbound.__table__.drop(conn)
        WhatsAppConversation.__table__.drop(conn)
        WhatsAppInbound.__table__.drop(conn)
        conn.execute(text("ALTER TABLE invoice DROP COLUMN source_message_key"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            assert "source_message_key" in {column["name"] for column in inspect(conn).get_columns("invoice")}
            assert "whatsapp_outbound" in inspect(conn).get_table_names()
            module.downgrade()
            assert "source_message_key" not in {column["name"] for column in inspect(conn).get_columns("invoice")}
            module.upgrade()
    with sessions() as db:
        assert db.query(Invoice).one().id == invoice_id
        assert db.query(Invoice).one().source_message_key is None


def test_postgres_web_invoice_dispatch_is_atomic_under_concurrent_replay(postgres):
    sessions, _ = postgres
    merchant_id = merchant(sessions, platform_fee_kobo(6000, channel="manual"))

    def create_web_invoice(_):
        with sessions() as db:
            return (
                InvoiceService(db, Mock())
                .create_invoice(
                    merchant_id,
                    {
                        "customer_name": "Web buyer",
                        "customer_phone": "+2348111000002",
                        "amount": 6000,
                        "source_message_key": "web-retry",
                        "queue_whatsapp_delivery": True,
                        "lines": [{"description": "Shirts", "quantity": 1, "unit_price": 6000}],
                    },
                )
                .id
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(create_web_invoice, range(8)))
    assert len(set(ids)) == 1
    with sessions() as db:
        assert db.query(Invoice).count() == 1
        job = db.query(WhatsAppOutbound).one()
        assert job.invoice_id == ids[0]
        assert job.inbound_key is None
        assert job.purpose == "invoice.dispatch"
        assert db.get(User, merchant_id).wallet_balance_kobo == 0


def test_postgres_delivery_migration_preserves_legacy_rows_and_guards_downgrade(postgres):
    sessions, engine = postgres
    merchant_id = merchant(sessions, 1_000_000)
    invoice_id = create_invoice(sessions, merchant_id, "legacy-invoice")
    with sessions() as db:
        db.add(WhatsAppInbound(key="legacy", sender="2348111000001", business_id="test", payload={}))
        db.flush()
        db.add(
            WhatsAppOutbound(
                key="legacy-reply",
                inbound_key="legacy",
                purpose="reply",
                payload={"to": "2348111000001"},
                state="sent",
            )
        )
        db.commit()
    path = Path(__file__).parents[1] / "alembic" / "versions" / "20261208_invoice_delivery.py"
    spec = importlib.util.spec_from_file_location("invoice_delivery_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE whatsapp_outbound DROP COLUMN invoice_id"))
        conn.execute(text("ALTER TABLE whatsapp_outbound DROP COLUMN status_at"))
        conn.execute(text("ALTER TABLE whatsapp_outbound ALTER COLUMN inbound_key SET NOT NULL"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            columns = {column["name"]: column for column in inspect(conn).get_columns("whatsapp_outbound")}
            assert columns["inbound_key"]["nullable"] is True
            assert "invoice_id" in columns and "status_at" in columns
            conn.execute(
                WhatsAppOutbound.__table__.insert().values(
                    key="web-dispatch",
                    invoice_id=invoice_id,
                    inbound_key=None,
                    purpose="invoice.dispatch",
                    payload={"to": "2348111000002"},
                )
            )
            with pytest.raises(RuntimeError, match="Archive standalone"):
                module.downgrade()
            assert conn.execute(text("SELECT count(*) FROM whatsapp_outbound")).scalar() == 2
            conn.execute(text("DELETE FROM whatsapp_outbound WHERE key = 'web-dispatch'"))
            module.downgrade()
            assert "invoice_id" not in {column["name"] for column in inspect(conn).get_columns("whatsapp_outbound")}
            assert conn.execute(text("SELECT key FROM whatsapp_outbound")).scalar() == "legacy-reply"
            module.upgrade()
    with sessions() as db:
        assert db.query(Invoice).one().id == invoice_id
        assert db.query(WhatsAppOutbound).one().inbound_key == "legacy"


def test_postgres_concurrent_receipts_cannot_regress_read_status(postgres):
    sessions, engine = postgres
    with sessions() as db:
        db.add(
            WhatsAppOutbound(
                key="receipt-race",
                purpose="invoice.customer",
                payload={"to": "2348111000002"},
                provider_id="wamid.race",
                state="sent",
            )
        )
        db.commit()

    def wait_for_blocked_callbacks(expected):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with engine.connect() as observer:
                waiting = observer.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                        "AND wait_event_type='Lock' AND query LIKE '%whatsapp_outbound%'"
                    )
                ).scalar_one()
            if waiting >= expected:
                return
            time.sleep(0.01)
        pytest.fail("Receipt callbacks did not reach the controlled database lock")

    with engine.connect() as gate:
        transaction = gate.begin()
        gate.execute(text("SELECT key FROM whatsapp_outbound WHERE key='receipt-race' FOR UPDATE"))
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            first = pool.submit(delivery.reconcile_receipt, {"id": "wamid.race", "status": "read"})
            wait_for_blocked_callbacks(1)
            second = pool.submit(delivery.reconcile_receipt, {"id": "wamid.race", "status": "delivered"})
            wait_for_blocked_callbacks(2)
            transaction.commit()
            first.result(timeout=5)
            second.result(timeout=5)
        finally:
            if transaction.is_active:
                transaction.rollback()
            pool.shutdown(wait=True)
    with sessions() as db:
        assert db.get(WhatsAppOutbound, "receipt-race").state == "read"
