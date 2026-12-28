from decimal import Decimal

from app.api import routes_testimonials
from app.models import models


def _seller(db, n, logo_url=None):
    user = models.User(name=f"Seller {n}", phone=f"+23481300000{n:02d}", business_name=f"Shop {n}", logo_url=logo_url)
    db.add(user)
    db.commit()
    return user


def _invoice(db, seller, n, invoice_type="revenue"):
    cust = models.Customer(name="Buyer", phone=f"+23481400000{n:02d}")
    db.add(cust)
    db.commit()
    db.add(
        models.Invoice(
            invoice_id=f"INV-PUB-{n}",
            issuer_id=seller.id,
            customer_id=cust.id,
            amount=Decimal("1000"),
            status="pending",
            invoice_type=invoice_type,
        )
    )
    db.commit()


def test_public_testimonials_re_sign_expired_logo(client, db_session, monkeypatch):
    stale = "https://bucket.s3.amazonaws.com/logos/user_1.png?X-Amz-Date=20260312T000000Z&X-Amz-Expires=3600"
    seller = _seller(db_session, 1, logo_url=stale)
    db_session.add(models.Testimonial(user_id=seller.id, text="Love it", rating=5, approved=True))
    db_session.commit()
    monkeypatch.setattr(
        routes_testimonials.s3_client,
        "refresh_presigned_url",
        lambda url, expires_in=None: "https://fresh.example/logo.png" if url == stale else url,
    )

    body = client.get("/public/testimonials").json()

    assert body[0]["logo_url"] == "https://fresh.example/logo.png"


def test_public_stats_counts_distinct_invoicing_businesses(client, db_session, monkeypatch):
    monkeypatch.setattr(routes_testimonials, "_stats_cache", {})
    a, b, c = (_seller(db_session, n) for n in (2, 3, 4))
    _invoice(db_session, a, 1)
    _invoice(db_session, a, 2)
    _invoice(db_session, b, 3)
    _invoice(db_session, c, 4, invoice_type="expense")
    _seller(db_session, 5)

    assert client.get("/public/stats").json() == {"businesses_invoicing": 2}
