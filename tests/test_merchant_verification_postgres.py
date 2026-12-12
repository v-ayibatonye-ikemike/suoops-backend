import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import test_whatsapp_postgres as postgres_cases
from sqlalchemy import inspect
from test_whatsapp_postgres import merchant as make_merchant

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.models.models import MerchantVerification, User
from app.models.tax_models import TaxProfile
from app.services.merchant_payment_policy import payout_fingerprint
from app.services.merchant_verification import apply_snapshot, start_verification
from app.services.ninja_identity import HostedLink, VerificationError
from tests import test_merchant_verification as verification_cases
from tests.test_merchant_verification import snapshot

flow = verification_cases.flow
postgres = postgres_cases.postgres

pytestmark = pytest.mark.skipif(
    not os.getenv("WHATSAPP_TEST_DATABASE_URL"), reason="Requires dedicated PostgreSQL regression database",
)


def prepare(postgres, monkeypatch, flow):
    sessions, engine = postgres
    owner = make_merchant(sessions, 30000)
    with sessions() as db:
        user = db.get(User, owner)
        user.name = "Owner Person"
        user.business_name = "Merchant"
        db.add(TaxProfile(
            user_id=owner, rc_number="RC1234567", cac_verified=True,
            cac_registered_name="Merchant", cac_verified_at=datetime.now(timezone.utc),
        ))
        db.commit()
        fingerprint = payout_fingerprint(db.get(User, owner))
    for key, value in {
        "NINJA_ENABLED": True, "NINJA_API_KEY": "sk_fixture", "NINJA_FLOW_ID": flow.id,
        "NINJA_WEBHOOK_SECRET": "fixture-signing-value-at-least-thirty-two-characters",
        "NINJA_IDENTITY_FEE_KOBO": 30000,
    }.items():
        monkeypatch.setattr(settings, key, value)
    gateway = Mock()
    gateway.validate_flow.return_value = flow
    gateway.create_link.return_value = HostedLink(
        id="vs_pgfixture", url="https://www.ninja.ng/kyc/?t=fixture", sandbox=False,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    return SimpleNamespace(
        sessions=sessions, engine=engine, owner=owner, fingerprint=fingerprint,
        gateway=gateway, reference=str(uuid4()),
    )


def begin(db, context, reference=None):
    return start_verification(
        db, context.owner, first_name="Owner", last_name="Person", reference=reference or context.reference,
        consent=True, expected_fee_kobo=30000, verified_payout_fingerprint=context.fingerprint,
        client=context.gateway,
    )


@pytest.mark.parametrize("same_reference", [False, True])
def test_concurrent_starts_reserve_once(postgres, monkeypatch, flow, same_reference):
    context = prepare(postgres, monkeypatch, flow)
    barrier = Barrier(8)

    def run(_):
        with context.sessions() as db:
            assert db.get(User, context.owner).wallet_balance_kobo == 30000
            barrier.wait(timeout=20)
            try:
                return begin(db, context, None if same_reference else str(uuid4())).id
            except VerificationError:
                return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(run, range(8)))
    assert len({identity for identity in ids if identity is not None}) == 1
    assert context.gateway.create_link.call_count == 1
    with context.sessions() as db:
        assert db.query(MerchantVerification).count() == 1
        assert db.get(User, context.owner).wallet_balance_kobo == 0
        assert db.query(MerchantVerification).one().fee_reserved_kobo == 30000


def test_duplicate_callbacks_consume_one_reservation(postgres, monkeypatch, flow):
    context = prepare(postgres, monkeypatch, flow)
    with context.sessions() as db:
        attempt = begin(db, context)
        identity = attempt.id
        proof = snapshot(attempt)
    barrier = Barrier(8)

    def run(_):
        with context.sessions() as db:
            assert db.get(MerchantVerification, identity).fee_reserved_kobo == 30000
            barrier.wait(timeout=20)
            apply_snapshot(db, identity, proof, flow)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(run, range(8)))
    with context.sessions() as db:
        attempt = db.get(MerchantVerification, identity)
        assert attempt.fee_charged_kobo == 30000
        assert attempt.fee_reserved_kobo == 0
        assert db.get(User, context.owner).wallet_balance_kobo == 0
        assert attempt.status == "review"


def test_cancel_submit_race_never_refunds_and_approves_a_free_check(postgres, monkeypatch, flow):
    context = prepare(postgres, monkeypatch, flow)
    now = datetime.now(timezone.utc)
    with context.sessions() as db:
        attempt = begin(db, context)
        identity = attempt.id
        cancelled = snapshot(
            attempt, status="cancelled", outcome=None, fields=[], face_score=None, liveness_score=None, updated_at=now,
        )
        submitted = snapshot(attempt, updated_at=now + timedelta(seconds=1))
    barrier = Barrier(2)

    def run(proof):
        with context.sessions() as db:
            barrier.wait(timeout=20)
            try:
                apply_snapshot(db, identity, proof, flow)
            except VerificationError as exc:
                assert "Support must reconcile" in str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run, [cancelled, submitted]))
    with context.sessions() as db:
        attempt = db.get(MerchantVerification, identity)
        assert db.get(User, context.owner).wallet_balance_kobo + attempt.fee_charged_kobo == 30000
        assert attempt.fee_reserved_kobo == 0
        assert attempt.status == "review"
        assert attempt.fee_charged_kobo or attempt.identity_verified_at is None


def test_additive_identity_migration_up_and_down(postgres):
    _, engine = postgres
    path = Path(__file__).parents[1] / "alembic/versions/20261212_merchant_verification.py"
    spec = importlib.util.spec_from_file_location("merchant_identity_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as connection:
        MerchantVerification.__table__.drop(connection)
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
            assert "merchant_verifications" in inspect(connection).get_table_names()
            module.downgrade()
            assert "merchant_verifications" not in inspect(connection).get_table_names()
