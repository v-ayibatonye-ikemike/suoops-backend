import datetime as dt
from decimal import Decimal

from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models import models

UTC = dt.timezone.utc
INSIDE, OUTSIDE = dt.datetime(2026, 11, 10, 12, tzinfo=UTC), dt.datetime(2026, 10, 30, 12, tzinfo=UTC)


def _window(*_):
    return {
        "period": "month", "complete": True, "title": "November 2026", "dates": "1 Nov – 30 Nov 2026",
        "start": dt.datetime(2026, 11, 1, tzinfo=UTC), "end": dt.datetime(2026, 12, 1, tzinfo=UTC),
    }


def test_business_shares_only_its_own_customer_facing_numbers(client, db_session, monkeypatch):
    shop = models.User(name="Ada Obi", business_name="Ada's Cakes", phone="+2348000000101",
                       storefront_slug="adas-cakes")
    other = models.User(name="Other", phone="+2348000000102")
    db_session.add_all([shop, other])
    db_session.flush()
    ada, bola = models.Customer(name="Ada"), models.Customer(name="Bola")
    db_session.add_all([ada, bola])
    db_session.flush()

    count = 0

    def invoice(user, customer, **fields):
        nonlocal count
        count += 1
        values = {"invoice_type": "revenue", "status": "pending", "created_at": INSIDE, **fields}
        row = models.Invoice(invoice_id=f"INV-BIZ-SHARE-{count}", issuer_id=user.id, customer_id=customer.id, **values)
        db_session.add(row)
        db_session.flush()
        return row

    invoice(shop, ada, amount=Decimal("50000"), status="paid", paid_at=INSIDE)
    invoice(shop, bola, amount=Decimal("20000"))
    invoice(shop, ada, amount=Decimal("8000"), status="paid", paid_at=OUTSIDE, created_at=OUTSIDE)
    invoice(shop, bola, amount=Decimal("6000"), status="paid", paid_at=INSIDE, payment_review_status="rejected")
    online = invoice(shop, ada, amount=Decimal("9000"), channel="storefront", status="paid", paid_at=INSIDE)
    accepted = invoice(shop, bola, amount=Decimal("4000"), channel="storefront")
    invoice(shop, ada, amount=Decimal("3000"), invoice_type="expense", status="paid", due_date=INSIDE)
    invoice(other, ada, amount=Decimal("900000"), status="paid", paid_at=INSIDE)

    def request(**fields):
        db_session.add(models.StorefrontRequest(user_id=shop.id, customer_name="Buyer", amount=Decimal("4000"),
                                                lines=[], created_at=INSIDE, **fields))

    request(status="invoiced", invoice_id=accepted.id)
    request(status="invoiced", duration_minutes=60)
    request(status="declined")
    request(status="pending")
    db_session.commit()
    assert online.id

    monkeypatch.setattr("app.api.routes_admin_share.share_window", _window)
    app.dependency_overrides[get_current_user_id] = lambda: shop.id
    try:
        body = client.get("/analytics/share?period=month&which=last").json()
        shop.flagged_for_review = True
        db_session.commit()
        blocked = client.get("/analytics/share")
    finally:
        app.dependency_overrides.pop(get_current_user_id, None)

    assert (body["logo"], body["brand_color"]) == (None, None)
    assert (body["business_name"], body["store_url"], body["title"]) == (
        "Ada's Cakes", "https://suoops.com/store/adas-cakes", "November 2026")
    # Expenses and the rejected payment are left out; the accepted order isn't counted twice.
    assert body["metrics"] == {
        "paid_value": 59000.0, "invoices": 5, "customers": 2, "orders": 2, "bookings": 1, "receipts": 2,
    }
    assert blocked.status_code == 403


def test_logo_is_inlined_and_its_main_colour_becomes_the_brand_colour(monkeypatch):
    import io

    from PIL import Image

    from app.services.business_share import brand_assets
    from app.storage.s3_client import s3_client

    logo = Image.new("RGB", (400, 400), "white")
    logo.paste((200, 30, 60), (100, 100, 300, 300))
    logo.paste((20, 20, 20), (0, 0, 40, 40))
    raw = io.BytesIO()
    logo.save(raw, "PNG")
    monkeypatch.setattr(s3_client, "extract_key_from_url", lambda url: "logos/1.png")
    monkeypatch.setattr(s3_client, "download_bytes", lambda key: raw.getvalue())

    data_url, colour = brand_assets("https://bucket.example/logos/1.png")
    assert data_url.startswith("data:image/png;base64,")
    # White background and black text are ignored; the red block wins.
    rgb = [int(colour[i:i + 2], 16) for i in (1, 3, 5)]
    assert all(abs(a - b) <= 4 for a, b in zip(rgb, (200, 30, 60), strict=True))
    monkeypatch.setattr(s3_client, "download_bytes", lambda key: b"not an image")
    assert brand_assets("https://bucket.example/logos/1.png") == (None, None)
    assert brand_assets(None) == (None, None)
