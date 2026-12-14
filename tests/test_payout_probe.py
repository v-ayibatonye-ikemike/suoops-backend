from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.main import app
from app.api.routes_admin_auth import get_current_admin
from app.services import payout_probe as probe
from app.services.otp_service import OTPService
from app.services.payouts.base import PayoutError

URL = "/admin/payment-infrastructure"
CONFIRM = {"confirmation": "NGN100-UBA-8294", "otp": "123456"}


@pytest.fixture
def rig(db_session, monkeypatch):
    state = SimpleNamespace(
        user=SimpleNamespace(id=19, is_super_admin=True, email="admin@example.test"),
        amount=39000, name="SUOOPS LTD", sends=[], status="pending", valid=True,
    )
    monkeypatch.setattr(probe, "settings", SimpleNamespace(
        ENV="prod", PAYSTACK_SECRET="sk_live_fixture", PAYSTACK_TEST_UBA_ACCOUNT="0000008294",
    ))
    app.dependency_overrides[get_current_admin] = lambda: state.user

    def request(path, *, params=None, body=None):
        if path == "/balance":
            return [{"currency": "NGN", "balance": state.amount}]
        if path == "/bank/resolve":
            return {**params, "account_name": state.name}
        if path == "/transferrecipient":
            return {"domain": "live", "details": body, "currency": "NGN", "active": True, "recipient_code": "RCP_test"}
        assert path == f"/transfer/verify/{probe.REFERENCE}"
        return {"domain": "live", "reference": probe.REFERENCE, "amount": 10000, "source": "balance",
                "currency": "NGN", "status": state.status, "recipient": {"recipient_code": "RCP_test"}}

    def send(self, **kwargs):
        state.sends.append(kwargs)
        if state.status == "timeout":
            raise PayoutError("timeout")
        return SimpleNamespace(status="pending")

    monkeypatch.setattr(probe, "_request", request)
    monkeypatch.setattr(probe.paystack.PaystackPayoutProvider, "transfer_to_recipient", send)
    monkeypatch.setattr(OTPService, "verify_otp", lambda self, email, otp, purpose: (
        state.valid and purpose == "corporate_payout_probe" and email == state.user.email and otp == "123456"
    ))
    try:
        yield state
    finally:
        app.dependency_overrides.pop(get_current_admin, None)


def test_admin_controls(rig):
    client = TestClient(app)
    rig.user.is_super_admin = False
    assert client.get(URL).status_code == 403
    for action in ("otp", "submit", "check"):
        assert client.post(f"{URL}/{action}", json=CONFIRM).status_code == 403
    rig.user.is_super_admin = True
    assert client.post(URL + "/submit", json={**CONFIRM, "amount": 99999}).status_code == 422
    rig.valid = False
    assert client.post(URL + "/submit", json=CONFIRM).status_code == 428
    assert not rig.sends


@pytest.mark.parametrize(("field", "value"), [("name", "Another Company"), ("amount", 10999)])
def test_refuse_before_reserving(db_session, rig, field, value):
    setattr(rig, field, value)
    with pytest.raises(HTTPException) as error:
        probe.submit(db_session, 19)
    assert error.value.status_code == 409
    assert not rig.sends
    assert db_session.get(probe.Probe, probe.REFERENCE) is None


def test_disabled(db_session, rig):
    probe.settings.PAYSTACK_TEST_UBA_ACCOUNT = ""
    assert not probe.snapshot(db_session)["enabled"]
    with pytest.raises(HTTPException) as error:
        probe.submit(db_session, 19)
    assert error.value.status_code == 403
    assert not rig.sends


@pytest.mark.parametrize("timeout", [True, False])
def test_once_even_on_uncertain_response(db_session, rig, timeout):
    if timeout:
        rig.status = "timeout"
        with pytest.raises(HTTPException) as error:
            probe.submit(db_session, 19)
        assert error.value.status_code == 502
    else:
        assert probe.submit(db_session, 19)["status"] == "pending"
    with pytest.raises(HTTPException) as error:
        probe.submit(db_session, 20)
    assert error.value.status_code == 409
    rig.status = "success"
    assert probe.reconcile(db_session, 19)["status"] == "success"
    assert len(rig.sends) == 1
    assert rig.sends[0]["amount_kobo"] == 10000
    assert rig.sends[0]["recipient"] == "RCP_test"


def test_lost_reservation_race(db_session, rig, monkeypatch):
    db_session.add(probe.Probe(reference=probe.REFERENCE, status="unconfirmed", admin_id=20, recipient="RCP_other"))
    db_session.commit()
    # Simulate a competing worker committing after the preliminary check.
    monkeypatch.setattr(probe, "preflight", lambda db: None)
    with pytest.raises(HTTPException) as error:
        probe.submit(db_session, 19)
    assert error.value.status_code == 409
    assert not rig.sends
