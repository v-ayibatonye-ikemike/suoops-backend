from decimal import Decimal

import pytest

from app.api import routes_auth
from app.api.main import app
from app.models import models
from app.models.inventory_models import Product


def _get_activation_state(client, user_id: int):
    app.dependency_overrides[routes_auth.get_current_user_id] = lambda: user_id
    try:
        return client.get("/users/me/activation-state", headers={"Authorization": "Bearer test"})
    finally:
        app.dependency_overrides.pop(routes_auth.get_current_user_id, None)


def test_activation_state_for_new_user(client, db_session):
    user = models.User(name="New Owner", email="new@example.com")
    db_session.add(user)
    db_session.commit()

    response = _get_activation_state(client, user.id)

    assert response.status_code == 200
    assert response.json() == {
        "business_profile_ready": False,
        "bank_details_ready": False,
        "storefront_enabled": False,
        "storefront_profile_ready": False,
        "product_count": 0,
        "online_payments_enabled": False,
        "invoice_count": 0,
        "paid_invoice_count": 0,
        "progress_percent": 0,
        "onboarding_completed_at": None,
        "first_invoice_at": None,
        "first_store_order_at": None,
        "first_paid_at": None,
    }


@pytest.mark.parametrize("provider", ["paystack", "flutterwave"])
def test_activation_state_progresses_and_excludes_expenses(client, db_session, provider):
    user = models.User(
        name="Ada Owner",
        email="ada@example.com",
        business_name="Ada Foods",
        bank_name="Test Bank",
        account_number="0123456789",
        account_name="Ada Owner",
    )
    customer = models.Customer(name="Customer")
    db_session.add_all([user, customer])
    db_session.flush()
    db_session.commit()

    partial_response = _get_activation_state(client, user.id)
    assert partial_response.status_code == 200
    assert partial_response.json()["progress_percent"] == 33
    assert partial_response.json()["business_profile_ready"] is True
    assert partial_response.json()["bank_details_ready"] is True
    assert partial_response.json()["storefront_profile_ready"] is False

    setattr(user, f"{provider}_subaccount_active", True)
    setattr(user, f"{provider}_subaccount_code", "ACCT_fixture" if provider == "paystack" else "RS_fixture")
    user.online_terms_v1_at = models.utcnow()
    user.storefront_enabled = True
    user.storefront_slug = "ada-foods"
    user.storefront_description = "Fresh meals"
    user.storefront_state = "Lagos"
    user.logo_url = "https://assets.example/logo.png"
    db_session.add_all(
        [
            Product(
                user_id=user.id,
                sku="MEAL-1",
                name="Meal",
                description="A fresh meal",
                selling_price=Decimal("5000"),
                image_url="https://assets.example/meal.png",
            ),
            Product(
                user_id=user.id,
                sku="OLD-1",
                name="Archived item",
                selling_price=Decimal("1000"),
                is_active=False,
            ),
            models.Invoice(
                invoice_id="INV-PENDING",
                issuer_id=user.id,
                customer_id=customer.id,
                amount=Decimal("5000"),
                status="pending",
                invoice_type="revenue",
            ),
            models.Invoice(
                invoice_id="INV-PAID",
                issuer_id=user.id,
                customer_id=customer.id,
                amount=Decimal("7000"),
                status="paid",
                invoice_type="revenue",
            ),
            models.Invoice(
                invoice_id="EXP-PAID",
                issuer_id=user.id,
                customer_id=customer.id,
                amount=Decimal("3000"),
                status="paid",
                invoice_type="expense",
            ),
        ]
    )
    db_session.commit()

    response = _get_activation_state(client, user.id)

    assert response.status_code == 200
    assert (
        response.json().items()
        >= {
            "business_profile_ready": True,
            "bank_details_ready": True,
            "storefront_enabled": True,
            "storefront_profile_ready": True,
            "product_count": 2,
            "online_payments_enabled": True,
            "invoice_count": 2,
            "paid_invoice_count": 1,
            "progress_percent": 100,
        }.items()
    )


@pytest.mark.parametrize("provider", ["paystack", "flutterwave"])
def test_activation_state_does_not_count_an_unconfirmed_bank_mapping(client, db_session, provider):
    user = models.User(name="Unconfirmed Merchant")
    user.online_terms_v1_at = models.utcnow()
    setattr(user, f"{provider}_subaccount_active", True)
    db_session.add(user)
    db_session.commit()

    response = _get_activation_state(client, user.id)

    assert response.status_code == 200
    assert response.json()["online_payments_enabled"] is False


def test_activation_state_reports_first_milestone_times(client, db_session):
    import datetime as dt

    t0 = dt.datetime(2026, 1, 5, 9, 0, tzinfo=dt.timezone.utc)
    user = models.User(name="Ada Owner", email="times@example.com")
    customer = models.Customer(name="Customer")
    db_session.add_all([user, customer])
    db_session.flush()

    def invoice(ref, offset_h, **kw):
        defaults = dict(status="pending", invoice_type="revenue")
        defaults.update(kw)
        return models.Invoice(
            invoice_id=ref,
            issuer_id=user.id,
            customer_id=customer.id,
            amount=Decimal("1000"),
            created_at=t0 + dt.timedelta(hours=offset_h),
            **defaults,
        )

    db_session.add_all(
        [
            invoice("INV-EXP", -48, invoice_type="expense", status="paid", paid_at=t0 - dt.timedelta(hours=48)),
            invoice("INV-1", 0),
            invoice("INV-2", 1, status="paid", paid_at=t0 + dt.timedelta(hours=5)),
            invoice(
                "INV-REVIEW", 2, status="paid", paid_at=t0 + dt.timedelta(hours=3), payment_review_status="pending"
            ),
            invoice("INV-STORE", 10, channel="storefront"),
            models.StorefrontRequest(
                user_id=user.id,
                customer_name="Buyer",
                customer_phone="+2348000000000",
                amount=Decimal("1000"),
                lines=[],
                status="pending",
                created_at=t0 + dt.timedelta(hours=8),
            ),
        ]
    )
    db_session.commit()

    body = _get_activation_state(client, user.id).json()

    assert dt.datetime.fromisoformat(body["first_invoice_at"]) == t0
    assert dt.datetime.fromisoformat(body["first_paid_at"]) == t0 + dt.timedelta(hours=5)
    assert dt.datetime.fromisoformat(body["first_store_order_at"]) == t0 + dt.timedelta(hours=8)
