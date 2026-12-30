"""Stay pricing rules: seasonal / date-range prices, long-stay discounts and balance terms.

All prices are applied server-side in ``stays.quote`` so the storefront, the booking and
the invoice always agree. Settings live in ``StayUnitSettings`` (``Product.stay_settings``).
"""

from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.orm.exc import DetachedInstanceError

MAX_RULES = 50
MAX_DISCOUNT_TIERS = 5
DEFAULT_BALANCE_HOURS = 48


class PricingError(ValueError):
    pass


def unit_settings(product):
    """The unit's ``StayUnitSettings`` row, or ``None`` (never raises for detached objects)."""
    try:
        return getattr(product, "stay_settings", None)
    except DetachedInstanceError:
        return None


def _day(value) -> dt.date:
    return value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value))


def rule_for(settings, night: dt.date) -> dict | None:
    """The price rule covering ``night`` (rules can't overlap, so at most one)."""
    for rule in (getattr(settings, "price_rules", None) or []):
        if _day(rule["start_date"]) <= night <= _day(rule["end_date"]):
            return rule
    return None


def base_night_price(product, night: dt.date, settings=None) -> tuple[Decimal, bool, str | None]:
    """(price before the storefront discount, weekend rate used, rule label) for one night."""
    weekend = night.weekday() in (4, 5)
    rule = rule_for(settings, night) if settings is not None else None
    if rule is not None:
        if weekend and rule.get("weekend_price"):
            return Decimal(str(rule["weekend_price"])), True, rule.get("label") or "Special price"
        return Decimal(str(rule["nightly_price"])), False, rule.get("label") or "Special price"
    base = product.weekend_price if weekend and product.weekend_price else product.selling_price
    return Decimal(base or 0), bool(weekend and product.weekend_price), None


def long_stay_tier(settings, nights: int) -> dict | None:
    """The biggest discount tier the stay qualifies for."""
    tiers = [t for t in (getattr(settings, "long_stay_discounts", None) or []) if nights >= int(t["min_nights"])]
    return max(tiers, key=lambda t: int(t["min_nights"])) if tiers else None


def percent_of(amount: Decimal, percent: int | Decimal) -> Decimal:
    return (Decimal(amount) * Decimal(percent) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def deposit_percent(settings) -> int | None:
    value = getattr(settings, "deposit_percent", None)
    return int(value) if value else None


def balance_due_hours(settings) -> int:
    value = getattr(settings, "balance_due_hours", None)
    return DEFAULT_BALANCE_HOURS if value is None else int(value)


def requires_guest_id(settings) -> bool:
    return bool(getattr(settings, "require_guest_id", False))


def validate_rules(rules: list[dict]) -> list[dict]:
    """Normalise and check price rules: valid ranges, positive prices, no overlaps."""
    if len(rules) > MAX_RULES:
        raise PricingError(f"Add at most {MAX_RULES} price rules.")
    clean: list[dict] = []
    for rule in rules:
        start, end = _day(rule["start_date"]), _day(rule["end_date"])
        if end < start:
            raise PricingError("A price rule's last night can't be before its first night.")
        if (end - start).days > 366:
            raise PricingError("A price rule can cover at most a year.")
        price = Decimal(str(rule["nightly_price"]))
        weekend = Decimal(str(rule["weekend_price"])) if rule.get("weekend_price") else None
        if price <= 0 or (weekend is not None and weekend <= 0):
            raise PricingError("Price rules need a nightly price above ₦0.")
        clean.append({
            "label": (str(rule.get("label") or "").strip()[:60]) or None,
            "start_date": start.isoformat(), "end_date": end.isoformat(),
            "nightly_price": str(price.quantize(Decimal("0.01"))),
            "weekend_price": str(weekend.quantize(Decimal("0.01"))) if weekend is not None else None,
        })
    clean.sort(key=lambda r: r["start_date"])
    for before, after in zip(clean, clean[1:], strict=False):
        if after["start_date"] <= before["end_date"]:
            raise PricingError(
                f"Price rules can't overlap: {before['label'] or before['start_date']} and "
                f"{after['label'] or after['start_date']} share nights.",
            )
    return clean


def validate_discounts(tiers: list[dict]) -> list[dict]:
    if len(tiers) > MAX_DISCOUNT_TIERS:
        raise PricingError(f"Add at most {MAX_DISCOUNT_TIERS} long-stay discounts.")
    clean = sorted(
        ({"min_nights": int(t["min_nights"]), "percent": int(t["percent"])} for t in tiers),
        key=lambda t: t["min_nights"],
    )
    if len({t["min_nights"] for t in clean}) != len(clean):
        raise PricingError("Each long-stay discount needs a different number of nights.")
    for tier in clean:
        if not 2 <= tier["min_nights"] <= 365:
            raise PricingError("Long-stay discounts start from 2 nights (at most 365).")
        if not 1 <= tier["percent"] <= 90:
            raise PricingError("A long-stay discount must be between 1% and 90%.")
    return clean


def public_terms(product) -> dict:
    """What a guest may see before booking: discounts, deposit terms and the ID check."""
    settings = unit_settings(product)
    return {
        "long_stay_discounts": list(getattr(settings, "long_stay_discounts", None) or []),
        "deposit_percent": deposit_percent(settings),
        "balance_due_hours": balance_due_hours(settings) if deposit_percent(settings) else None,
        "requires_id": requires_guest_id(settings),
    }
