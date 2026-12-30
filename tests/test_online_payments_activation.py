import pytest

from app.core.security import create_access_token
from app.models import models
from app.services.paystack_subaccount_service import PaystackSubaccountService

ACCEPT = {"accepted_terms": "online-collections-v1"}


@pytest.mark.parametrize("provider", ["paystack", "flutterwave", "platform"])
def test_old_activation_cannot_start_new_collections(db_session, provider):
    user = _create_user(db_session)
    if provider == "platform":
        user.online_payments_opt_in = True
    else:
        setattr(user, f"{provider}_subaccount_active", True)
        setattr(user, f"{provider}_subaccount_code", "existing")
    db_session.commit()
    active = db_session.query(models.User).filter(models.User.id == user.id, models.User.online_payments_active)
    assert not user.online_payments_active and not active.count()
    user.online_terms_v1_at = models.utcnow()
    db_session.flush()
    assert user.online_payments_active and active.count() == 1


def _create_user(db_session, *, with_bank: bool = True) -> models.User:
    user = models.User(
        phone="+2348012345678",
        email="payments@example.com",
        name="Payment User",
        business_name="Payment Store",
        bank_name="Test Bank" if with_bank else None,
        account_number="0123456789" if with_bank else None,
        account_name="PAYMENT USER" if with_bank else None,
    )
    db_session.add(user)
    db_session.commit()
    return user


def test_online_payment_activation_endpoints(client, db_session, monkeypatch):
    user = _create_user(db_session)
    headers = {"Authorization": "Bearer " + create_access_token(str(user.id))}

    async def fake_ensure_subaccount(self, target):
        target.paystack_subaccount_code = "ACCT_test"
        target.paystack_subaccount_active = True
        self.db.commit()
        return "ACCT_test"

    monkeypatch.setattr(PaystackSubaccountService, "ensure_subaccount", fake_ensure_subaccount)

    status = client.get("/invoices/online-payments-status", headers=headers)
    assert status.status_code == 200
    assert status.json() == {"enabled": False, "has_bank_details": True, "pending_online_invoices": 0}

    assert client.post("/invoices/enable-online-payments", headers=headers).status_code == 422
    assert client.post("/invoices/enable-online-payments", headers=headers,
                       json={"accepted_terms": "old"}).status_code == 422
    enabled = client.post("/invoices/enable-online-payments", headers=headers, json=ACCEPT)
    assert enabled.status_code == 200
    assert enabled.json()["enabled"] is True
    assert enabled.json()["subaccount_code"] == "ACCT_test"

    active_status = client.get("/invoices/online-payments-status", headers=headers)
    assert active_status.json() == {"enabled": True, "has_bank_details": True, "pending_online_invoices": 0}

    disabled = client.post("/invoices/disable-online-payments", headers=headers)
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    db_session.refresh(user)
    assert user.paystack_subaccount_active is False
    assert user.online_terms_v1_at is None


def test_online_payment_activation_requires_verified_bank_details(client, db_session):
    user = _create_user(db_session, with_bank=False)
    headers = {"Authorization": "Bearer " + create_access_token(str(user.id))}

    response = client.post("/invoices/enable-online-payments", headers=headers, json=ACCEPT)

    assert response.status_code == 400
    assert "settlement account" in response.json()["detail"].lower()


@pytest.mark.parametrize("provider", ["flutterwave", "paystack"])
def test_routed_activation_uses_neutral_opt_in(client, db_session, monkeypatch, provider):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", provider)
    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "ESCROW_ENABLED", True)
    monkeypatch.setattr(settings, f"{provider.upper()}_SECRET", "fixture-not-a-secret")
    user = _create_user(db_session)
    headers = {"Authorization": "Bearer " + create_access_token(str(user.id))}
    response = client.post("/invoices/enable-online-payments", headers=headers, json=ACCEPT)
    assert response.status_code == 200, response.text
    assert response.json()["subaccount_code"] is None
    db_session.refresh(user)
    assert user.online_payments_opt_in
    assert user.online_payments_active
    assert not user.paystack_subaccount_code
