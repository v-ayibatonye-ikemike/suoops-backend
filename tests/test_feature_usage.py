import datetime as dt
from decimal import Decimal

from app.api import routes_auth
from app.api.main import app
from app.models import models
from app.models.group_order_models import GroupOrder
from app.models.inventory_models import Product
from app.models.tax_models import TaxProfile
from app.models.team_models import Team, TeamMember
from app.models.ticket_models import TicketEvent


def _get_usage(client, user_id: int):
    app.dependency_overrides[routes_auth.get_current_user_id] = lambda: user_id
    try:
        return client.get("/users/me/feature-usage", headers={"Authorization": "Bearer test"})
    finally:
        app.dependency_overrides.pop(routes_auth.get_current_user_id, None)


def _invoice(owner, customer, invoice_id, **kwargs):
    values = {"amount": Decimal("5000"), "status": "pending", "invoice_type": "revenue"} | kwargs
    return models.Invoice(invoice_id=invoice_id, issuer_id=owner.id, customer_id=customer.id, **values)


def test_new_business_has_no_usage(client, db_session):
    user = models.User(name="New Owner", email="usage-new@example.com")
    db_session.add(user)
    db_session.commit()

    response = _get_usage(client, user.id)

    assert response.status_code == 200
    body = response.json()
    assert {key for key, value in body.items() if value not in (0, False, None)} == set()
    assert body["has_store"] is False and body["team_members_count"] == 0


def test_usage_reflects_records_and_team_members_see_owner_business(client, db_session):
    owner = models.User(
        name="Ada",
        email="usage-owner@example.com",
        business_name="Ada Foods",
        bank_name="Bank",
        account_number="0123456789",
        account_name="Ada",
        phone="+2348000000001",
        phone_verified=True,
        logo_url="https://assets.example/logo.png",
        storefront_enabled=True,
        storefront_slug="ada-usage",
    )
    member = models.User(name="Helper", email="usage-member@example.com")
    stranger = models.User(name="Other", email="usage-other@example.com")
    customer = models.Customer(name="Buyer")
    db_session.add_all([owner, member, stranger, customer])
    db_session.flush()
    past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)
    paid = _invoice(owner, customer, "FU-PAID", status="paid", channel="quick_sale")
    db_session.add_all(
        [
            paid,
            _invoice(owner, customer, "FU-OVERDUE", due_date=past),
            _invoice(owner, customer, "FU-AWAIT", status="awaiting_confirmation", channel="whatsapp"),
            _invoice(owner, customer, "FU-CANCEL", status="cancelled"),
            _invoice(stranger, customer, "FU-STRANGER"),
            Product(user_id=owner.id, sku="P1", name="Rice", selling_price=Decimal("100"), image_url="https://x/p.png"),
            Product(user_id=owner.id, sku="S1", name="Braids", selling_price=Decimal("900"), fulfilment_type="service"),
            Product(
                user_id=owner.id,
                sku="OLD",
                name="Old",
                selling_price=Decimal("1"),
                is_active=False,
                fulfilment_type="service",
            ),
            GroupOrder(
                user_id=owner.id, title="Asoebi", unit_price=Decimal("20000"), token="fu-g", organiser_token="fu-o"
            ),
            TaxProfile(user_id=owner.id, tin="12345678-0001"),
        ]
    )
    db_session.flush()
    db_session.add_all(
        [
            _invoice(owner, customer, "FU-EXP", status="paid", invoice_type="expense", cost_for_invoice_id=paid.id),
            models.InvoicePayment(invoice_id=paid.id, issuer_id=owner.id, amount=Decimal("100"), source_hash="abc"),
            models.StorefrontRequest(
                user_id=owner.id,
                customer_name="Bola",
                amount=Decimal("100"),
                lines=[],
                source="seller",
                rider_token="fu-rider",
            ),
            models.StorefrontReview(user_id=owner.id, rating=5),
        ]
    )
    team = Team(name="Ada team", admin_user_id=owner.id)
    db_session.add(team)
    db_session.flush()
    db_session.add(TeamMember(user_id=member.id, team_id=team.id))
    db_session.commit()

    owner_body = _get_usage(client, owner.id).json()
    member_response = _get_usage(client, member.id)

    assert member_response.status_code == 200
    # Business data is the owner's; WhatsApp is linked per person.
    assert member_response.json() == owner_body | {"whatsapp_connected": False}
    assert owner_body == {
        "invoices_count": 4,
        "paid_invoices_count": 1,
        "unpaid_invoices_count": 2,
        "overdue_invoices_count": 1,
        "has_quick_sale": True,
        "has_whatsapp_invoice": True,
        "expenses_count": 1,
        "has_order_costs": True,
        "products_count": 2,
        "products_with_photo_count": 1,
        "has_bookable_services": True,
        "has_stays": False,
        "has_rebook_nudges": False,
        "has_booking_policy": False,
        "has_calendar_sync": False,
        "has_rooms": False,
        "has_guest_register": False,
        "has_stay_settings": False,
        "business_niche": None,
        "business_niche_set": False,
        "has_store": True,
        "storefront_orders_count": 1,
        "has_logged_order": True,
        "has_rider_link": True,
        "has_group_order": True,
        "has_board_card": False,
        "has_cod": False,
        "has_dispatch_merchant": False,
        "has_ticket_event": False,
        "has_part_payment": False,
        "has_bank_match": True,
        "has_reviews": True,
        "has_sent_reminder": False,
        "has_job_cards": False,
        "has_quotes": False,
        "has_approved_quote": False,
        "online_payments_enabled": False,
        "has_logo": True,
        "whatsapp_connected": True,
        "bank_details_set": True,
        "tax_profile_set": True,
        "team_members_count": 1,
        "menu_tools": None,
    }

    # The stranger only sees their own single invoice.
    stranger_body = _get_usage(client, stranger.id).json()
    assert stranger_body["invoices_count"] == 1 and stranger_body["has_group_order"] is False


def test_default_tax_profile_and_ticket_event(client, db_session):
    owner = models.User(name="Tolu", email="usage-tax@example.com")
    db_session.add(owner)
    db_session.flush()
    ticket = Product(user_id=owner.id, sku="T1", name="Gala ticket", selling_price=Decimal("5000"))
    db_session.add_all([ticket, TaxProfile(user_id=owner.id)])
    db_session.flush()
    db_session.add(TicketEvent(user_id=owner.id, product_id=ticket.id, starts_at=dt.datetime.now(dt.timezone.utc)))
    db_session.commit()

    body = _get_usage(client, owner.id).json()

    # A default (auto-created) tax profile does not count as filled in.
    assert body["tax_profile_set"] is False
    assert body["has_ticket_event"] is True


def _as(client, user_id: int, method: str, path: str, **kwargs):
    app.dependency_overrides[routes_auth.get_current_user_id] = lambda: user_id
    try:
        return getattr(client, method)(path, headers={"Authorization": "Bearer test"}, **kwargs)
    finally:
        app.dependency_overrides.pop(routes_auth.get_current_user_id, None)


def test_quotes_flag_and_menu_tools_choices(client, db_session):
    from app.models.job_models import Quote

    owner = models.User(name="Tunde", email="menu-owner@example.com", business_niche="retail")
    member = models.User(name="Helper", email="menu-member@example.com")
    db_session.add_all([owner, member])
    db_session.flush()
    team = Team(name="Tunde team", admin_user_id=owner.id)
    db_session.add(team)
    db_session.flush()
    db_session.add(TeamMember(user_id=member.id, team_id=team.id))
    db_session.add(Quote(
        user_id=owner.id, quote_number=1, customer_name="Buyer", total=Decimal("1000"), public_token="menu-quote",
    ))
    db_session.commit()

    usage = _get_usage(client, owner.id).json()
    assert usage["has_quotes"] is True and usage["menu_tools"] is None

    path = "/users/me/menu-tools"
    assert _as(client, owner.id, "put", path, json={"menu_tools": {"spa": True}}).status_code == 422
    assert _as(client, member.id, "put", path, json={"menu_tools": {"quotes": True}}).status_code == 403

    saved = _as(client, owner.id, "put", path, json={"menu_tools": {"job_cards": True, "board": False}})
    assert saved.status_code == 200 and saved.json()["menu_tools"] == {"job_cards": True, "board": False}
    assert _get_usage(client, member.id).json()["menu_tools"] == {"job_cards": True, "board": False}

    assert _as(client, owner.id, "put", "/users/me/niche", json={"niche": "hotel"}).status_code == 200
    assert _get_usage(client, owner.id).json()["menu_tools"] == {"job_cards": True, "board": False}

    cleared = _as(client, owner.id, "put", path, json={"menu_tools": {}})
    assert cleared.json()["menu_tools"] == {} and _get_usage(client, owner.id).json()["menu_tools"] is None
