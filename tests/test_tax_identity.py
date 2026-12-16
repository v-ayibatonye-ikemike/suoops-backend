from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models.models import BitnobLiveCheckout, Customer, Invoice, StorefrontOrderEscrow, User
from app.models.tax_models import AnnualTaxIdentity, TaxProfile
from app.services.analytics_service import calculate_business_snapshot
from app.services.tax_identity import LAGOS, analytics_size, get_identity
from app.services.tax_service import TaxProfileService

URL = "/tax/identity?year=2026"


@pytest.fixture
def owner(db_session):
    user = User(name="Owner", business_name="Atlas Ltd")
    db_session.add(user)
    db_session.commit()
    return user.id


@pytest.mark.parametrize("amount,size", [
    ("2999999.99", "micro"), ("3000000", "small"), ("100000000", "small"),
    ("100000000.01", "medium"), ("500000000", "medium"), ("500000000.01", "large"),
])
def test_size(amount, size):
    assert analytics_size(Decimal(amount)) == size


def test_report_tracks_identity_without_plan_or_cached_pit(db_session, owner, monkeypatch):
    from app.api.routes_tax.reports import _generate_csv_content
    from app.services.tax_reporting.reporting_service import TaxReportingService

    service = TaxReportingService(db_session)
    monkeypatch.setattr(service, "compute_assessable_profit_by_date_range", lambda *a, **kw: Decimal("15000000"))
    profile = AnnualTaxIdentity(user_id=owner, year=2026, entity="individual")
    db_session.add(profile)
    db_session.commit()
    report = service.generate_report(owner, period_type="year", year=2026)
    assert report.regime == "PIT" and report.pit_amount > 0 and report.cit_amount is None
    for period, params in [("day", {"month": 1, "day": 3}), ("week", {"week": 2}), ("month", {"month": 1})]:
        short = service.generate_report(owner, period_type=period, year=2026, **params)
        assert short.assessable_profit == Decimal("15000000")
        assert short.pit_amount is None and short.cit_amount is None
        assert b"only in the annual report" in _generate_csv_content(short, "paid", db_session)
    profile.entity = "ltd"
    profile.external_turnover = Decimal("75000000")
    profile.fixed_assets = Decimal("10000")
    profile.professional_services = False
    db_session.commit()
    report = service.generate_report(owner, period_type="year", year=2026)
    assert report.regime == "CIT" and report.cit_mode == "scenarios"
    assert report.pit_amount is None and report.cit_amount == Decimal("4500000")
    from app.services.tax_reporting import computations

    monkeypatch.setattr(computations, "compute_revenue_by_date_range", lambda *_: Decimal("15200000.50"))
    monkeypatch.setattr(computations, "compute_expenses_by_date_range", lambda *_: Decimal("200000.50"))
    csv = _generate_csv_content(report, "paid", db_session).decode()
    assert ",paid,15200000.50,200000.50," in csv
    assert "0% = NGN 0" in csv and "30% = NGN 4,500,000.00" in csv and "Review required" in csv
    profile.entity = "unknown"
    db_session.commit()
    report = service.generate_report(owner, period_type="year", year=2026)
    assert report.regime == "review" and report.pit_amount is None and report.cit_amount is None


def test_current_size_not_legacy_profile_default(db_session, owner):
    service = TaxProfileService(db_session)
    assert service.get_compliance_summary(owner)["business_size"] == "unclassified"
    db_session.add(AnnualTaxIdentity(user_id=owner, year=datetime.now(LAGOS).year, external_turnover=500000001))
    db_session.commit()
    assert service.get_compliance_summary(owner)["business_size"] == "large"
    assert calculate_business_snapshot(db_session, owner)["tax_compliance"]["business_size"] == "large"


def test_identity_api(client, owner, db_session, monkeypatch):
    assert client.get(URL).status_code in (401, 403)
    assert client.put(URL, json={}).status_code in (401, 403)
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: owner)
    initial = client.get(URL).json()
    assert initial["source"] == initial["entity"] == "unknown"
    assert initial["size"] == "unclassified"
    assert initial["regime"] == initial["cit_mode"] == "review"
    assert db_session.get(AnnualTaxIdentity, (owner, 2026)) is None
    for invalid in ({"entity": "company"}, {"source": "verified"}, {"fixed_assets": -1},
                    {"external_turnover": "1.111"}, {"professional_services": "false"}):
        assert client.put(URL, json=invalid).status_code == 422
    update = {"entity": "ltd", "external_turnover": "100000000", "fixed_assets": "250000000",
              "professional_services": False, "declared_turnover": "100000000.00"}
    result = client.put(URL, json=update).json()
    assert result == client.get(URL).json() == get_identity(db_session, owner, 2026)
    assert result["turnover"] == "100000000.00"
    assert result["cit_mode"] == "scenarios"
    assert any("Disputed" in a for a in result["alerts"])
    assert client.get("/tax/identity?year=2025").json()["entity"] == "unknown"
    changed = client.put(URL, json={"external_turnover": "100000000.01"}).json()
    assert changed["cit_mode"] == "standard"
    assert changed["source"] == "declared"
    assert any("changed" in a for a in changed["alerts"])
    assert any("differs" in a for a in changed["alerts"])
    assert client.put(URL, json={"fixed_assets": None}).json()["fixed_assets"] is None


@pytest.mark.parametrize("assets,professional,mode", [
    (None, False, "review"), (10, None, "review"), (None, True, "standard"),
    (250000001, None, "standard"), (250000000, False, "scenarios"),
])
def test_cit_rules(db_session, owner, assets, professional, mode):
    db_session.add(AnnualTaxIdentity(user_id=owner, year=2026, entity="plc", external_turnover=1,
                                     fixed_assets=assets, professional_services=professional))
    db_session.commit()
    result = get_identity(db_session, owner, 2026)
    assert result["cit_mode"] == mode
    assert result["size"] == "micro"


def test_verified_form_not_business_name_alone(db_session, owner):
    profile = TaxProfile(user_id=owner, cac_verified=True, cac_verified_at=datetime.now(timezone.utc),
                         cac_registered_name="Atlas Ltd", rc_number="BN1234")
    db_session.add_all([profile, AnnualTaxIdentity(user_id=owner, year=2026, entity="sole_proprietor")])
    db_session.commit()
    assert get_identity(db_session, owner, 2026)["regime"] == "PIT"
    profile.rc_number = "RC1234"
    db_session.commit()
    result = get_identity(db_session, owner, 2026)
    assert (result["source"], result["entity"], result["regime"]) == ("verified", "ltd", "CIT")
    profile.user.business_name = "Different Company"
    db_session.commit()
    assert get_identity(db_session, owner, 2026)["source"] == "declared"


def test_annual_net_and_conversion_gap(db_session, owner):
    customer = Customer(name="Buyer")
    other = User(name="Other")
    db_session.add_all([customer, other])
    db_session.flush()

    def sale(key, amount, **fields):
        values = dict(issuer_id=owner, customer_id=customer.id, status="paid",
                      paid_at=datetime(2025, 12, 31, 23, tzinfo=timezone.utc))
        invoice = Invoice(invoice_id=key, amount=amount, **(values | fields))
        db_session.add(invoice)
        db_session.flush()
        return invoice.id

    sale("quick", 500, channel="quick_sale")
    sale("credit", 25, invoice_type="credit_note")
    sale("expense", 777, invoice_type="expense")
    sale("unpaid", 777, status="pending")
    sale("other", 777, issuer_id=other.id)
    sale("next", 777, paid_at=datetime(2026, 12, 31, 23, tzinfo=timezone.utc))
    for status, currency in [("refunded", "NGN"), ("held", "NGN"), ("released", "USD")]:
        key = sale(status, 100, channel="storefront", currency=currency)
        db_session.add(StorefrontOrderEscrow(invoice_id=key, seller_id=owner, status=status, gross_kobo=50001))
    db_session.add(BitnobLiveCheckout(invoice_id=sale("crypto", 2, currency="USDT"),
                                      amount_kobo=12599, reference="checkout", state="paid"))
    db_session.commit()
    result = get_identity(db_session, owner, 2026)
    assert result["recorded_turnover"] == "1201.00"
    assert result["size"] == "micro"
    sale("gap", 500, currency="USD")
    assert get_identity(db_session, owner, 2026)["size"] == "unclassified"
