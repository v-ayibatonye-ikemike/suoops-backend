import datetime as dt
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models import models
from app.models.job_models import JobCard, Quote
from app.services import business_niche, job_cards
from tests.test_storefront_checkout_safety import manual_store  # noqa: F401

JOB = {
    "customer_name": "Chidi Okafor", "customer_phone": "08031234567", "customer_email": "chidi@example.com",
    "item_type": "vehicle", "item_description": "Toyota Corolla 2012, silver",
    "identifiers": [{"name": "Plate number", "value": "abc-123 xy"}, {"name": "Mileage", "value": "120000"}],
    "complaint": "Brakes squeal", "condition_notes": "Scratch on rear bumper",
}
LINES = [
    {"description": "Brake pads", "kind": "parts", "quantity": 2, "unit_price": "15000"},
    {"description": "Brake service", "kind": "labour", "quantity": 1, "unit_price": "10000"},
    {"description": "Customer's own disc", "kind": "parts", "quantity": 1, "unit_price": "9999",
     "customer_supplied": True},
]


@pytest.fixture
def shop(manual_store, monkeypatch):  # noqa: F811
    owner, _, _, notify = manual_store
    monkeypatch.setattr(
        "app.services.notification_service.NotificationService.send_invoice_notification",
        AsyncMock(return_value={"email": True, "whatsapp": False}),
    )
    monkeypatch.setattr("app.workers.tasks.generate_invoice_pdf_async.delay", Mock())
    return owner, notify


def _as(monkeypatch, user_id):
    for dep in (get_current_user_id, get_data_owner_id):
        monkeypatch.setitem(app.dependency_overrides, dep, lambda: user_id)


def _job(client, **extra):
    response = client.post("/jobs", json=JOB | extra)
    assert response.status_code == 201, response.text
    return response.json()


def _sent_quote(client, **extra):
    quote = client.post("/quotes", json={"lines": LINES, **extra})
    assert quote.status_code == 201, quote.text
    sent = client.post(f"/quotes/{quote.json()['id']}/send", json={"notify": False})
    assert sent.status_code == 200, sent.text
    return sent.json()


def test_job_card_intake_tags_history_and_identifier_search(client, shop):
    first = _job(client)
    second = _job(client, item_description="Same car, second visit")
    assert (first["tag"], second["tag"]) == ("JC-0001", "JC-0002")
    assert first["customer_phone"] == "+2348031234567" and first["status"] == "received"
    assert [h["status"] for h in first["history"]] == ["received"]
    assert second["customer_previous_jobs"] == 1

    history = client.get("/jobs/history", params={"identifier": "ABC123XY"}).json()["items"]
    assert [job["id"] for job in history] == [second["id"], first["id"]]
    assert client.get("/jobs", params={"q": "abc 123"}).json()["total"] == 2
    assert client.get("/jobs", params={"q": "JC-2"}).json()["items"][0]["id"] == second["id"]
    assert client.get("/jobs/history", params={"phone": "0803 123 4567"}).json()["items"]


def test_status_rules_and_ready_notification(client, shop, db_session):
    _, notify = shop
    job = _job(client)
    bad = client.post(f"/jobs/{job['id']}/status", json={"status": "collected"})
    assert bad.status_code == 409
    for status in ("diagnosing", "in_progress"):
        assert client.post(f"/jobs/{job['id']}/status", json={"status": status}).status_code == 200
    blocked = client.post(f"/jobs/{job['id']}/status", json={"status": "ready"})
    assert blocked.status_code == 409 and "Create the invoice before handing over" in blocked.text
    assert client.post(f"/jobs/{job['id']}/invoice", json={}).status_code == 422  # nothing to invoice yet
    invoiced = client.post(f"/jobs/{job['id']}/invoice", json={"lines": LINES})
    assert invoiced.status_code == 200, invoiced.text
    assert invoiced.json()["invoice"]["paid"] is False
    ready = client.post(f"/jobs/{job['id']}/status", json={"status": "ready", "note": "Road tested"}).json()
    assert [h["status"] for h in ready["history"]][-1] == "ready" and ready["warning"] is None
    assert ready["history"][-1]["note"] == "Road tested"
    db_session.expire_all()
    assert db_session.get(JobCard, job["id"]).ready_notified_at is not None
    assert any("ready for collection" in str(call) for call in notify.call_args_list)
    counts = client.get("/jobs", params={"status": "all"}).json()["counts"]
    assert counts["ready"] == 1 and counts["received"] == 0


def test_invoice_this_job_and_unpaid_handover_warning(client, shop, db_session):
    owner, _ = shop
    job = _job(client)
    client.post(f"/jobs/{job['id']}/status", json={"status": "in_progress"})
    done = client.post(f"/jobs/{job['id']}/invoice", json={"lines": LINES}).json()
    assert done["invoice"]["amount"] == "40000.00" and done["status"] == "in_progress"
    assert done["quotes"][0]["status"] == "invoiced"
    assert "Invoice" in done["history"][-1]["note"]
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=done["invoice_id"]).one()
    assert invoice.issuer_id == owner.id and invoice.amount == Decimal("40000")
    assert client.post(f"/jobs/{job['id']}/invoice", json={"lines": LINES}).status_code == 409  # once only

    client.post(f"/jobs/{job['id']}/status", json={"status": "ready"})
    collected = client.post(f"/jobs/{job['id']}/status", json={"status": "collected"})
    assert collected.status_code == 200  # warned, not blocked
    assert done["invoice_id"] in collected.json()["warning"]
    assert "before the invoice was fully paid" in collected.json()["history"][-1]["note"]

    # Paid invoice: no warning. A cancelled invoice blocks the handover again.
    client.post(f"/jobs/{job['id']}/status", json={"status": "ready"})
    invoice.status = "paid"
    db_session.commit()
    assert client.post(f"/jobs/{job['id']}/status", json={"status": "collected"}).json()["warning"] is None
    other = _job(client)
    client.post(f"/jobs/{other['id']}/invoice", json={"lines": LINES[:1]})
    row = db_session.query(Quote).filter_by(job_id=other["id"]).one()
    row.invoice.status = "cancelled"
    db_session.commit()
    assert client.post(f"/jobs/{other['id']}/status", json={"status": "ready"}).status_code == 409
    assert client.get(f"/jobs/{other['id']}").json()["invoice"] is None


def test_job_invoice_uses_the_approved_quote(client, shop, db_session):
    job = _job(client)
    quote = client.post("/quotes", json={"job_id": job["id"], "lines": LINES}).json()
    client.post(f"/quotes/{quote['id']}/decision", json={"decision": "approved"})
    assert client.get(f"/jobs/{job['id']}").json()["approved_quote_id"] == quote["id"]
    done = client.post(f"/jobs/{job['id']}/invoice", json={})
    assert done.status_code == 200, done.text
    assert done.json()["invoice"]["quote_id"] == quote["id"] and done.json()["approved_quote_id"] is None
    assert client.post(f"/jobs/{job['id']}/status", json={"status": "ready"}).status_code == 200


def test_jobs_and_quotes_are_private_to_their_business(client, shop, db_session, monkeypatch):
    owner, _ = shop
    job = _job(client)
    quote = client.post("/quotes", json={"job_id": job["id"], "lines": LINES}).json()
    stranger = models.User(name="Other", email="other-shop@example.com", phone="+2348000000001")
    db_session.add(stranger)
    db_session.commit()
    _as(monkeypatch, stranger.id)
    assert client.get(f"/jobs/{job['id']}").status_code == 404
    assert client.post(f"/jobs/{job['id']}/status", json={"status": "diagnosing"}).status_code == 404
    assert client.get(f"/quotes/{quote['id']}").status_code == 404
    assert client.post(f"/quotes/{quote['id']}/invoice", json={}).status_code == 404
    assert client.get("/jobs/history", params={"identifier": "ABC123XY"}).json()["items"] == []
    assert client.post("/quotes", json={"job_id": job["id"], "lines": LINES}).status_code == 404
    assert client.get("/jobs").json()["total"] == 0


def test_public_job_page_shows_stage_without_private_details(client, shop):
    job = _job(client, promised_date=(dt.date.today() + dt.timedelta(days=3)).isoformat())
    client.post(f"/jobs/{job['id']}/notes", json={"note": "Owner owes us from last time"})
    token = job["public_url"].rsplit("/", 1)[1]
    response = client.get(f"/public/jobs/{token}")
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    body = response.json()
    assert body["tag"] == "JC-0001" and body["status"] == "received" and body["promised_date"]
    text = str(body)
    for secret in ("Chidi", "0803", "2348031234567", "chidi@example.com", "ABC", "squeal", "bumper", "owes"):
        assert secret not in text
    assert client.get("/public/jobs/" + "x" * 32).status_code == 404
    assert client.get("/public/jobs/short").status_code == 404


def test_quote_totals_customer_supplied_parts_are_free(client, shop):
    quote = client.post("/quotes", json={
        "customer_name": "Ada Event", "customer_phone": "08030000000", "lines": LINES,
        "valid_until": (dt.date.today() + dt.timedelta(days=7)).isoformat(),
    }).json()
    assert quote["number"] == "Q-0001" and quote["status"] == "draft"
    assert Decimal(quote["total"]) == Decimal("40000")
    assert quote["lines"][2]["unit_price"] == "0.00" and quote["lines"][2]["customer_supplied"] is True
    assert quote["totals"] == {"parts": "30000.00", "labour": "10000.00", "other": "0.00"}
    assert client.post("/quotes", json={"lines": LINES}).status_code == 422  # no customer
    free = [{"description": "Own part", "unit_price": "0", "customer_supplied": True}]
    free_quote = client.post("/quotes", json={"customer_name": "A", "lines": free})
    assert free_quote.status_code == 201 and Decimal(free_quote.json()["total"]) == 0


def test_customer_approves_on_link_and_job_moves_to_work(client, shop, db_session):
    owner, notify = shop
    job = _job(client)
    client.post(f"/jobs/{job['id']}/status", json={"status": "diagnosing"})
    quote = client.post("/quotes", json={"job_id": job["id"], "lines": LINES}).json()
    token = quote["public_url"].rsplit("/", 1)[1]
    assert client.get(f"/public/quotes/{token}").status_code == 404  # drafts are not visible
    assert client.post(f"/public/quotes/{token}/approve", json={}).status_code == 404

    sent = client.post(f"/quotes/{quote['id']}/send", json={"notify": False}).json()
    assert sent["status"] == "sent" and token in sent["share_text"]
    assert client.get(f"/jobs/{job['id']}").json()["status"] == "awaiting_approval"

    public = client.get(f"/public/quotes/{token}").json()
    assert public["can_decide"] and public["customer_first_name"] == "Chidi"
    assert "0803" not in str(public) and "chidi@example.com" not in str(public)
    assert client.get(f"/public/jobs/{job['public_url'].rsplit('/', 1)[1]}").json()["quote_url"].endswith(token)

    approved = client.post(f"/public/quotes/{token}/approve", json={"note": "Go ahead"})
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert client.post(f"/public/quotes/{token}/decline", json={}).status_code == 409
    detail = client.get(f"/quotes/{quote['id']}").json()
    assert detail["decided_by"] == "customer" and detail["decided_at"] and detail["decision_note"] == "Go ahead"
    job_now = client.get(f"/jobs/{job['id']}").json()
    assert job_now["status"] == "in_progress"
    assert "approved by the customer" in job_now["history"][-1]["note"]
    assert any("approved quote Q-0001" in str(call) for call in notify.call_args_list)


def test_decline_and_expiry(client, shop, db_session):
    quote = _sent_quote(client, customer_name="Bola")
    token = quote["public_url"].rsplit("/", 1)[1]
    assert client.post(f"/public/quotes/{token}/decline", json={}).json()["status"] == "declined"
    assert client.post(f"/quotes/{quote['id']}/invoice", json={}).status_code == 409

    old = _sent_quote(client, customer_name="Tunde")
    row = db_session.get(Quote, old["id"])
    row.valid_until = job_cards.lagos_today() - dt.timedelta(days=1)
    db_session.commit()
    old_token = old["public_url"].rsplit("/", 1)[1]
    assert client.get(f"/public/quotes/{old_token}").json()["status"] == "expired"
    assert client.post(f"/public/quotes/{old_token}/approve", json={}).status_code == 409
    assert client.post(f"/quotes/{old['id']}/send", json={"notify": False}).status_code == 409
    assert client.get("/quotes", params={"status": "expired"}).json()["total"] == 1


def test_approved_quote_becomes_invoice_once(client, shop, db_session):
    owner, _ = shop
    job = _job(client)
    quote = client.post("/quotes", json={"job_id": job["id"], "lines": LINES, "notes": "Warranty 3 months"}).json()
    assert client.post(f"/quotes/{quote['id']}/invoice", json={}).status_code == 409  # not approved yet
    client.post(f"/quotes/{quote['id']}/decision", json={"decision": "approved"})
    converted = client.post(f"/quotes/{quote['id']}/invoice", json={})
    assert converted.status_code == 200, converted.text
    body = converted.json()
    assert body["status"] == "invoiced" and body["invoice_id"]
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=body["invoice_id"]).one()
    assert invoice.issuer_id == owner.id and invoice.amount == Decimal("40000")
    assert sorted((line.description, line.quantity, line.unit_price) for line in invoice.lines) == [
        ("Labour: Brake service", 1, Decimal("10000")),
        ("Parts (customer's own): Customer's own disc", 1, Decimal("0")),
        ("Parts: Brake pads", 2, Decimal("15000")),
    ]
    assert "JC-0001" in invoice.notes and "Customer's own disc" not in invoice.notes
    assert "Invoice" in client.get(f"/jobs/{job['id']}").json()["history"][-1]["note"]
    assert client.post(f"/quotes/{quote['id']}/invoice", json={}).status_code == 409
    assert client.patch(f"/quotes/{quote['id']}", json={"notes": "x"}).status_code == 409


def test_quote_to_invoice_with_deposit(client, shop, db_session):
    quote = client.post("/quotes", json={
        "customer_name": "Ngozi Events", "customer_email": "ngozi@example.com", "lines": LINES,
    }).json()
    client.post(f"/quotes/{quote['id']}/decision", json={"decision": "approved"})
    too_big = client.post(f"/quotes/{quote['id']}/invoice", json={"deposit_amount": "39950"})
    assert too_big.status_code == 400
    assert client.get(f"/quotes/{quote['id']}").json()["status"] == "approved"
    converted = client.post(f"/quotes/{quote['id']}/invoice", json={"deposit_amount": "15000"})
    assert converted.status_code == 200, converted.text
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=converted.json()["invoice_id"]).one()
    assert invoice.amount == Decimal("15000")
    order = db_session.get(models.StorefrontRequest, converted.json()["storefront_request_id"])
    assert order.source == "seller" and order.order_total == Decimal("40000")
    assert order.deposit_amount == Decimal("15000") and order.invoice_id == invoice.id


def test_team_member_can_update_jobs_and_staff_is_validated(client, shop, db_session, monkeypatch):
    from app.models.team_models import Team, TeamMember

    owner, _ = shop
    member = models.User(name="Kunle", email="kunle@example.com", phone="+2348000000002")
    db_session.add(member)
    db_session.flush()
    team = Team(name="Shop", admin_user_id=owner.id)
    db_session.add(team)
    db_session.flush()
    db_session.add(TeamMember(user_id=member.id, team_id=team.id))
    db_session.commit()
    assert client.post("/jobs", json=JOB | {"assigned_user_id": 999999}).status_code == 422
    job = _job(client, assigned_user_id=member.id)
    assert job["assigned_name"] == "Kunle"
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: member.id)
    moved = client.post(f"/jobs/{job['id']}/status", json={"status": "diagnosing"}).json()
    assert moved["history"][-1]["by"] == "Kunle"


def test_photos_are_reencoded_and_capped(client, shop):
    from tests.test_storefront_checkout_safety import _photo

    job = _job(client)
    added = client.post(f"/jobs/{job['id']}/photos", json={"photo": _photo("red")})
    assert added.status_code == 201, added.text
    photo = client.get(f"/jobs/{job['id']}/photos/{added.json()['id']}").json()
    assert photo["content_type"] == "image/webp" and photo["photo"]
    assert client.post(f"/jobs/{job['id']}/photos", json={"photo": "bm90IGFuIGltYWdl"}).status_code == 422
    for _ in range(job_cards.MAX_PHOTOS - 1):
        client.post(f"/jobs/{job['id']}/photos", json={"photo": _photo("blue")})
    assert client.post(f"/jobs/{job['id']}/photos", json={"photo": _photo("blue")}).status_code == 409
    assert client.delete(f"/jobs/{job['id']}/photos/{added.json()['id']}").json() == {"deleted": True}


@pytest.mark.parametrize("name, expected", [
    ("Mechanic workshop brake pad change", "auto_repair"),
    ("Phone repair and screen replacement", "device_repair"),
    ("Cobbler shoe repair", "shoes_leather"),
])
def test_repair_niches_are_suggested(db_session, name, expected):
    from app.models.inventory_models import Product

    owner = models.User(name="N", email=f"niche-{expected}@example.com")
    db_session.add(owner)
    db_session.flush()
    db_session.add(Product(user_id=owner.id, sku="N1", name=name, selling_price=1, fulfilment_type="service"))
    db_session.commit()
    assert business_niche.suggest(db_session, owner.id) == expected
    assert expected in business_niche.NICHES


def test_every_job_invoice_is_sent_to_the_buyer(client, shop, db_session):
    from app.services.notification_service import NotificationService

    walk_in = client.post("/quotes", json={"customer_name": "Cash buyer", "lines": LINES}).json()
    client.post(f"/quotes/{walk_in['id']}/decision", json={"decision": "approved"})
    silent = client.post(f"/quotes/{walk_in['id']}/invoice", json={})
    assert silent.status_code == 422 and "WhatsApp number or email" in silent.text
    assert client.get(f"/quotes/{walk_in['id']}").json()["status"] == "approved"

    job = _job(client, customer_phone=None, customer_email=None)
    assert client.post(f"/jobs/{job['id']}/invoice", json={"lines": LINES}).status_code == 422
    sent = client.post(f"/jobs/{job['id']}/invoice", json={"lines": LINES, "customer_email": "cash@example.com"})
    assert sent.status_code == 200, sent.text
    assert sent.json()["customer_email"] == "cash@example.com"
    assert sent.json()["delivery_status"]["email"] == "accepted"
    send = NotificationService.send_invoice_notification
    assert send.await_args.kwargs["customer_email"] == "cash@example.com"
    assert send.await_args.kwargs["invoice"].invoice_id == sent.json()["invoice_id"]
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=sent.json()["invoice_id"]).one()
    assert {line.description for line in invoice.lines} >= {"Parts (customer's own): Customer's own disc"}


def test_job_invoices_always_pay_the_fee(client, shop, db_session):
    from app.models.integrity_models import WalletEntry
    from app.utils.feature_gate import platform_fee_kobo

    owner, _ = shop
    fee = platform_fee_kobo(Decimal("40000"), "manual")
    preview = client.get("/quotes/invoice-fee", params={"amount": "40000"}).json()
    assert preview["kobo"] == fee and preview["paid_from"] == "wallet" and "₦0" in preview["note"]
    free = [{"description": "Free check", "kind": "labour", "unit_price": "0"}]
    job = _job(client)

    before = db_session.get(models.User, owner.id).wallet_balance_kobo
    made = client.post(f"/jobs/{job['id']}/invoice", json={"lines": LINES + free})
    assert made.status_code == 200, made.text
    assert made.json()["invoice_fee"]["kobo"] == fee
    assert made.json()["invoice"]["fee"] == {"kobo": fee, "naira": str(Decimal(fee) / 100), "paid_from": "wallet"}
    db_session.expire_all()
    assert db_session.get(models.User, owner.id).wallet_balance_kobo == before - fee
    invoice_id = made.json()["invoice_id"]
    assert db_session.query(WalletEntry).filter_by(reference=invoice_id, kind="invoice_fee").one().amount_kobo == -fee

    # Cancelling never refunds the fee.
    assert client.patch(f"/invoices/{invoice_id}", json={"status": "cancelled"}).status_code == 200
    db_session.expire_all()
    assert db_session.get(models.User, owner.id).wallet_balance_kobo == before - fee

    # An empty wallet blocks the invoice instead of skipping the fee.
    db_session.get(models.User, owner.id).wallet_balance_kobo = 0
    db_session.commit()
    blocked = client.post(f"/jobs/{job['id']}/invoice", json={"lines": LINES})
    assert blocked.status_code >= 400
    assert client.get(f"/jobs/{job['id']}").json()["invoice"] is None


def test_free_and_small_jobs_are_invoiced_with_the_minimum_fee(client, shop, db_session):
    from app.models.integrity_models import WalletEntry
    from app.utils.feature_gate import MANUAL_INVOICE_MIN_FEE_KOBO

    owner, _ = shop
    preview = client.get("/quotes/invoice-fee", params={"amount": "0"}).json()
    assert preview["kobo"] == MANUAL_INVOICE_MIN_FEE_KOBO and preview["paid_from"] == "wallet"

    # A fully free job: ₦0 invoice, minimum fee from the wallet, then it can be handed over.
    job = _job(client)
    before = db_session.get(models.User, owner.id).wallet_balance_kobo
    free = [{"description": "Warranty recheck", "kind": "labour", "unit_price": "0"}]
    made = client.post(f"/jobs/{job['id']}/invoice", json={"lines": free})
    assert made.status_code == 200, made.text
    invoice_id = made.json()["invoice_id"]
    assert made.json()["invoice_fee"]["kobo"] == MANUAL_INVOICE_MIN_FEE_KOBO
    db_session.expire_all()
    assert db_session.get(models.User, owner.id).wallet_balance_kobo == before - MANUAL_INVOICE_MIN_FEE_KOBO
    entry = db_session.query(WalletEntry).filter_by(reference=invoice_id, kind="invoice_fee").one()
    assert entry.amount_kobo == -MANUAL_INVOICE_MIN_FEE_KOBO
    invoice = db_session.query(models.Invoice).filter_by(invoice_id=invoice_id).one()
    assert invoice.amount == 0 and invoice.platform_fee_kobo == MANUAL_INVOICE_MIN_FEE_KOBO
    assert client.post(f"/jobs/{job['id']}/status", json={"status": "ready", "notify": False}).status_code == 200
    collected = client.post(f"/jobs/{job['id']}/status", json={"status": "collected"})
    assert collected.status_code == 200 and collected.json()["warning"] is None

    # Under ₦100 with online payments on: still invoiced, as a manual invoice with the minimum wallet fee.
    user = db_session.get(models.User, owner.id)
    user.online_terms_v1_at, user.online_payments_opt_in = dt.datetime.now(dt.UTC), True
    user.account_name = user.account_name or "Shop"
    db_session.commit()
    assert user.online_payments_active
    small = client.post("/quotes", json={"customer_name": "B", "customer_email": "b@example.com",
                                         "lines": [{"description": "Lace", "unit_price": "50"}]}).json()
    client.post(f"/quotes/{small['id']}/decision", json={"decision": "approved"})
    converted = client.post(f"/quotes/{small['id']}/invoice", json={})
    assert converted.status_code == 200, converted.text
    row = db_session.query(models.Invoice).filter_by(invoice_id=converted.json()["invoice_id"]).one()
    assert row.amount == Decimal("50") and row.online_fee_kobo is None
    assert row.platform_fee_kobo == MANUAL_INVOICE_MIN_FEE_KOBO

    # The normal invoice form keeps its minimum; the job-only flag can't be smuggled in.
    plain = {"amount": "50", "customer_name": "C", "below_minimum_sale": True,
             "lines": [{"description": "x", "quantity": 1, "unit_price": "50"}]}
    assert client.post("/invoices/", json=plain).status_code in (400, 422)


def test_handover_without_invoice_is_refused_by_the_route(client, shop, db_session):
    job = _job(client)
    row = db_session.get(JobCard, job["id"])
    row.status = "ready"  # e.g. a legacy job already marked ready before the invoice rule
    db_session.commit()
    collected = client.post(f"/jobs/{job['id']}/status", json={"status": "collected"})
    assert collected.status_code == 409 and "Create the invoice before handing over" in collected.text
    assert client.get(f"/jobs/{job['id']}").json()["status"] == "ready"
