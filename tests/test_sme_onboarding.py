from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.api.main import app
from app.api.routes_admin_auth import get_current_admin
from app.models import models
from app.models.admin_models import AdminUser, ConciergeLog
from app.models.team_models import Team, TeamInvitation


@pytest.fixture
def admin(db_session):
    admin = AdminUser(
        email="onboard-admin@suoops.com",
        name="Onboard Admin",
        hashed_password="unusable",
        is_active=True,
        is_super_admin=True,
    )
    db_session.add(admin)
    db_session.commit()
    app.dependency_overrides[get_current_admin] = lambda: admin
    yield admin
    app.dependency_overrides.pop(get_current_admin, None)


@pytest.fixture
def whatsapp(monkeypatch):
    client = MagicMock()
    client.send_text.return_value = True
    monkeypatch.setattr("app.core.whatsapp.get_whatsapp_client", lambda: client)
    monkeypatch.setattr("app.services.sme_onboarding.time.sleep", lambda _s: None)
    return client


PAYLOAD = {
    "phone": "0803 111 2222",
    "name": "Chidi Okafor",
    "business_name": "Chidi's Bar",
    "business_type": "bar_restaurant",
    "staff_emails": ["Staff@Example.com", "staff@example.com"],
    "notes": "Met at Lagos fair",
}


def test_preview_is_read_only_and_flags_existing_account(client, db_session, admin):
    owner = models.User(name="Chidi", phone="+2348031112222", email="owner@example.com", business_name="Old Name")
    db_session.add(owner)
    db_session.commit()

    res = client.post(
        "/admin/sme-onboard/preview",
        json={**PAYLOAD, "staff_emails": ["owner@example.com", "a@example.com", "A@example.com"]},
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["phone"] == "+2348031112222"
    assert body["existing_account"]["id"] == owner.id
    assert [(i["email"], i["status"]) for i in body["invites"]] == [
        ("owner@example.com", "is_owner"),
        ("a@example.com", "invite"),
    ]
    assert body["wallet_topup_naira"] == 400.0
    assert "_invoice Chidi" in body["whatsapp_message"]
    assert any("Old Name" in w for w in body["warnings"])
    assert db_session.query(models.User).count() == 1
    assert db_session.query(Team).count() == 0


def test_onboard_creates_account_invites_staff_and_sends_guide(client, db_session, admin, whatsapp):
    res = client.post("/admin/sme-onboard", json=PAYLOAD)

    assert res.status_code == 201, res.text
    body = res.json()
    user = db_session.get(models.User, body["user_id"])
    assert user.phone == "+2348031112222" and user.signup_source == "admin_onboard"
    assert body["is_new_user"] is True
    assert user.wallet_balance_kobo == 50_000
    assert body["team_created"] is True
    assert [(i["email"], i["status"]) for i in body["invites"]] == [("staff@example.com", "invited")]
    invitation = db_session.query(TeamInvitation).one()
    assert invitation.email == "staff@example.com"
    assert body["whatsapp_sent"] is True
    whatsapp.send_text.assert_called_once_with("+2348031112222", body["whatsapp_message"])
    assert "Pro features" not in body["whatsapp_message"]
    actions = {log.action for log in db_session.query(ConciergeLog).filter_by(user_id=user.id)}
    assert actions == {"consent", "note"}

    # Same number in another format is recognised, not duplicated.
    again = client.post("/admin/sme-onboard", json={**PAYLOAD, "phone": "2348031112222", "staff_emails": []})
    assert again.status_code == 201, again.text
    assert again.json()["user_id"] == user.id and again.json()["is_new_user"] is False
    assert db_session.query(models.User).count() == 1


def test_onboard_rejects_invalid_phone(client, admin):
    res = client.post("/admin/sme-onboard", json={**PAYLOAD, "phone": "0123"})
    assert res.status_code == 422


def test_recent_reports_activation(client, db_session, admin):
    active = models.User(name="A", phone="+2348030000001", signup_source="admin_onboard")
    idle = models.User(name="B", phone="+2348030000002", signup_source="admin_onboard")
    organic = models.User(name="C", phone="+2348030000003")
    db_session.add_all([active, idle, organic])
    db_session.commit()
    customer = models.Customer(name="Buyer", phone="+2348120000001")
    db_session.add(customer)
    db_session.commit()
    db_session.add(
        models.Invoice(invoice_id="INV-ONB-1", issuer_id=active.id, customer_id=customer.id, amount=1000, status="paid")
    )
    db_session.commit()

    res = client.get("/admin/sme-onboard/recent")

    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["total"], body["activated"], body["activation_rate"]) == (2, 1, 50.0)
    assert {i["id"]: i["invoices"] for i in body["items"]} == {active.id: 1, idle.id: 0}
