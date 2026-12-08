from __future__ import annotations

import importlib.util
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import DefaultClause, Enum, MetaData, create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.bot import message_delivery as delivery
from app.bot import message_processing as processing
from app.core.exceptions import InvoiceBalanceExhaustedError
from app.db.base_class import Base
from app.models.models import Invoice, User
from app.models.whatsapp_models import WhatsAppConversation, WhatsAppInbound, WhatsAppOutbound
from app.services.invoice_service import InvoiceService
from app.utils.feature_gate import platform_fee_kobo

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
