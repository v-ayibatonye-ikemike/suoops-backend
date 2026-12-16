"""Annual planning signals. Never writes tax obligations or files returns."""

import re
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.models.models import BitnobLiveCheckout, Invoice, StorefrontOrderEscrow
from app.models.tax_models import AnnualTaxIdentity, TaxProfile
from app.services.merchant_payment_policy import business_matches

LAGOS = ZoneInfo("Africa/Lagos")
M = Decimal(1_000_000)


def analytics_size(turnover: Decimal | None) -> str:
    if turnover is None or turnover < 0:
        return "unclassified"
    if turnover < 3 * M:
        return "micro"
    if turnover <= 100 * M:
        return "small"
    if turnover <= 500 * M:
        return "medium"
    return "large"


def _verified_entity(profile: TaxProfile | None) -> str | None:
    if not profile or profile.cac_registry_active is False or not business_matches(profile.user):
        return None
    identifier = (profile.rc_number or "").upper()
    if re.fullmatch(r"L{1,2}P\d+", identifier):
        return "partnership"
    if not re.fullmatch(r"RC\d+", identifier):
        return None
    name = (profile.cac_registered_name or "").upper().rstrip(" .")
    if re.search(r"\b(PLC|PUBLIC LIMITED COMPANY)$", name):
        return "plc"
    if re.search(r"\b(LTD|LIMITED)$", name) and not name.endswith(("PUBLIC LIMITED", "PUBLIC LTD")):
        return "ltd"
    return None


def _recorded(db: Session, user_id: int, year: int, alerts: list[str]) -> tuple[Decimal, bool, bool]:
    start, end = (datetime(y, 1, 1, tzinfo=LAGOS).astimezone(timezone.utc) for y in (year, year + 1))
    paid = func.coalesce(Invoice.paid_at, Invoice.created_at)
    # Both joins are one-to-one by invoice_id. Never sum checkout attempts or deposits.
    escrow = StorefrontOrderEscrow
    rows = (
        db.query(Invoice.amount, Invoice.currency, Invoice.invoice_type, Invoice.paid_at,
                 escrow.status, escrow.gross_kobo, BitnobLiveCheckout.amount_kobo)
        .outerjoin(escrow, (escrow.invoice_id == Invoice.id) & (escrow.seller_id == user_id))
        .outerjoin(BitnobLiveCheckout, BitnobLiveCheckout.invoice_id == Invoice.id)
        .filter(Invoice.issuer_id == user_id, Invoice.status == "paid",
                Invoice.invoice_type.in_(("revenue", "credit", "credit_note", "refund")),
                paid >= start, paid < end)
        .yield_per(500)
    )
    total = Decimal(0)
    seen = gap = missing_date = False
    for amount, currency, kind, paid_at, status, gross, checkout in rows:
        seen = True
        if status == "refunded":
            continue
        if paid_at is None:
            missing_date = True
        if currency != "NGN":
            kobo = checkout if currency == "USDT" else None
            if currency == "USD" and status in ("held", "released", "disputed", "refund_pending"):
                kobo = gross
            if not kobo or kobo < 0:
                gap = True
                continue
            amount = Decimal(kobo) / 100
        total += amount if kind == "revenue" else -abs(amount)
    if gap:
        alerts.append("Missing recorded NGN conversion; turnover excludes affected sales.")
    if missing_date:
        alerts.append("Missing payment date; creation date used. Confirm the tax year.")
    return total, seen, gap or missing_date


def get_identity(db: Session, user_id: int, year: int) -> dict:
    annual = db.get(AnnualTaxIdentity, (user_id, year)) or AnnualTaxIdentity()
    profile = db.query(TaxProfile).filter_by(user_id=user_id).first()
    verified = _verified_entity(profile)
    entity = verified or annual.entity or "unknown"
    source = "verified" if verified else "unknown" if entity == "unknown" else "declared"
    regime = {"individual": "PIT", "sole_proprietor": "PIT", "ltd": "CIT", "plc": "CIT"}.get(entity, "review")
    alerts: list[str] = []
    if verified and annual.entity not in (None, "unknown", verified):
        alerts.append("Verified CAC form differs from your declaration and takes precedence.")
    if regime == "review":
        alerts.append("Confirm legal form and tax treatment before relying on estimates.")

    recorded, seen, incomplete = _recorded(db, user_id, year, alerts)
    external = annual.external_turnover or Decimal(0)
    total = recorded + external
    assets, professional = annual.fixed_assets, annual.professional_services
    declared = annual.declared_turnover
    mismatch = declared is not None and declared != total
    if mismatch:
        alerts.append("Declared total differs from recorded plus external sales. Reconcile turnover.")
    if annual.external_turnover is None:
        alerts.append("Confirm annual external sales, including zero.")
    if not seen:
        alerts.append("No recorded paid sales for this year. Check for missing transactions.")
    if total < 0:
        alerts.append("Credits exceed sales. Review turnover.")
    known = not incomplete and (seen or annual.external_turnover is not None)
    size = analytics_size(total if known else None)
    if annual.confirmed_size and annual.confirmed_size != size:
        alerts.append(f"Size changed from {annual.confirmed_size} to {size} since last confirmation.")
    for limit in (3, 50, 100, 500):
        if abs(total - limit * M) <= limit * M / 10:
            alerts.append(f"Turnover near the ₦{limit}m threshold.")
    mode = "review"
    if regime == "CIT":
        if assets is None:
            alerts.append("Provide fixed assets.")
        elif abs(assets - 250 * M) <= 25 * M:
            alerts.append("Fixed assets near the ₦250m threshold.")
        if professional is None:
            alerts.append("Confirm whether you provide professional services.")
        if 50 * M < total <= 100 * M:
            alerts.append("Disputed >₦50m–₦100m CIT band: verify treatment with a tax adviser.")
        if professional or (assets is not None and assets > 250 * M) or (not incomplete and total > 100 * M):
            mode = "standard"
        elif (size != "unclassified" and not mismatch and annual.external_turnover is not None
              and assets is not None and professional is False):
            mode = "scenarios"
            alerts.append("Compare CIT scenarios; no exemption is confirmed.")
    return {
        "year": year, "entity": entity, "source": source, "regime": regime, "size": size,
        "turnover": f"{total:.2f}", "recorded_turnover": f"{recorded:.2f}",
        "external_turnover": f"{external:.2f}", "fixed_assets": None if assets is None else f"{assets:.2f}",
        "declared_turnover": None if declared is None else f"{declared:.2f}",
        "professional_services": professional, "alerts": alerts, "cit_mode": mode,
    }


def current_size(db: Session, user_id: int) -> str:
    return get_identity(db, user_id, datetime.now(LAGOS).year)["size"]
