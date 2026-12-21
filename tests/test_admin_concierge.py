import datetime as dt
from decimal import Decimal

import pytest

from app.api.main import app
from app.api.routes_admin_auth import get_current_admin
from app.api.routes_admin_concierge import parse_price_list
from app.models import models
from app.models.admin_models import AdminUser, ConciergeLog
from app.models.inventory_models import Product


@pytest.fixture
def admin(db_session):
    admin = AdminUser(email="concierge@suoops.com", name="Concierge", hashed_password="unusable", is_active=True)
    db_session.add(admin)
    db_session.commit()
    app.dependency_overrides[get_current_admin] = lambda: admin
    yield admin
    app.dependency_overrides.pop(get_current_admin, None)


@pytest.fixture
def business(db_session):
    user = models.User(name="Adimora Okafor", business_name="Nuts About Cakes", phone="+2348011112222",
                       email="owner@example.com")
    db_session.add(user)
    db_session.commit()
    return user


def test_price_lists_in_common_formats():
    items, skipped = parse_price_list(
        "Chocolate cake – 25000\n• Red velvet: ₦18,500\nSmall chops 5k\n"
        "Cupcakes (box of 6) - N12,000.50\nTasting session 5k\n\nCall us\n"
    )
    assert items == [
        ("Chocolate cake", Decimal("25000")),
        ("Red velvet", Decimal("18500")),
        ("Small chops", Decimal("5000")),
        ("Cupcakes (box of 6)", Decimal("12000.50")),
        ("Tasting session", Decimal("5000")),
    ]
    assert skipped == ["Call us"]
    hostile = "!" + "--" * 50_000 + "x"
    assert parse_price_list(hostile) == ([], [hostile[:120]])
    assert parse_price_list("Rice at 2,500\nDelivery for N1500\nBad 1.234")[0] == [
        ("Rice", Decimal("2500")),
        ("Delivery", Decimal("1500")),
    ]


def test_setup_needs_recorded_owner_agreement_that_expires(client, db_session, admin, business):
    url = f"/admin/concierge/{business.id}"
    blocked = client.patch(f"{url}/storefront", json={"description": "Custom cakes"})
    assert blocked.status_code == 403
    assert client.post(f"{url}/consent", json={"agreed": True, "note": "short"}).status_code == 422

    consent = client.post(f"{url}/consent", json={"agreed": True, "note": "Owner agreed on a call on 21 Dec"})
    assert consent.json()["consent"]["admin_email"] == "concierge@suoops.com"
    assert client.patch(f"{url}/storefront", json={"description": "Custom cakes"}).status_code == 200

    row = db_session.query(ConciergeLog).filter_by(user_id=business.id, action="consent").one()
    row.created_at = dt.datetime.now(dt.UTC) - dt.timedelta(hours=49)
    db_session.commit()
    assert client.patch(f"{url}/storefront", json={"description": "Later"}).status_code == 403


def test_admin_sets_up_the_page_catalogue_and_hands_over(client, db_session, admin, business, monkeypatch):
    url = f"/admin/concierge/{business.id}"
    client.post(f"{url}/consent", json={"agreed": True, "note": "Owner asked us to set it up on WhatsApp"})

    page = client.patch(f"{url}/storefront", json={
        "slug": "Nuts About Cakes", "description": "Custom cakes for every occasion", "city": "Lagos",
        "hours": {"0": {"open": "09:00", "close": "17:00"}, "5": {"open": "10:00", "close": "16:00"}},
    }).json()
    assert page["storefront"]["enabled"] is True
    assert page["storefront"]["slug"] == "nuts-about-cakes"
    assert page["storefront"]["hours"] == {
        "0": {"open": "09:00", "close": "17:00"},
        "5": {"open": "10:00", "close": "16:00"},
    }

    bulk = client.post(f"{url}/products/bulk", json={"text": "Chocolate cake – 25000\nCake tasting session 5k\nhello",
                                                    "fulfilment_type": "physical"}).json()
    assert (bulk["created"], bulk["skipped"]) == (2, ["hello"])
    single = client.post(f"{url}/products", json={"name": "Design consultation", "price": "10000",
                                                  "fulfilment_type": "service"}).json()
    products = db_session.query(Product).filter_by(user_id=business.id).order_by(Product.id).all()
    assert [(p.name, p.selling_price, p.fulfilment_type, p.track_stock) for p in products] == [
        ("Chocolate cake", Decimal("25000.00"), "physical", False),
        ("Cake tasting session", Decimal("5000.00"), "physical", False),
        ("Design consultation", Decimal("10000.00"), "service", False),
    ]
    assert len(single["products"]) == 3

    sent = []
    monkeypatch.setattr("app.services.storefront_orders.whatsapp_if_open", lambda phone, text: False)
    monkeypatch.setattr(
        "app.utils.smtp.send_smtp_email", lambda to, subject, html, text: sent.append((to, text)) or True
    )
    business.store_status = "active"
    db_session.commit()
    done = client.post(f"{url}/handover").json()
    assert done["sent_via"] == "email"
    assert sent[0][0] == "owner@example.com"
    assert "/store/nuts-about-cakes" in sent[0][1]
    assert [e["action"] for e in done["log"]] == ["handover", "product", "products_bulk", "storefront", "consent"]


def test_concierge_is_admin_only_and_scoped_to_one_business(client, db_session, business):
    assert client.get(f"/admin/concierge/{business.id}").status_code in (401, 403)
    assert client.post(f"/admin/concierge/{business.id}/consent",
                       json={"agreed": True, "note": "Owner agreed on a call"}).status_code in (401, 403)
