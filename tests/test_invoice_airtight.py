"""Every sale goes through a fee-bearing invoice, and the fee can't be dodged or recovered."""

from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.exceptions import InvoiceBalanceExhaustedError
from app.models import models
from app.models.integrity_models import WalletEntry
from app.models.inventory_schemas import StockAdjustmentCreate
from app.services import storefront_orders
from app.services.invoice_service import build_invoice_service
from app.utils.feature_gate import platform_fee_kobo
from tests.test_storefront_checkout_safety import manual_store as manual_store  # noqa: F401


def _user(db, wallet_kobo=0, online=False, email="seller@example.test"):
    user = models.User(name="Seller", email=email, wallet_balance_kobo=wallet_kobo)
    if online:
        user.online_payments_opt_in = True
        user.online_terms_v1_at = models.utcnow()
        user.bank_name, user.account_number, user.account_name = "Bank", "0123456789", "Seller"
    db.add(user)
    db.commit()
    return user


def _create(db, user, amount, lines=None):
    return build_invoice_service(db).create_invoice(user.id, {
        "invoice_type": "revenue", "amount": amount, "currency": "NGN",
        "customer_name": "Buyer", "customer_phone": "+2348011112222",
        "lines": lines or [{"description": "Order", "quantity": 1, "unit_price": amount}],
    })


def test_manual_stock_out_cannot_be_recorded_as_a_sale():
    with pytest.raises(ValidationError, match="invoice"):
        StockAdjustmentCreate(product_id=1, quantity=-2, movement_type="sale", reason="Sold to walk-in")
    assert StockAdjustmentCreate(product_id=1, quantity=-2, reason="Stock count").movement_type == "adjustment"


def test_whatsapp_reply_cannot_change_an_issued_invoice_amount(db_session):
    from app.bot.inline_edit import try_handle_inline_edit

    user = _user(db_session, wallet_kobo=10_000)
    invoice = _create(db_session, user, 1000)
    sent = []
    client = SimpleNamespace(send_text=lambda to, text: sent.append(text))
    assert try_handle_inline_edit(db_session, client, "+2348000000000", "make it 500000", issuer_id=user.id)
    db_session.refresh(invoice)
    assert invoice.amount == Decimal("1000") and "can't change" in sent[0]


def test_fee_is_charged_on_the_items_value_not_a_lower_amount(db_session):
    user = _user(db_session, wallet_kobo=10_000)
    lines = [{"description": "Generator", "quantity": 1, "unit_price": 1_000_000}]
    with pytest.raises(InvoiceBalanceExhaustedError):
        _create(db_session, user, 100, lines=lines)
    db_session.rollback()
    user.wallet_balance_kobo = 20_000
    db_session.commit()
    invoice = _create(db_session, user, 100, lines=lines)
    assert invoice.platform_fee_kobo == 20_000 and user.wallet_balance_kobo == 0


def _storefront_invoice(db, user, amount=Decimal("10000")):
    customer = models.Customer(name="Buyer")
    db.add(customer)
    db.flush()
    invoice = models.Invoice(
        invoice_id="INV-STORE-1", issuer_id=user.id, customer_id=customer.id, amount=amount, currency="NGN",
        invoice_type="revenue", status="pending", channel="storefront",
        platform_fee_kobo=platform_fee_kobo(amount, channel="storefront"),
    )
    db.add(invoice)
    db.commit()
    return invoice


def test_storefront_checkout_settled_offline_pays_the_checkout_fee(db_session):
    user = _user(db_session, wallet_kobo=100_000)
    invoice = _storefront_invoice(db_session, user)
    service = build_invoice_service(db_session)
    with pytest.raises(ValueError, match="online payment"):
        service.confirm_transfer(invoice.invoice_id)  # no "I've paid" bypass of the checkout fee
    locked = invoice.platform_fee_kobo
    assert locked > platform_fee_kobo(invoice.amount, channel="manual")
    service.update_status(user.id, invoice.invoice_id, "paid")
    db_session.refresh(user)
    assert user.wallet_balance_kobo == 100_000 - locked
    assert db_session.query(WalletEntry).filter_by(reference=invoice.invoice_id).one().amount_kobo == -locked


def test_deposit_order_cannot_be_handed_over_before_the_balance_is_invoiced():
    deposit_paid = SimpleNamespace(status="paid")
    request = SimpleNamespace(
        status="invoiced", fulfilment_status=None, fulfilment_method="delivery",
        deposit_amount=Decimal("5000"), balance_invoice=None, source="storefront", invoice_id=1,
    )
    assert storefront_orders.next_statuses(request, deposit_paid) == ["preparing"]
    request.balance_invoice = SimpleNamespace(status="pending")
    assert storefront_orders.next_statuses(request, deposit_paid) == ["preparing", "out_for_delivery", "completed"]


def test_cancelling_a_manual_invoice_never_refunds_its_fee(db_session):
    user = _user(db_session, wallet_kobo=10_000)
    invoice = _create(db_session, user, 1000)
    build_invoice_service(db_session).update_status(user.id, invoice.invoice_id, "cancelled")
    db_session.refresh(user)
    assert user.wallet_balance_kobo == 5_000
    assert [e.amount_kobo for e in db_session.query(WalletEntry).filter_by(reference=invoice.invoice_id)] == [-5_000]


def test_cancelling_an_issued_online_invoice_still_costs_its_fee(db_session):
    user = _user(db_session, wallet_kobo=0, online=True)
    invoice = _create(db_session, user, 1000)
    assert invoice.online_fee_kobo is not None and user.wallet_balance_kobo == 0
    service = build_invoice_service(db_session)
    with pytest.raises(ValueError, match="Top up"):
        service.update_status(user.id, invoice.invoice_id, "cancelled")
    db_session.rollback()
    assert db_session.get(models.Invoice, invoice.id).status == "pending"
    user.wallet_balance_kobo = 7_000
    db_session.commit()
    cancelled = service.update_status(user.id, invoice.invoice_id, "cancelled")
    db_session.refresh(user)
    assert cancelled.status == "cancelled" and cancelled.platform_fee_kobo == 5_000
    assert user.wallet_balance_kobo == 2_000


# ── Storefront requests arrive with a free draft invoice ─────────────────────


@pytest.fixture
def store(request, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "app.services.notification_service.NotificationService.send_invoice_notification",
        AsyncMock(return_value={"email": True, "whatsapp": False}),
    )
    return request.getfixturevalue("manual_store")


def _draft(client):
    from tests.test_storefront_checkout_safety import INBOX

    (item,) = client.get(INBOX).json()["items"]
    return item


def test_store_request_gets_a_free_draft_that_one_tap_issues_with_the_fee(client, db_session, store):
    from tests.test_storefront_checkout_safety import INBOX, REQUESTS

    owner, _, payload, _ = store
    assert client.post(REQUESTS, json=payload).status_code == 201
    item = _draft(client)
    assert item["draft_invoice"]["amount"] == "18000.00" and item["draft_invoice"]["fee_kobo"] == 5_000
    assert item["expires_at"]
    db_session.refresh(owner)
    assert owner.wallet_balance_kobo == 20_000 and db_session.query(models.Invoice).count() == 0
    issue = f"{INBOX}/{item['id']}/issue"
    assert client.post(issue, json={"expected_fee_kobo": 4_000}).status_code == 409
    issued = client.post(issue, json={"expected_fee_kobo": 5_000})
    assert issued.status_code == 200, issued.text
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=issued.json()["invoice_id"]).one()
    assert invoice.amount == Decimal("18000") and invoice.platform_fee_kobo == 5_000
    db_session.refresh(owner)
    row = db_session.get(models.StorefrontRequest, item["id"])
    assert owner.wallet_balance_kobo == 15_000 and row.status == "invoiced" and row.draft_invoice is None
    assert client.post(issue, json={}).status_code == 404  # issued once


def test_declining_a_request_deletes_its_draft_without_a_fee(client, db_session, store):
    from tests.test_storefront_checkout_safety import INBOX, REQUESTS

    owner, _, payload, _ = store
    client.post(REQUESTS, json=payload)
    item = _draft(client)
    assert client.delete(f"{INBOX}/{item['id']}").status_code == 204
    row = db_session.get(models.StorefrontRequest, item["id"])
    db_session.refresh(owner)
    assert row.status == "declined" and row.draft_invoice is None and owner.wallet_balance_kobo == 20_000
    assert client.post(f"{INBOX}/{item['id']}/issue", json={}).status_code == 404


def test_unissued_requests_get_a_reminder_then_expire(client, db_session, store):
    import datetime as dt

    from tests.test_storefront_checkout_safety import REQUESTS

    owner, _, payload, notify = store
    client.post(REQUESTS, json=payload)
    client.post(REQUESTS, json={**payload, "customer_email": "late@example.com"})
    now = models.utcnow()
    for row in db_session.query(models.StorefrontRequest):
        row.created_at = now - dt.timedelta(hours=73 if row.customer_email == "late@example.com" else 13)
    db_session.commit()
    notify.reset_mock()
    stats = storefront_orders.send_reminders(db_session, now)
    assert stats["expired"] == 1 and stats["seller_digests"] == 1
    sent = {call.args[0]: call.args[-1] for call in notify.call_args_list}
    assert "Issue the invoice or the order expires" in sent[owner.email]
    assert "expired" in sent["late@example.com"]
    rows = {row.status: row for row in db_session.query(models.StorefrontRequest)}
    assert set(rows) == {"pending", "expired"} and rows["expired"].draft_invoice is None
    assert rows["pending"].draft_invoice is not None
    db_session.refresh(owner)
    assert owner.wallet_balance_kobo == 20_000
