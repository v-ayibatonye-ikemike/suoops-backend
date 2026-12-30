from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.api.main import app
from app.api.routes_admin_auth import get_current_admin
from app.models import models
from app.models.admin_models import AdminUser, ConciergeLog
from app.models.referral_models import Referral
from app.models.team_models import Team, TeamInvitation
from app.services import business_niche, sme_onboarding
from app.services.referral_service import ReferralService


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


def test_niche_list_covers_every_backend_niche(client, admin):
    res = client.get("/admin/niches")

    assert res.status_code == 200, res.text
    options = {n["key"]: n for n in res.json()}
    assert set(options) == set(business_niche.NICHES)
    assert options["auto_repair"] == {"key": "auto_repair", "label": "Mechanic & auto repair", "mode": "bookings"}
    assert options["hotel"]["mode"] == "stays" and options["food"]["mode"] == "orders"


def test_onboard_sets_niche_for_new_user_and_tailors_message(client, db_session, admin, whatsapp):
    res = client.post("/admin/sme-onboard", json={**PAYLOAD, "business_type": None, "business_niche": "auto_repair"})

    assert res.status_code == 201, res.text
    body = res.json()
    user = db_session.get(models.User, body["user_id"])
    assert user.business_niche == "auto_repair" and user.business_niche_confirmed_at is not None
    assert (body["business_niche"], body["niche_updated"]) == ("auto_repair", True)
    assert "job card" in body["whatsapp_message"]
    assert sme_onboarding.PAYMENT_LINE in body["whatsapp_message"]
    assert body["warnings"] == []


@pytest.mark.parametrize(
    ("business_type", "niche"),
    [("bar_restaurant", "food"), ("salon_beauty", "beauty"), ("retail_shop", "retail"), ("services_freelance", None)],
)
def test_legacy_business_type_maps_to_niche(client, db_session, admin, whatsapp, business_type, niche):
    res = client.post("/admin/sme-onboard", json={**PAYLOAD, "business_type": business_type, "staff_emails": []})

    assert res.status_code == 201, res.text
    assert db_session.get(models.User, res.json()["user_id"]).business_niche == niche
    assert res.json()["business_niche"] == niche


def test_existing_niche_kept_unless_admin_picks_one(client, db_session, admin, whatsapp):
    owner = models.User(name="Chidi", phone="+2348031112222", business_niche="hotel")
    db_session.add(owner)
    db_session.commit()

    preview = client.post("/admin/sme-onboard/preview", json=PAYLOAD).json()
    assert preview["business_niche"] == "hotel"
    assert any("won't be changed" in w for w in preview["warnings"])

    kept = client.post("/admin/sme-onboard", json={**PAYLOAD, "staff_emails": []}).json()
    db_session.refresh(owner)
    assert owner.business_niche == "hotel" and kept["niche_updated"] is False
    assert "room board" in kept["whatsapp_message"]

    changed = client.post("/admin/sme-onboard", json={**PAYLOAD, "staff_emails": [], "business_niche": "food"}).json()
    db_session.refresh(owner)
    assert owner.business_niche == "food" and changed["niche_updated"] is True


def test_onboard_rejects_unknown_niche(client, admin):
    res = client.post("/admin/sme-onboard", json={**PAYLOAD, "business_niche": "spaceships"})
    assert res.status_code == 422


def test_referral_code_attributes_new_users_only(client, db_session, admin, whatsapp):
    agent = models.User(name="Agent", phone="+2348039999999")
    db_session.add(agent)
    db_session.commit()
    code = ReferralService(db_session).get_or_create_referral_code(agent.id).code

    res = client.post("/admin/sme-onboard", json={**PAYLOAD, "staff_emails": [], "referral_code": code})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["referral_recorded"] is True and body["warnings"] == []
    referral = db_session.query(Referral).one()
    assert (referral.referrer_id, referral.referred_id) == (agent.id, body["user_id"])

    again = client.post("/admin/sme-onboard", json={**PAYLOAD, "staff_emails": [], "referral_code": code}).json()
    assert again["referral_recorded"] is False
    assert any("new accounts" in w for w in again["warnings"])
    assert db_session.query(Referral).count() == 1


def test_unknown_referral_code_warns_without_failing(client, db_session, admin, whatsapp):
    res = client.post("/admin/sme-onboard", json={**PAYLOAD, "staff_emails": [], "referral_code": "NOPE123"})

    assert res.status_code == 201, res.text
    body = res.json()
    assert body["referral_recorded"] is False
    assert any("NOPE123" in w and "not found" in w for w in body["warnings"])
    assert db_session.query(Referral).count() == 0
