"""Real row-lock regressions using the existing isolated PostgreSQL fixture."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_whatsapp_postgres import merchant
from test_whatsapp_postgres import postgres as postgres

from app.core.config import settings
from app.core.exceptions import LookupBalanceExhaustedError
from app.models.models import User
from app.models.tax_models import TaxProfile
from app.services import youverify_service as service

pytestmark = pytest.mark.skipif(
    not os.getenv("WHATSAPP_TEST_DATABASE_URL"),
    reason="Requires dedicated PostgreSQL regression database",
)
TIN = "1234567890123"
FEE = 1200


def prepare(request, monkeypatch, balance):
    sessions, _ = request.getfixturevalue("postgres")
    owner = merchant(sessions, balance)
    with sessions() as db:
        db.add(TaxProfile(user_id=owner, tin=TIN))
        db.commit()
    monkeypatch.setattr(settings, "YOUVERIFY_ENABLED", True)
    monkeypatch.setattr(settings, "YOUVERIFY_API_KEY", "fixture-key")
    monkeypatch.setattr(settings, "YOUVERIFY_TIN_COST_KOBO", FEE)
    monkeypatch.setattr(settings, "YOUVERIFY_CAC_COST_KOBO", FEE)
    calls = []

    class Client(service.YouverifyClient):
        def _lookup(self, kind, identifier):
            calls.append(kind)
            return service._RegistryData(id="fixture-reference", status="found", name="Test Business")

    return sessions, owner, Client(), calls


@pytest.mark.parametrize("kind", ["tin", "cac"])
def test_parallel_replay_performs_one_lookup_and_debit(request, monkeypatch, kind):
    sessions, owner, provider, calls = prepare(request, monkeypatch, FEE)
    barrier = Barrier(8)

    def run(_):
        with sessions() as db:
            loaded_user = db.get(User, owner)
            loaded_profile = db.query(TaxProfile).one()
            assert loaded_user.wallet_balance_kobo == FEE
            assert not loaded_profile.tin_verified and not loaded_profile.cac_verified
            barrier.wait(timeout=20)
            verify = service.verify_business_tin if kind == "tin" else service.verify_business_cac
            return verify(
                db, owner, TIN if kind == "tin" else "RC1234567", consent=True, expected_fee_kobo=FEE, client=provider
            ).charged_kobo

    with ThreadPoolExecutor(max_workers=8) as pool:
        charges = list(pool.map(run, range(8)))
    assert sum(charges) == FEE
    assert len(calls) == 1
    with sessions() as db:
        assert db.get(User, owner).wallet_balance_kobo == 0
        assert db.query(TaxProfile).one().verification_attempts == 1


def test_different_checks_cannot_spend_the_same_last_wallet_fee(request, monkeypatch):
    sessions, owner, provider, calls = prepare(request, monkeypatch, FEE)
    barrier = Barrier(2)

    def run(kind):
        with sessions() as db:
            loaded_user = db.get(User, owner)
            loaded_profile = db.query(TaxProfile).one()
            assert loaded_user.wallet_balance_kobo == FEE
            assert not loaded_profile.tin_verified and not loaded_profile.cac_verified
            barrier.wait(timeout=20)
            verify = service.verify_business_tin if kind == "tin" else service.verify_business_cac
            try:
                verify(
                    db,
                    owner,
                    TIN if kind == "tin" else "RC1234567",
                    consent=True,
                    expected_fee_kobo=FEE,
                    client=provider,
                )
                return "verified"
            except LookupBalanceExhaustedError:
                db.rollback()
                return "insufficient"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(run, ["tin", "cac"]))
    assert sorted(outcomes) == ["insufficient", "verified"]
    assert len(calls) == 1
    with sessions() as db:
        assert db.get(User, owner).wallet_balance_kobo == 0
