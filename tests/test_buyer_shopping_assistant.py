from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.routes_storefront import _storefront_out, count_live_storefronts
from app.core.config import settings
from app.models import models
from app.models.admin_models import AdminUser
from app.models.inventory_models import Product, ProductCategory
from app.models.tax_models import TaxProfile
from app.services.ai.buyer import BuyerAIRanking, BuyerShoppingAssistantService
from app.services.merchant_payment_policy import payout_fingerprint


@pytest.fixture
def buyer_store(db_session):
    owner = models.User(
        name="Buyer Assistant Merchant",
        business_name="Helpful Store",
        email="buyer-assistant@example.com",
        phone="+2348160000600",
        storefront_enabled=True,
        storefront_slug="helpful-store",
        storefront_description="A verified public catalog",
        store_status="active",
    )
    db_session.add(owner)
    db_session.flush()
    category = ProductCategory(user_id=owner.id, name="Home care")
    db_session.add(category)
    db_session.flush()

    products = [
        Product(
            user_id=owner.id,
            category_id=category.id,
            name="Gentle Soap",
            sku="SOAP",
            description="Everyday soap for household cleaning.",
            image_url="https://example.com/soap.png",
            selling_price=Decimal("4000"),
            quantity_in_stock=5,
            track_stock=True,
            fulfilment_type="physical",
        ),
        Product(
            user_id=owner.id,
            category_id=category.id,
            name="Cleaning Service",
            sku="SERVICE",
            description="A bookable home cleaning service.",
            image_url="https://example.com/service.png",
            selling_price=Decimal("12000"),
            quantity_in_stock=0,
            track_stock=False,
            fulfilment_type="service",
        ),
        Product(
            user_id=owner.id,
            category_id=category.id,
            name="Sold Out Sponge",
            sku="SPONGE",
            description="A household cleaning sponge.",
            image_url="https://example.com/sponge.png",
            selling_price=Decimal("2000"),
            quantity_in_stock=0,
            track_stock=True,
            fulfilment_type="physical",
        ),
    ]
    db_session.add_all(products)
    db_session.commit()
    for product in products:
        db_session.refresh(product)
    return owner, products


@pytest.mark.asyncio
async def test_buyer_assistant_enforces_budget_stock_and_cart(db_session, buyer_store, monkeypatch):
    owner, products = buyer_store
    monkeypatch.setattr(settings, "AI_BUYER_ASSISTANT_ENABLED", False)

    result = await BuyerShoppingAssistantService(db_session).recommend(
        owner_id=owner.id,
        query="I need household cleaning under ₦5k",
        products=products,
        cart_product_ids=[],
    )

    assert result["detected_budget"] == 5000
    assert [match["product_id"] for match in result["matches"]] == [products[0].id]
    assert result["matches"][0]["price"] == 4000
    assert result["ai_ranked"] is False

    cart_result = await BuyerShoppingAssistantService(db_session).recommend(
        owner_id=owner.id,
        query="What do you sell?",
        products=products,
        cart_product_ids=[products[0].id],
    )
    assert products[0].id not in {match["product_id"] for match in cart_result["matches"]}
    assert products[2].id not in {match["product_id"] for match in cart_result["matches"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected_index"),
    [("Show me options under ₦10,000", 0), ("What services are available?", 1)],
)
async def test_suggested_prompts_work_without_ai(
    db_session, buyer_store, monkeypatch, query, expected_index
):
    owner, products = buyer_store
    products[1].name = "Weekly housekeeping"
    products[1].description = "A thorough clean for your home."
    monkeypatch.setattr(settings, "AI_BUYER_ASSISTANT_ENABLED", False)
    result = await BuyerShoppingAssistantService(db_session).recommend(
        owner_id=owner.id, query=query, products=products, cart_product_ids=[]
    )
    assert [match["product_id"] for match in result["matches"]] == [products[expected_index].id]


@pytest.mark.asyncio
async def test_budget_does_not_discard_product_search_terms(db_session, buyer_store, monkeypatch):
    owner, products = buyer_store
    monkeypatch.setattr(settings, "AI_BUYER_ASSISTANT_ENABLED", False)
    result = await BuyerShoppingAssistantService(db_session).recommend(
        owner_id=owner.id,
        query="shampoo under 10000",
        products=products,
        cart_product_ids=[],
    )
    assert result["matches"] == []


@pytest.mark.asyncio
async def test_buyer_ai_can_only_select_verified_candidates(db_session, buyer_store, monkeypatch):
    owner, products = buyer_store
    monkeypatch.setattr(settings, "AI_BUYER_ASSISTANT_ENABLED", True)
    gateway = MagicMock()
    gateway.generate_structured = AsyncMock(
        return_value=BuyerAIRanking(product_ids=[999999, products[0].id, products[2].id])
    )

    result = await BuyerShoppingAssistantService(db_session, gateway=gateway).recommend(
        owner_id=owner.id,
        query="Recommend a household item",
        products=products,
        cart_product_ids=[],
    )

    assert [match["product_id"] for match in result["matches"]] == [products[0].id]
    assert result["ai_ranked"] is True

    gateway.generate_structured.reset_mock()
    monkeypatch.setattr(settings, "AI_BUYER_DAILY_OPERATIONS_PER_STORE", 0)
    limited = await BuyerShoppingAssistantService(db_session, gateway=gateway).recommend(
        owner_id=owner.id,
        query="Recommend a household item",
        products=products,
        cart_product_ids=[],
    )
    gateway.generate_structured.assert_not_awaited()
    assert limited["ai_ranked"] is False
    assert "daily AI ranking limit" in limited["notice"]


@pytest.fixture
def approved_store(db_session, buyer_store):
    owner, _ = buyer_store
    now = datetime.now(timezone.utc)
    owner.bank_name = "Test Bank"
    owner.account_name = owner.business_name
    owner.account_number = "0123456789"
    owner.online_payments_opt_in = True
    owner.online_terms_v1_at = models.utcnow()
    owner.storefront_state = "Lagos"
    owner.logo_url = "https://example.com/logo.png"
    owner.tax_profile = TaxProfile(
        rc_number="RC1234567", cac_verified=True, cac_registered_name=owner.business_name, cac_verified_at=now,
    )
    reviewer = AdminUser(name="Reviewer", email="reviewer@example.test", hashed_password="fixture")
    db_session.add(reviewer)
    db_session.flush()
    approval = models.MerchantVerification(
        user=owner, reference="buyer-test", status="approved", flow_id="fixture", encrypted_name="fixture",
        business_rc=owner.tax_profile.rc_number, business_name=owner.business_name,
        identity_verified_at=now, reviewed_by=reviewer.id, review_reference="review",
        expires_at=now + timedelta(days=1), payout_fingerprint=payout_fingerprint(owner),
    )
    db_session.add(approval)
    db_session.commit()
    return approval


def test_admin_search_visibility_matches_directory(client, db_session, buyer_store, approved_store, monkeypatch):
    from app.api.routes_admin_auth import get_current_admin

    monkeypatch.setitem(client.app.dependency_overrides, get_current_admin, lambda: object())
    owner, _ = buyer_store

    def listing(criteria):
        response = client.get(f"/admin/storefronts?search=helpful-store&criteria={criteria}")
        assert response.status_code == 200, response.text
        return response.json()

    assert listing("live")["storefronts"][0]["not_live_reasons"] == []
    assert _storefront_out(db_session, owner).live_in_search
    assert listing("hidden")["total"] == 0
    owner.tax_profile.cac_verified = False
    approved_store.business_rc = ""
    db_session.commit()
    assert listing("live")["storefronts"][0]["merchant_tier"] == "identity"
    assert listing("live_unverified")["total"] == 0
    assert client.get("/public/stores").json()["stores"][0]["merchant_tier"] == "identity"
    owner.tax_profile.cac_verified = True
    approved_store.business_rc = owner.tax_profile.rc_number
    approved_store.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()
    assert count_live_storefronts(db_session) == 1
    assert listing("live_unverified")["storefronts"][0]["verification_reasons"] == ["Business verification expired"]
    db_session.delete(approved_store)
    db_session.commit()
    result = listing("live")
    assert result["counts"]["live_unverified"] == result["counts"]["live"] == 1
    assert result["storefronts"][0]["not_live_reasons"] == []
    assert result["storefronts"][0]["verification_reasons"] == ["Business verification not submitted"]
    owner.flagged_for_review = True
    db_session.commit()
    assert count_live_storefronts(db_session) == 0
    status = _storefront_out(db_session, owner)
    assert status.link_active and not status.live_in_search
    assert listing("hidden")["storefronts"][0]["not_live_reasons"] == ["Owner flagged for review"]
    owner.flagged_for_review = False
    owner.logo_url = None
    db_session.commit()
    assert listing("live_unverified")["total"] == 0
    assert listing("hidden")["storefronts"][0]["not_live_reasons"] == ["No logo"]


def test_directory_and_assistant_recheck_approval(client, db_session, buyer_store, approved_store):
    owner, _ = buyer_store
    other = models.User(
        name="Another Shop", email="another@example.test", phone="+2348160000601",
        storefront_enabled=True, storefront_slug="aaa-shop", store_status="active",
        storefront_description="Soap shop", storefront_state="Lagos", logo_url=owner.logo_url,
        bank_name=owner.bank_name, account_number="0123456788", account_name="Another Shop",
        online_payments_opt_in=True,
        online_terms_v1_at=models.utcnow(),
    )
    db_session.add(other)
    db_session.flush()
    db_session.add(Product(
        user_id=other.id, name="Soap", sku="OTHER", description="Hand soap",
        image_url="https://example.com/soap.png", selling_price=Decimal("4000"), quantity_in_stock=2,
    ))
    db_session.commit()
    for url in ("/public/stores?page_size=1", "/public/stores?page_size=1&q=soap"):
        result = client.get(url)
        assert result.headers["cache-control"] == "no-store"
        assert result.json()["total"] == count_live_storefronts(db_session) == 2
        assert [(s["slug"], s["merchant_verified"]) for s in result.json()["stores"]] == [("aaa-shop", False)]
        second = client.get(f"{url}&page=2").json()["stores"]
        assert [(s["slug"], s["merchant_verified"]) for s in second] == [("helpful-store", True)]

    approved_store.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()
    expired = client.get("/public/stores?q=soap").json()
    assert expired["total"] == count_live_storefronts(db_session) == 2
    assert all(not s["merchant_verified"] for s in expired["stores"])
    direct = client.get("/public/store/helpful-store")
    assert direct.headers["cache-control"] == "no-store"
    assert direct.json()["merchant_verified"] is False
    assert direct.json()["online_payments_enabled"] is True
    assert direct.json()["products"]
    assert client.post("/public/store/helpful-store/shopping-assistant", json={"query": "soap"}).status_code == 403


@pytest.mark.usefixtures("approved_store")
def test_public_buyer_assistant_is_store_scoped_and_uses_current_prices(
    client, db_session, buyer_store, monkeypatch
):
    owner, products = buyer_store
    products[0].storefront_discount_percent = 10
    db_session.commit()
    monkeypatch.setattr(settings, "AI_BUYER_ASSISTANT_ENABLED", False)

    response = client.post(
        "/public/store/helpful-store/shopping-assistant",
        json={"query": "soap under 5000", "cart_product_ids": []},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["matches"] == [
        {
            "product_id": products[0].id,
            "name": "Gentle Soap",
            "price": 3600.0,
            "original_price": 4000.0,
            "discount_percent": 10,
            "category": "Home care",
            "fulfilment_type": "physical",
            "reason": "Matches: soap.",
        }
    ]
    assert payload["detected_budget"] == 5000.0

    owner.storefront_enabled = False
    db_session.commit()
    offline = client.post(
        "/public/store/helpful-store/shopping-assistant",
        json={"query": "soap", "cart_product_ids": []},
    )
    assert offline.status_code == 404
