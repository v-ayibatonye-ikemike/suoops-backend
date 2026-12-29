import csv
import io
import zipfile
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models.models import Customer, Invoice, InvoicePayment, StorefrontRequest, User
from app.models.team_models import Team, TeamMember
from app.services.records_export import safe_cell
from app.services.tax_reporting.computations import compute_expenses_by_date_range


@pytest.fixture
def setup(db_session, monkeypatch):
    owner = User(name="Owner", phone="+2348111111111", business_name="Ada Bakes")
    other = User(name="Other", phone="+2348222222222")
    cust = Customer(name="=HYPERLINK(\"x\")", phone="+2348033333333")
    db_session.add_all([owner, other, cust])
    db_session.commit()
    sale = Invoice(invoice_id="INV-SALE-1", issuer_id=owner.id, customer_id=cust.id, amount=Decimal("20000"),
                   status="paid", invoice_type="revenue")
    balance = Invoice(invoice_id="INV-BAL-1", issuer_id=owner.id, customer_id=cust.id, amount=Decimal("30000"),
                      status="pending", invoice_type="revenue")
    foreign = Invoice(invoice_id="INV-OTHER-1", issuer_id=other.id, customer_id=cust.id, amount=Decimal("999"),
                      status="paid", invoice_type="revenue")
    db_session.add_all([sale, balance, foreign])
    db_session.commit()
    db_session.add_all([
        StorefrontRequest(user_id=owner.id, customer_name="Bola", amount=Decimal("50000"), lines=[
            {"description": "Cake", "quantity": 1, "unit_price": 50000}], status="invoiced",
            invoice_id=sale.id, balance_invoice_id=balance.id, deposit_amount=Decimal("20000"),
            order_total=Decimal("50000"), tracking_token="secret-token-123", fulfilment_status="preparing"),
        InvoicePayment(invoice_id=balance.id, issuer_id=owner.id, amount=Decimal("5000"), note="@part"),
    ])
    db_session.commit()
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: owner.id)
    return TestClient(app), db_session, owner, other


def _expense(client, **extra):
    body = {"amount": "4000", "expense_date": date.today().isoformat(), "category": "transport",
            "description": "Fuel", **extra}
    return client.post("/expenses/", json=body)


def test_link_expense_to_order_profit_and_tax_unchanged(setup):
    client, db, owner, _ = setup
    today = date.today()
    resp = _expense(client, linked_invoice_id="INV-SALE-1")
    assert resp.status_code == 201, resp.text
    assert resp.json()["linked_invoice_id"] == "INV-SALE-1"
    before = compute_expenses_by_date_range(db, owner.id, today, today)

    # Cost added from the balance invoice counts toward the same deposit order.
    added = client.post("/order-costs/INV-BAL-1", json={
        "amount": "1500", "expense_date": today.isoformat(), "category": "supplies", "description": "Box"})
    assert added.status_code == 201, added.text
    profit = client.get("/order-costs/INV-SALE-1").json()
    assert sorted(profit["invoice_ids"]) == ["INV-BAL-1", "INV-SALE-1"]
    assert Decimal(profit["revenue"]) == Decimal("50000")
    assert Decimal(profit["costs_total"]) == Decimal("5500")
    assert Decimal(profit["profit"]) == Decimal("44500")
    assert compute_expenses_by_date_range(db, owner.id, today, today) == before + Decimal("1500")

    # Relinking/unlinking never changes the tax total.
    expense_id = resp.json()["id"]
    assert client.put(f"/expenses/{expense_id}", json={"linked_invoice_id": None}).json()["linked_invoice_id"] is None
    assert compute_expenses_by_date_range(db, owner.id, today, today) == before + Decimal("1500")
    assert Decimal(client.get("/order-costs/INV-SALE-1").json()["costs_total"]) == Decimal("1500")


def test_cannot_link_to_other_owners_or_expense_invoice(setup):
    client, *_ = setup
    assert _expense(client, linked_invoice_id="INV-OTHER-1").status_code == 404
    assert client.get("/order-costs/INV-OTHER-1").status_code == 404
    expense = _expense(client).json()
    exp_public = client.get(f"/expenses/{expense['id']}")
    assert exp_public.status_code == 200
    assert client.put(f"/expenses/{expense['id']}", json={"linked_invoice_id": "INV-OTHER-1"}).status_code == 404
    names = [c["invoice_id"] for c in client.get("/order-costs/candidates?q=INV").json()]
    assert "INV-OTHER-1" not in names and "INV-SALE-1" in names


def _read_zip(content: bytes) -> dict[str, list[dict]]:
    zf = zipfile.ZipFile(io.BytesIO(content))
    out = {}
    for name in zf.namelist():
        if name.endswith(".csv"):
            out[name] = list(csv.DictReader(io.StringIO(zf.read(name).decode("utf-8-sig"))))
    out["README.txt"] = zf.read("README.txt").decode()
    return out


def test_records_export_zip(setup):
    client, *_ = setup
    _expense(client, linked_invoice_id="INV-SALE-1", merchant="+Fuel station")
    resp = client.get("/records/export")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/zip"
    files = _read_zip(resp.content)
    assert "Your records are yours" in files["README.txt"]
    invoices = {row["invoice_id"] for row in files["invoices.csv"]}
    assert invoices == {"INV-SALE-1", "INV-BAL-1"}
    assert files["customers.csv"][0]["name"].startswith("'=")
    assert files["payments.csv"][0]["note"] == "'@part"
    order = files["orders.csv"][0]
    assert order["fulfilment_stage"] == "preparing" and order["balance_invoice_number"]
    assert "secret-token-123" not in resp.content.decode("latin-1")
    expense = files["expenses.csv"][0]
    assert expense["merchant"] == "'+Fuel station" and expense["linked_invoice_number"]


def test_records_export_forbidden_for_team_member(setup):
    client, db, owner, other = setup
    team = Team(name="Shop", admin_user_id=owner.id)
    db.add(team)
    db.flush()
    db.add(TeamMember(user_id=other.id, team_id=team.id))
    db.commit()
    app.dependency_overrides[get_current_user_id] = lambda: other.id
    assert client.get("/records/export").status_code == 403


def test_safe_cell_keeps_numbers():
    assert safe_cell(Decimal("-5")) == Decimal("-5")
    assert safe_cell("-5") == "'-5"
    assert safe_cell("Cake") == "Cake"
    assert safe_cell(" \n=HYPERLINK(1)") == "' \n=HYPERLINK(1)"


def test_ticket_csv_cell_blocks_formulas_behind_whitespace():
    from app.api.routes_tickets import _csv_cell

    assert _csv_cell("\n @SUM(1)") == "'\n @SUM(1)"
    assert _csv_cell("  Ada") == "  Ada"
