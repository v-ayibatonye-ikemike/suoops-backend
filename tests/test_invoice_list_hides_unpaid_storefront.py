"""The seller's invoice list hides unpaid (abandoned) storefront orders but still
shows paid storefront orders and normal pending invoices."""

from __future__ import annotations

from decimal import Decimal

from app.models import models
from app.services.invoice_service import build_invoice_service


def _seed(db):
    seller = models.User(name="S", phone="+2349000123456", business_name="S Biz")
    db.add(seller)
    db.commit()
    db.refresh(seller)

    cust = models.Customer(name="C", phone="+2348120001234")
    db.add(cust)
    db.commit()
    db.refresh(cust)

    def mk(inv_id: str, channel: str | None, status: str):
        db.add(
            models.Invoice(
                invoice_id=inv_id,
                issuer_id=seller.id,
                customer_id=cust.id,
                amount=Decimal("1000"),
                status=status,
                invoice_type="revenue",
                channel=channel,
            )
        )

    mk("INV-NORMAL-PEND", None, "pending")
    mk("INV-SF-PEND", "storefront", "pending")
    mk("INV-SF-PAID", "storefront", "paid")
    db.commit()
    return seller


def test_list_hides_unpaid_storefront(db_session):
    seller = _seed(db_session)
    svc = build_invoice_service(db_session)
    invoices, total = svc.list_invoices(seller.id, limit=100)
    ids = {i.invoice_id for i in invoices}

    assert "INV-SF-PEND" not in ids  # abandoned storefront order is hidden
    assert "INV-SF-PAID" in ids  # paid storefront order shows
    assert "INV-NORMAL-PEND" in ids  # a normal pending invoice still shows
    # The total count also excludes the abandoned order.
    assert total == 2


def test_invoice_number_search_preserves_payment_id(db_session):
    seller = _seed(db_session)
    svc = build_invoice_service(db_session)
    original = db_session.query(models.Invoice).filter_by(invoice_id="INV-NORMAL-PEND").one()
    number = f"INV-{original.id:06d}"
    assert original.display_number == number
    rows, total = svc.list_invoices(seller.id, search=f"#{number}", limit=100)
    assert total == 1
    assert rows[0].invoice_id == "INV-NORMAL-PEND"


def test_list_can_be_filtered_to_storefront_orders(db_session, client, monkeypatch):
    from app.api.dependencies import get_data_owner_id
    from app.api.main import app
    from app.api.routes_auth import get_current_user_id

    seller = _seed(db_session)
    for dep in (get_current_user_id, get_data_owner_id):
        monkeypatch.setitem(app.dependency_overrides, dep, lambda: seller.id)
    body = client.get("/invoices/", params={"channel": "storefront"}).json()
    assert [i["invoice_id"] for i in body["items"]] == ["INV-SF-PAID"]
    assert body["total"] == 1
