"""The business niche: what kind of business this is (beauty, stays, hotel, food…).

The frontend owns the UI mapping (copy, default screens). The backend stores the niche,
offers a cheap keyword-based guess for existing businesses, and exposes it on the public
store page so the storefront can word its call to action ("Book a time", "Check availability").
"""

from __future__ import annotations

import datetime as dt
import re

from sqlalchemy.orm import Session

from app.models.inventory_models import Product
from app.models.models import CustomerMeasurement, User
from app.models.ticket_models import TicketEvent

NICHES = (
    "beauty", "food", "fashion", "photo_events", "stays", "hotel", "events",
    "home_services", "laundry", "logistics", "retail", "other",
    "auto_repair", "device_repair", "shoes_leather",
)
SAMPLE = 50

_WORDS = {
    "hotel": r"hotel|guest ?house|\binn\b|lodge|suites|motel",
    "auto_repair": (
        r"mechanic|auto ?repair|car repair|vehicle repair|car service|vulcani[sz]|panel ?beat|oil change"
        r"|brake pad|gearbox|wheel alignment|engine repair|car diagnos|auto ?electric|rewire car"
    ),
    "device_repair": (
        r"phone repair|screen replace|laptop repair|charging port|battery replace|motherboard|\bimei\b"
        r"|tv repair|computer repair|gadget repair|icloud|flash(ing)? phone|software (fix|flash)"
    ),
    "shoes_leather": (
        r"cobbler|shoe ?(repair|maker|making|mend)|\bre-?sol(e|ing)\b|leather ?work|handmade (shoe|sandal|slipper|bag)"
        r"|palm ?slipper|leather (bag|belt|sandal|slipper)|bespoke (shoe|sandal)"
    ),
    "food": r"cake|chops|food|cater|small chops|jollof|pastr|cupcake|meal|snack|smoothie|parfait|shawarma|pizza",
    "laundry": r"laundr|dry ?clean|wash and fold|ironing|starch",
    "logistics": r"deliver|dispatch|rider|logistic|waybill|errand",
    "fashion": r"tailor|sew|aso ?ebi|agbada|kaftan|senator|gown|ankara|measurement|bespoke|native",
    "beauty": r"hair|braid|wig|nail|lash|makeup|make-up|barb|pedicure|manicure|facial|\blocs?\b|weav|brow|\bspa\b",
    "photo_events": r"photo|video|shoot|event|decor|\bdj\b|\bmc\b|wedding|birthday|planner|usher",
    "home_services": r"repair|clean|fumigat|plumb|electric|ac |a/c|air ?condition|generator|install|paint|tiling",
}


def _matches(niche: str, text: str) -> bool:
    return re.search(_WORDS[niche], text) is not None


def suggest(db: Session, owner_id: int) -> str | None:
    """A best guess from the business's latest items; ``None`` when there's nothing to go on."""
    items = (
        db.query(Product.name, Product.description, Product.fulfilment_type)
        .filter(Product.user_id == owner_id)
        .order_by(Product.id.desc())
        .limit(SAMPLE)
        .all()
    )
    stays_ = [f"{name or ''} {desc or ''}".lower() for name, desc, kind in items if kind == "stay"]
    if stays_:
        return "hotel" if _matches("hotel", " ".join(stays_)) else "stays"
    if db.query(TicketEvent.id).filter(TicketEvent.user_id == owner_id).first() is not None:
        return "events"
    if db.query(CustomerMeasurement.id).filter(CustomerMeasurement.user_id == owner_id).first() is not None:
        return "fashion"
    if not items:
        return None
    text = " ".join(f"{name or ''} {desc or ''}" for name, desc, _ in items).lower()
    for niche in ("food", "laundry", "auto_repair", "device_repair", "shoes_leather", "fashion"):
        if _matches(niche, text):
            return niche
    services = sum(1 for *_, kind in items if kind == "service")
    if services * 2 >= len(items):
        for niche in ("beauty", "photo_events", "logistics", "home_services"):
            if _matches(niche, text):
                return niche
        return "other"
    return "retail"


def niche_out(db: Session, owner: User) -> dict:
    return {
        "business_niche": owner.business_niche,
        "business_niche_confirmed": owner.business_niche_confirmed_at is not None,
        "business_niche_confirmed_at": owner.business_niche_confirmed_at.isoformat()
        if owner.business_niche_confirmed_at else None,
        "suggested_niche": owner.business_niche or suggest(db, owner.id),
        "niches": list(NICHES),
    }


def set_niche(owner: User, niche: str, now: dt.datetime | None = None) -> None:
    owner.business_niche = niche
    owner.business_niche_confirmed_at = now or dt.datetime.now(dt.UTC)
