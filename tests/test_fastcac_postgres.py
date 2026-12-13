"""Registration replay and competing-registration wallet locks on real PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from test_whatsapp_postgres import merchant
from test_whatsapp_postgres import postgres as postgres

from app.core.config import settings
from app.core.exceptions import LookupBalanceExhaustedError
from app.models.models import User
from app.models.tax_models import TaxProfile
from app.services import fastcac_service as service

pytestmark = pytest.mark.skipif(
    not os.getenv("WHATSAPP_TEST_DATABASE_URL"),
    reason="Requires dedicated PostgreSQL regression database",
)
FEE = 5000


def prepare(request, monkeypatch):
    sessions, _ = request.getfixturevalue("postgres")
    owner = merchant(sessions, FEE)
    with sessions() as db:
        db.query(User).filter_by(id=owner).update({"business_name": "Test Business"})
        db.add(TaxProfile(user_id=owner, tin="1234567890123"))
        db.commit()
    monkeypatch.setattr(settings, "FASTCAC_ENABLED", True)
    monkeypatch.setattr(settings, "FASTCAC_API_KEY", "fc_live_fixture_not_a_secret")
    monkeypatch.setattr(settings, "FASTCAC_CAC_COST_KOBO", FEE)
    calls = []

    class Client(service.FastCACClient):
        def verify_cac(self, identifier):
            calls.append(identifier)
            return service.RegistrationMatch(
                service._RegistryRecord(
                    object="cac_record",
                    number=identifier[2:],
                    type="RC",
                    name="Test Business",
                    status="ACTIVE",
                    active=True,
                ),
                "wtx_fixture_reference",
                Decimal("50.00"),
            )

    return sessions, owner, Client(), calls


@pytest.mark.parametrize("different", [False, True])
def test_parallel_checks_refresh_stale_state_and_never_overspend(request, monkeypatch, different):
    sessions, owner, provider, calls = prepare(request, monkeypatch)
    workers = 2 if different else 8
    barrier = Barrier(workers)

    def run(index):
        with sessions() as db:
            loaded_user = db.get(User, owner)
            loaded_profile = db.query(TaxProfile).one()
            assert loaded_user.wallet_balance_kobo == FEE
            assert not loaded_profile.cac_verified
            barrier.wait(timeout=20)
            try:
                return service.verify_business_cac(
                    db,
                    owner,
                    "RC" + str(1234567 + (index if different else 0)),
                    consent=True,
                    expected_fee_kobo=FEE,
                    client=provider,
                ).charged_kobo
            except LookupBalanceExhaustedError:
                db.rollback()
                return "insufficient"

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(run, range(workers)))
    assert outcomes.count(FEE) == 1
    assert outcomes.count("insufficient") == (1 if different else 0)
    assert len(calls) == 1
    with sessions() as db:
        assert db.get(User, owner).wallet_balance_kobo == 0
        profile = db.query(TaxProfile).one()
        assert profile.verification_attempts == 1
        assert profile.cac_verified and not profile.tin_verified
