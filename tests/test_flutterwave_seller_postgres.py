"""Stale concurrent requests create only one Flutterwave bank mapping."""

import importlib.util
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import create_engine, inspect, text
from test_whatsapp_postgres import postgres as postgres

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.models.models import User
from app.services.flutterwave_subaccount_service import FlutterwaveSubaccountService

pytestmark = pytest.mark.skipif(
    not os.getenv("WHATSAPP_TEST_DATABASE_URL"),
    reason="Requires dedicated PostgreSQL regression database",
)


def test_stale_parallel_requests_create_one_merchant_mapping(request, monkeypatch):
    sessions, _ = request.getfixturevalue("postgres")
    with sessions() as db:
        owner = User(name="Split Merchant", bank_name="Fixture Bank", account_number="0123456789", account_name="OWNER")
        db.add(owner)
        db.commit()
        owner_id = owner.id
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(
        "app.services.payouts.flutterwave.FlutterwavePayoutProvider._resolve_bank_code",
        lambda *a: "044",
    )
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    client.post.return_value = httpx.Response(
        200,
        request=httpx.Request("POST", "https://api.flutterwave.com/v3/subaccounts"),
        json={
            "status": "success",
            "data": {
                "subaccount_id": "RS_concurrent",
                "account_number": "0123456789",
                "account_bank": "044",
            },
        },
    )
    monkeypatch.setattr("app.services.flutterwave_subaccount_service.flutterwave_client", lambda **kw: client)
    barrier = Barrier(8)

    def run(_):
        with sessions() as db:
            user = db.get(User, owner_id)
            assert user.flutterwave_subaccount_code is None
            barrier.wait(timeout=20)
            return FlutterwaveSubaccountService(db).ensure_subaccount(user)

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(run, range(8))) == ["RS_concurrent"] * 8
    assert client.post.call_count == 1


def test_legacy_schema_upgrade_and_downgrade_preserve_provider_history():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "20261212_flutterwave_seller_splits.py"
    spec = importlib.util.spec_from_file_location("flutterwave_splits_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    schema = f"flutterwave_migration_{uuid.uuid4().hex}"
    engine = create_engine(os.environ["WHATSAPP_TEST_DATABASE_URL"])
    try:
        with engine.connect() as conn:
            try:
                conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                conn.execute(text(f'SET search_path TO "{schema}"'))
                conn.execute(text("CREATE TYPE paymentprovider AS ENUM ('PAYSTACK', 'STRIPE')"))
                conn.execute(text('CREATE TABLE "user" (id integer PRIMARY KEY)'))
                conn.execute(text('INSERT INTO "user" VALUES (1)'))
                conn.commit()
                context = MigrationContext.configure(conn)
                with context.begin_transaction(), Operations.context(context):
                    migration.upgrade()
                    columns = {c["name"] for c in inspect(conn).get_columns("user")}
                    assert "flutterwave_subaccount_bank_hash" in columns
                    assert "flutterwave_subaccount_code" in columns
                    assert conn.execute(text('SELECT flutterwave_subaccount_active FROM "user"')).scalar() is False
                    assert conn.execute(text("SELECT 'FLUTTERWAVE'::paymentprovider::text")).scalar() == "FLUTTERWAVE"
                    migration.downgrade()
                    assert {c["name"] for c in inspect(conn).get_columns("user")} == {"id"}
                    assert conn.execute(text("SELECT 'FLUTTERWAVE'::paymentprovider::text")).scalar() == "FLUTTERWAVE"
                    migration.upgrade()
            finally:
                conn.rollback()
                conn.execute(text("SET search_path TO public"))
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
                conn.commit()
    finally:
        engine.dispose()
