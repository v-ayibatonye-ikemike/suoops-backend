"""
Public storefront: a shareable catalog of a business's inventory.

A business opts in (``storefront_enabled``) and gets a vanity slug. Customers
open ``suoops.com/store/<slug>`` to browse the business's active products.
Buyers request an invoice when online checkout is off.
"""

from __future__ import annotations

import base64
import io
import logging
import re
from collections import OrderedDict
from datetime import date as date_type
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import quote_plus

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, selectinload

from app.api.dependencies import get_data_owner_id
from app.api.rate_limit import limiter
from app.api.routes_auth import get_current_user_id
from app.core.config import settings
from app.db.session import get_db
from app.models import models
from app.models.inventory_models import Product, ProductCategory
from app.models.inventory_models import storefront_product_conditions as _listable_product_conditions
from app.models.ops_models import DeliveryCash
from app.models.schemas.buyer_ai import BuyerShoppingRequest, BuyerShoppingResponse
from app.services import appointments, cod, order_ops
from app.services import storefront_orders as orders
from app.services.ai.buyer import BuyerShoppingAssistantService
from app.services.bitnob_checkout import available as bitnob_available
from app.services.item_options import OptionError, has_config, price_item, suggested_deposit
from app.services.merchant_payment_policy import merchant_verified, public_verification
from app.services.merchant_settlements import international_fees, seller_settlements, settlement_item
from app.services.storefront_links import LinkError, StorefrontLinksIn, clean_links, public_links, stored_links
from app.utils.invoice_assets import checkout_assets

logger = logging.getLogger(__name__)

# Authenticated storefront management endpoints.
router = APIRouter()
# Public (unauthenticated) storefront endpoints.
public_router = APIRouter()

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,58}[a-z0-9]$")


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:58] or "shop"


def _unique_slug(db: Session, base: str, user_id: int) -> str:
    """Return a slug unique across users (append -2, -3, ... if needed)."""
    candidate = base
    n = 1
    while True:
        existing = (
            db.query(models.User).filter(models.User.storefront_slug == candidate, models.User.id != user_id).first()
        )
        if not existing:
            return candidate
        n += 1
        candidate = f"{base}-{n}"[:60]


def _storefront_price(product: Product) -> Decimal:
    price = Decimal(product.selling_price or 0)
    discount = max(0, min(20, int(product.storefront_discount_percent or 0)))
    if not discount:
        return price
    return (price * (Decimal("100") - discount) / Decimal("100")).quantize(Decimal("0.01"))


def _presign(url: str | None, *, expires_in: int = 3600) -> str | None:
    """Presign an S3 URL, optionally with a longer TTL for public/cacheable assets.

    We cache the presigned URL in-process for half the TTL so repeat requests
    (page loads, refreshes) return the SAME URL — browsers and CDNs can then
    cache the image across visits instead of re-fetching it every render.
    """
    if not url:
        return None
    try:
        from app.storage.s3_client import s3_client

        key = s3_client.extract_key_from_url(url)
        if not key:
            return url
        # Serve from the tiny in-process cache when a fresh-enough URL exists.
        import time

        cache_key = (key, expires_in)
        cached = _PRESIGN_CACHE.get(cache_key)
        now = time.time()
        # Keep it stable for HALF the TTL so a browser cache actually hits.
        if cached and cached[1] > now:
            # Refresh recency for LRU eviction.
            _PRESIGN_CACHE.move_to_end(cache_key)
            return cached[0]
        fresh = s3_client.get_presigned_url(key, expires_in=expires_in) or url
        _PRESIGN_CACHE[cache_key] = (fresh, now + max(60, expires_in // 2))
        _PRESIGN_CACHE.move_to_end(cache_key)
        # Bound memory: evict oldest when we exceed the cap. 4k entries ≈ a few MB.
        while len(_PRESIGN_CACHE) > _PRESIGN_CACHE_MAX:
            _PRESIGN_CACHE.popitem(last=False)
        return fresh
    except Exception:  # noqa: BLE001
        pass
    return url


# In-process presign cache (ordered for LRU eviction). Not persisted — a new
# process picks its own URL and browsers just re-fetch once, then cache again.
_PRESIGN_CACHE: OrderedDict[tuple[str, int], tuple[str, float]] = OrderedDict()
_PRESIGN_CACHE_MAX = 4096
# AWS presigned URLs max out at 7 days; used for the public storefront so image
# URLs stay stable long enough for browsers to reuse them across visits.
_PUBLIC_ASSET_TTL = 7 * 24 * 3600


def _wa_url(user) -> str | None:
    """Public WhatsApp order link for the business (only if phone is verified)."""
    if not (getattr(user, "phone_verified", False) and getattr(user, "phone", None)):
        return None
    digits = re.sub(r"\D", "", user.phone)
    return f"https://wa.me/{digits}" if digits else None


class StorefrontEnableIn(BaseModel):
    slug: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default=None, max_length=160)


class StorefrontUpdateIn(BaseModel):
    # Change the store URL slug. Not auto-derived from the business name (that
    # would break links already shared); the seller edits it deliberately.
    slug: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default=None, max_length=160)
    address: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, max_length=80)
    state: str | None = Field(default=None, max_length=80)
    # {"0": {"open": "09:00", "close": "18:00"}, ...} — 0=Mon; null day = closed.
    hours: dict | None = None
    announcement: str | None = Field(default=None, max_length=200)
    # Opt-in: let SuoOps feature this store's products on its own Facebook
    # Page + Instagram (a curated daily batch, not every product). Off by
    # default — see User.social_promotion_opt_in.
    social_promotion_opt_in: bool | None = None
    booking_capacity: int | None = Field(default=None, ge=1, le=50)
    # Appointment policy for time-slot bookings (see app.services.appointments).
    appt_reminders_enabled: bool | None = None
    reschedule_cutoff_hours: int | None = Field(default=None, ge=0, le=168)
    max_reschedules: int | None = Field(default=None, ge=0, le=5)
    cancellation_policy: str | None = Field(default=None, max_length=500)
    cancel_keeps_deposit: bool | None = None
    # Link-in-bio social/contact links; replaces the saved set when provided.
    links: StorefrontLinksIn | None = None


class StorefrontOut(BaseModel):
    enabled: bool
    live_in_search: bool = False
    link_active: bool = False
    slug: str | None
    link: str | None
    description: str | None = None
    product_count: int = 0
    address: str | None = None
    city: str | None = None
    state: str | None = None
    lat: float | None = None
    lng: float | None = None
    hours: dict | None = None
    announcement: str | None = None
    views: int = 0
    # Owner-facing profile completeness (drives the dashboard nudge).
    has_logo: bool = False
    online_payments: bool = False
    listable_product_count: int = 0
    suggestions: list[str] = Field(default_factory=list)
    social_promotion_opt_in: bool = False
    booking_capacity: int = 1
    links: dict = Field(default_factory=dict)
    appt_reminders_enabled: bool = True
    reschedule_cutoff_hours: int = 24
    max_reschedules: int = 1
    cancellation_policy: str | None = None
    cancel_keeps_deposit: bool = True


def _storefront_out(db: Session, user) -> StorefrontOut:
    """Build the owner-facing storefront payload from a user row."""
    link_active = bool(user.storefront_enabled and user.storefront_slug and user.store_status == "active")
    return StorefrontOut(
        enabled=bool(user.storefront_enabled),
        link_active=link_active,
        live_in_search=link_active and live_storefronts_query(db).filter(models.User.id == user.id).count() > 0,
        slug=user.storefront_slug,
        link=_link_for(user.storefront_slug) if user.storefront_enabled else None,
        description=user.storefront_description,
        product_count=_product_count(db, user.id),
        address=user.storefront_address,
        city=user.storefront_city,
        state=user.storefront_state,
        lat=user.storefront_lat,
        lng=user.storefront_lng,
        hours=user.storefront_hours,
        announcement=user.storefront_announcement,
        views=user.storefront_views or 0,
        has_logo=bool(user.logo_url),
        online_payments=user.online_payments_active,
        listable_product_count=_listable_product_count(db, user.id),
        suggestions=_storefront_suggestions(db, user),
        social_promotion_opt_in=bool(user.social_promotion_opt_in),
        booking_capacity=user.booking_capacity or 1,
        links=stored_links(user.storefront_links),
        appt_reminders_enabled=bool(user.appt_reminders_enabled),
        reschedule_cutoff_hours=user.reschedule_cutoff_hours,
        max_reschedules=user.max_reschedules,
        cancellation_policy=user.cancellation_policy,
        cancel_keeps_deposit=bool(user.cancel_keeps_deposit),
    )


class OptionPickIn(BaseModel):
    group_id: str = Field(min_length=1, max_length=16)
    choice_ids: list[str] = Field(default_factory=list, max_length=30)


class QuestionAnswerIn(BaseModel):
    question_id: str = Field(min_length=1, max_length=16)
    value: str = Field(default="", max_length=600)


class StoreOrderItem(BaseModel):
    product_id: int
    quantity: int = Field(ge=1, le=50)
    # Item options and checkout answers (see app/services/item_options.py); priced on the server.
    options: list[OptionPickIn] = Field(default_factory=list, max_length=10)
    answers: list[QuestionAnswerIn] = Field(default_factory=list, max_length=10)


class StoreCart(BaseModel):
    items: list[StoreOrderItem] = Field(min_length=1, max_length=20)
    # Stays only: Lagos dates (nights are [check_in, check_out)) and the number of guests.
    # The item's quantity is the number of units (rooms) booked.
    check_in: date_type | None = None
    check_out: date_type | None = None
    guests: int | None = Field(default=None, ge=1, le=100)
    # Ask the seller to repeat this order (items with "allow repeat" only).
    repeat_interval: Literal["daily", "weekly", "biweekly", "monthly"] | None = None

    @field_validator("items")
    @classmethod
    def unique_products(cls, items: list[StoreOrderItem]) -> list[StoreOrderItem]:
        if len({item.product_id for item in items}) != len(items):
            raise ValueError("Each product must appear only once. Update its quantity instead.")
        return items


class StoreOrderIn(StoreCart):
    usdt_checkout: bool = False
    crypto_asset: str | None = None
    customer_name: str = Field(min_length=1, max_length=100)
    customer_phone: str = Field(min_length=6, max_length=20)
    # Customer's GPS location (drives the buyer-protection window). Optional at
    # the API layer for backward-compat; the storefront UI captures it via GPS.
    customer_lat: float | None = Field(default=None, ge=-90, le=90)
    customer_lng: float | None = Field(default=None, ge=-180, le=180)
    # Optional landmark / delivery instructions the buyer can add so the
    # business can find them (the GPS pin is the primary delivery detail).
    delivery_note: str | None = Field(default=None, max_length=200)
    # Optional courier selection (buyer-pays-delivery). The server re-quotes and
    # validates the fee for this courier — the client can't set the price.
    delivery_courier_id: str | None = Field(default=None, max_length=60)
    delivery_service_code: str | None = Field(default=None, max_length=60)
    expected_total_kobo: int | None = Field(default=None, gt=0)


class StoreRequestIn(StoreCart):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    customer_name: str = Field(min_length=1, max_length=100, pattern=r"^[^\r\n]+$")
    customer_email: EmailStr | None = Field(default=None, max_length=255)
    delivery_address: str | None = Field(default=None, min_length=4, max_length=200)
    reference_photo: str | None = Field(default=None, max_length=600_000)
    customer_phone: str | None = Field(default=None, max_length=24)
    expected_total_kobo: int = Field(ge=0)  # 0 only for free event registrations
    fulfilment_method: Literal["pickup", "delivery"] | None = None
    needed_by: datetime | None = None

    @model_validator(mode="after")
    def validate_contact(self) -> StoreRequestIn:
        from app.bot.whatsapp_client import WhatsAppClient

        if self.fulfilment_method == "pickup":
            self.delivery_address = None
        elif self.fulfilment_method == "delivery" and not self.delivery_address:
            raise ValueError("Enter your delivery address.")
        if self.needed_by is not None:
            if self.needed_by.tzinfo is None:
                raise ValueError("Send the needed-by time with its timezone.")
            now = datetime.now(timezone.utc)
            if not now - timedelta(minutes=5) <= self.needed_by <= now + timedelta(days=180):
                raise ValueError("Choose a needed-by time within the next 6 months.")

        if self.customer_phone:
            digits = WhatsAppClient._clean_recipient(self.customer_phone)
            if not digits or not re.fullmatch(r"\+?[\d ()-]+", self.customer_phone):
                raise ValueError("Enter a valid WhatsApp number.")
            self.customer_phone = f"+{digits}"
        elif not self.customer_email:
            raise ValueError("Enter your phone number or email for the invoice.")
        return self


def _link_for(slug: str | None) -> str | None:
    return f"{settings.FRONTEND_URL}/store/{slug}" if slug else None


def _product_count(db: Session, user_id: int) -> int:
    """Active products in the user's catalog (what the storefront displays)."""
    return (
        db.query(func.count(Product.id)).filter(Product.user_id == user_id, Product.is_active.is_(True)).scalar()
    ) or 0


def _listable_product_count(db: Session, user_id: int) -> int:
    """Products a shopper can actually see & buy (active + description + photo)."""
    return (
        db.query(func.count(Product.id)).filter(Product.user_id == user_id, *_listable_product_conditions()).scalar()
    ) or 0


def _storefront_suggestions(db: Session, user) -> list[str]:
    """Prioritised, friendly nudges to help an owner complete their store.

    Gating items (needed to appear in marketplace search) come first, then
    quality boosts (description, location, hours).
    """
    tips: list[str] = []
    active = _product_count(db, user.id)
    listable = _listable_product_count(db, user.id)
    if not user.logo_url:
        tips.append("Add a shop logo — it's needed to show up in marketplace search.")
    if not user.online_payments_active:
        tips.append("Enable online payments for instant checkout and marketplace search.")
    if listable == 0:
        tips.append("Add at least one product with a photo and a description.")
    elif listable < active:
        hidden = active - listable
        tips.append(
            f"{hidden} product{'s' if hidden != 1 else ''} "
            f"{'are' if hidden != 1 else 'is'} hidden — add a photo and description to show "
            f"{'them' if hidden != 1 else 'it'}."
        )
    if not (user.storefront_description or "").strip():
        tips.append("Add a short description of what you sell — it's needed to appear in search.")
    if not user.storefront_state:
        tips.append("Add your location so nearby shoppers can find you — it's needed to appear in search.")
    if not user.storefront_hours:
        tips.append("Set your opening hours.")
    return tips


_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


def _clean_hours(hours: dict | None) -> dict | None:
    """Validate/normalise weekly hours to {"0".."6": {open, close}} (0=Mon).

    Storefronts may only open between 07:00 and 18:00 — times outside that range
    are clamped, and days where open is not before close are dropped.
    """
    if not hours:
        return None

    def _clamp(v: str) -> str:
        return "07:00" if v < "07:00" else "18:00" if v > "18:00" else v

    cleaned: dict[str, dict] = {}
    for day, val in hours.items():
        key = str(day)
        if key not in {"0", "1", "2", "3", "4", "5", "6"}:
            continue
        if not isinstance(val, dict):
            continue
        opn, cls = str(val.get("open", "")), str(val.get("close", ""))
        if _TIME_RE.match(opn) and _TIME_RE.match(cls):
            opn, cls = _clamp(opn), _clamp(cls)
            if opn < cls:  # ignore zero/negative-length days
                cleaned[key] = {"open": opn, "close": cls}
    return cleaned or None


def _open_now(hours: dict | None) -> tuple[bool, str | None, str | None]:
    """Return (is_open, today_open, today_close) in Africa/Lagos time."""
    if not hours:
        return (False, None, None)
    from datetime import datetime

    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("Africa/Lagos"))
    today = hours.get(str(now.weekday()))
    if not today:
        return (False, None, None)
    opn, cls = today.get("open"), today.get("close")
    hm = now.strftime("%H:%M")
    is_open = bool(opn and cls and opn <= hm <= cls)
    return (is_open, opn, cls)


@router.post("/storefront/enable", response_model=StorefrontOut)
def enable_storefront(
    payload: StorefrontEnableIn,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> StorefrontOut:
    """Enable the public storefront and return the shareable link."""
    user = db.query(models.User).filter(models.User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if payload.slug:
        slug = payload.slug.strip().lower()
        if not _SLUG_RE.match(slug):
            raise HTTPException(
                status_code=400,
                detail="Slug must be 3–60 chars: lowercase letters, numbers, hyphens.",
            )
    else:
        slug = user.storefront_slug or _slugify(user.business_name or user.name or f"shop-{user.id}")

    slug = _unique_slug(db, slug, user.id)

    user.storefront_slug = slug
    user.storefront_enabled = True
    if payload.description is not None:
        user.storefront_description = payload.description.strip() or None
    db.commit()
    logger.info("Storefront enabled for user %s -> %s", user.id, slug)
    return _storefront_out(db, user)


def _apply_storefront_profile(db: Session, user, payload: StorefrontUpdateIn) -> None:
    """Persist the optional storefront profile fields that were provided."""
    if payload.description is not None:
        user.storefront_description = payload.description.strip() or None
    if payload.address is not None:
        user.storefront_address = payload.address.strip() or None
    if payload.city is not None:
        user.storefront_city = payload.city.strip() or None
    if payload.state is not None:
        user.storefront_state = payload.state.strip() or None
    if payload.hours is not None:
        user.storefront_hours = _clean_hours(payload.hours)
    if payload.announcement is not None:
        user.storefront_announcement = payload.announcement.strip() or None
    if payload.social_promotion_opt_in is not None:
        user.social_promotion_opt_in = payload.social_promotion_opt_in
    if payload.booking_capacity is not None:
        user.booking_capacity = payload.booking_capacity
    for field in ("appt_reminders_enabled", "reschedule_cutoff_hours", "max_reschedules", "cancel_keeps_deposit"):
        if getattr(payload, field) is not None:
            setattr(user, field, getattr(payload, field))
    if payload.cancellation_policy is not None:
        user.cancellation_policy = payload.cancellation_policy.strip() or None
    if payload.links is not None:
        try:
            user.storefront_links = clean_links(payload.links.model_dump())
        except LinkError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/storefront", response_model=StorefrontOut)
def update_storefront(
    payload: StorefrontUpdateIn,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> StorefrontOut:
    """Update the storefront profile (description, location, hours, delivery…)."""
    user = db.query(models.User).filter(models.User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    # Optional store-URL change (validated + made unique). Renaming the business
    # does NOT auto-change the slug, so existing links keep working.
    if payload.slug is not None:
        new_slug = _slugify(payload.slug)
        if not new_slug or new_slug == "shop":
            raise HTTPException(
                status_code=400,
                detail="Choose a valid store link — letters and numbers only.",
            )
        if new_slug != user.storefront_slug:
            user.storefront_slug = _unique_slug(db, new_slug, user.id)
    _apply_storefront_profile(db, user, payload)
    db.commit()
    return _storefront_out(db, user)


@router.get("/storefront", response_model=StorefrontOut)
def get_storefront(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> StorefrontOut:
    """Return the current storefront status + link for the logged-in business."""
    user = db.query(models.User).filter(models.User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return _storefront_out(db, user)


class StorefrontLocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    accuracy: float | None = None  # metres, from the GPS fix (informational)


@router.post("/storefront/location", response_model=StorefrontOut)
def set_storefront_location(
    payload: StorefrontLocationIn,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> StorefrontOut:
    """Save the business's GPS location and derive its state on the SERVER.

    The client sends raw GPS coordinates; we reverse-geocode them ourselves so
    the state used for the escrow same/different-state window is trustworthy and
    can't be spoofed by the client.
    """
    from app.services.geocode_service import reverse_geocode

    user = db.query(models.User).filter(models.User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    state, city = reverse_geocode(payload.lat, payload.lng)
    user.storefront_lat = payload.lat
    user.storefront_lng = payload.lng
    if state:
        user.storefront_state = state
    if city:
        user.storefront_city = city
    db.commit()
    logger.info("Storefront location set for user %s (state=%s, city=%s)", user.id, state, city)
    return _storefront_out(db, user)


@router.post("/storefront/disable", response_model=StorefrontOut)
def disable_storefront(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> StorefrontOut:
    """Hide the public storefront (keeps the slug for later re-enable)."""
    user = db.query(models.User).filter(models.User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.storefront_enabled = False
    db.commit()
    return StorefrontOut(enabled=False, slug=user.storefront_slug, link=None)


class ScanToPayOut(BaseModel):
    pay_url: str
    qr_png: str  # data:image/png;base64,... — display, print or share
    barcode: str


def _qr_data_url(data: str) -> str:
    """Render a URL as a scannable QR PNG (base64 data URL)."""
    import base64
    import io

    import qrcode

    qr = qrcode.QRCode(version=1, box_size=10, border=2)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


@router.get("/products/{product_id}/scan-to-pay", response_model=ScanToPayOut)
def product_scan_to_pay(
    product_id: int,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> ScanToPayOut:
    """Generate a scan-to-pay QR code for one product.

    Customers scan it to open the product on the business's storefront and pay
    online. The product's barcode is auto-generated on first use, so the
    business never has to type one. Requires the storefront to be enabled —
    that's where the customer actually pays.
    """
    user = db.query(models.User).filter(models.User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    product = db.query(Product).filter(Product.id == product_id, Product.user_id == current_user_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    if not (user.storefront_enabled and user.storefront_slug):
        raise HTTPException(
            status_code=400,
            detail="Turn on your storefront first — that's where customers pay after scanning.",
        )

    # Auto-generate the barcode once, on demand (never manual for the user).
    if not (product.barcode or "").strip():
        import secrets

        product.barcode = "".join(secrets.choice("0123456789") for _ in range(12))
        db.commit()

    pay_url = f"{settings.FRONTEND_URL}/store/{user.storefront_slug}?p={product.id}"
    return ScanToPayOut(pay_url=pay_url, qr_png=_qr_data_url(pay_url), barcode=product.barcode)


class StorefrontQrOut(BaseModel):
    link: str
    qr_png: str  # data:image/png;base64,... — print, display or share


@router.get("/storefront/qr", response_model=StorefrontQrOut)
def storefront_qr(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> StorefrontQrOut:
    """Shareable QR code that opens the whole storefront when scanned.

    Anyone who scans it lands on the business's public catalog and can browse
    and order. Requires the storefront to be enabled.
    """
    user = db.query(models.User).filter(models.User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if not (user.storefront_enabled and user.storefront_slug):
        raise HTTPException(
            status_code=400,
            detail="Turn on your storefront first to get a shareable QR code.",
        )
    link = _link_for(user.storefront_slug)
    return StorefrontQrOut(link=link, qr_png=_qr_data_url(link))


@router.get("/categories/{category_id}/qr", response_model=StorefrontQrOut)
def category_qr(
    category_id: int,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> StorefrontQrOut:
    """Shareable QR code that opens the storefront filtered to ONE category.

    Print it next to a shelf/section (e.g. "Drinks", "Cooked Food") so a customer
    scans straight to those items and orders. Requires the storefront enabled.
    """
    user = db.query(models.User).filter(models.User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    category = (
        db.query(ProductCategory)
        .filter(
            ProductCategory.id == category_id,
            ProductCategory.user_id == current_user_id,
        )
        .first()
    )
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    if not (user.storefront_enabled and user.storefront_slug):
        raise HTTPException(
            status_code=400,
            detail="Turn on your storefront first — that's where customers browse after scanning.",
        )
    link = f"{settings.FRONTEND_URL}/store/{user.storefront_slug}" f"?category_id={category.id}"
    return StorefrontQrOut(link=link, qr_png=_qr_data_url(link))


# ── Business-facing storefront order (escrow) status + delivery proof ──


def _delivery_status_label(code: str | None, service_type: str | None = None) -> str | None:
    """Friendly, buyer-facing label for a normalized courier status code."""
    from app.services.shipping.shipbubble import status_label

    if code == "booked":
        return (
            "Booking confirmed — awaiting drop-off at the courier station"
            if service_type == "dropoff"
            else "Booking confirmed — awaiting courier pickup"
        )
    return status_label(code)


def _escrow_summary(escrow: models.StorefrontOrderEscrow, buyer: models.Customer | None) -> dict:
    """Business-safe escrow summary. NEVER includes the buyer-only delivery code."""
    from app.services.escrow_service import order_next_step

    delivery_status = escrow.effective_delivery_status
    return {
        "next_step": order_next_step(escrow),
        "status": escrow.status,
        "held": escrow.status == "held",
        "release_due_at": escrow.release_due_at.isoformat() if escrow.release_due_at else None,
        "confirmed_at": escrow.confirmed_at.isoformat() if escrow.confirmed_at else None,
        "settle_at": escrow.settle_at.isoformat() if escrow.settle_at else None,
        "release_approved_at": escrow.release_approved_at.isoformat() if escrow.release_approved_at else None,
        "payout_pending": (
            bool(escrow.transfer_reference) and not escrow.transfer_not_submitted and escrow.status == "held"
        ),
        "delivered_at": (escrow.seller_marked_delivered_at.isoformat() if escrow.seller_marked_delivered_at else None),
        "delivery_proof_note": escrow.delivery_proof_note,
        "delivery_proof_url": _presign(escrow.delivery_proof_url),
        "dispatched_at": (escrow.seller_dispatched_at.isoformat() if escrow.seller_dispatched_at else None),
        "dispatch_tracking": escrow.dispatch_tracking,
        "dispatch_note": escrow.dispatch_note,
        "dispatch_carrier": escrow.dispatch_carrier,
        "dispatch_eta": escrow.dispatch_eta.isoformat() if escrow.dispatch_eta else None,
        "dispatch_tracking_url": escrow.shipbubble_tracking_url,
        "delivery_status": delivery_status,
        "delivery_status_label": _delivery_status_label(delivery_status, escrow.delivery_service_type),
        "delivery_status_at": escrow.delivery_status_at.isoformat() if escrow.delivery_status_at else None,
        "delivery_courier": escrow.delivery_courier,
        "requires_delivery": bool(getattr(escrow, "requires_delivery", True)),
        "delivery_service_type": escrow.delivery_service_type,
        "delivery_dropoff_station": escrow.delivery_dropoff_station,
        "dispatch_proof_url": _presign(escrow.dispatch_proof_url),
        "held_for_review": bool(escrow.held_for_review),
        "gross_naira": round((escrow.gross_kobo or 0) / 100, 2),
        "payout_naira": round((escrow.payout_kobo or 0) / 100, 2),
        "customer_name": buyer.name if buyer else None,
        # For automated courier deliveries the courier handles buyer contact —
        # don't expose the buyer's phone to the seller.
        "customer_phone": (None if escrow.delivery_courier else (buyer.phone if buyer else None)),
    }


def _load_owner_escrow(db: Session, user_id: int, invoice_public_id: str):
    """Return (escrow, buyer) for a storefront order owned by this user, or None."""
    row = (
        db.query(models.StorefrontOrderEscrow, models.Customer)
        .join(models.Invoice, models.StorefrontOrderEscrow.invoice_id == models.Invoice.id)
        .outerjoin(models.Customer, models.Invoice.customer_id == models.Customer.id)
        .filter(
            models.Invoice.invoice_id == invoice_public_id,
            models.StorefrontOrderEscrow.seller_id == user_id,
        )
        .first()
    )
    return row  # (escrow, customer) or None


@router.get("/storefront/escrow/history")
def escrow_history(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Seller only, newest first. Optional international_fees amounts are integer kobo."""
    escrow = models.StorefrontOrderEscrow
    rows = (
        seller_settlements(db, current_user_id)
        .order_by(escrow.created_at.desc(), escrow.id.desc())
        .offset(offset)
        .limit(limit + 1)
        .all()
    )
    return {"items": [settlement_item(*row) for row in rows[:limit]], "has_more": len(rows) > limit}


@router.get("/storefront/orders/{invoice_id}/settlement-receipt")
def settlement_receipt(
    invoice_id: str,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Seller-only receipt for a released payout; never a customer payment receipt."""
    row = (
        seller_settlements(db, current_user_id)
        .filter(models.Invoice.invoice_id == invoice_id, models.StorefrontOrderEscrow.status == "released")
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Settlement receipt not found")
    return settlement_item(*row)


@router.get("/storefront/orders/{invoice_id}")
def get_order_escrow(
    invoice_id: str,
    data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
    current_user_id: Annotated[int, Depends(get_current_user_id)],
) -> dict:
    """Business: buyer-protection status for one of your storefront orders.

    Scoped to the account owner so invited team members (shared workspace) see
    and manage the same orders, mirroring the invoice endpoints.
    """
    row = _load_owner_escrow(db, data_owner_id, invoice_id)
    if not row:
        return {"escrow": None}
    escrow, buyer = row
    summary = _escrow_summary(escrow, buyer)
    if current_user_id == escrow.seller_id and escrow.charge_reference:
        row = seller_settlements(db, current_user_id).filter(models.StorefrontOrderEscrow.id == escrow.id).first()
        if row and (fees := international_fees(row[2], escrow)):
            summary["international_fees"] = fees
    # Buyer/system messages the seller hasn't opened yet (for the unread badge).
    summary["unread_messages"] = (
        db.query(func.count(models.OrderMessage.id))
        .filter(
            models.OrderMessage.escrow_id == escrow.id,
            models.OrderMessage.sender_role != "seller",
            models.OrderMessage.blocked.is_(False),
            models.OrderMessage.read_at.is_(None),
        )
        .scalar()
    ) or 0
    return {"escrow": summary}


async def _save_proof_photo(escrow: models.StorefrontOrderEscrow, file: UploadFile, *, prefix: str) -> str:
    """Validate + store a seller proof photo (delivery or dispatch) to S3.

    Shared by the mark-delivered and mark-sent endpoints: enforces image type,
    5MB cap and magic-byte check, then uploads under ``{prefix}/escrow_{id}.{ext}``.
    """
    from app.storage.s3_client import s3_client
    from app.utils.file_validation import get_safe_extension, validate_file_magic_bytes

    allowed = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
    if not file.content_type or file.content_type not in allowed:
        raise HTTPException(status_code=400, detail="Proof must be a PNG, JPG or WEBP image.")
    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Image exceeds the 5MB limit.")
    if not validate_file_magic_bytes(content, file.content_type):
        raise HTTPException(status_code=400, detail="File content does not match its type.")
    ext = get_safe_extension(file.filename, file.content_type)
    key = f"{prefix}/escrow_{escrow.id}.{ext}"
    return await s3_client.upload_file(content, key, content_type=file.content_type)


@router.post("/storefront/orders/{invoice_id}/mark-delivered")
@limiter.limit("30/minute")
async def mark_order_delivered(
    request: Request,
    invoice_id: str,
    data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
    note: Annotated[str | None, Form()] = None,
    file: Annotated[UploadFile | None, File()] = None,
) -> dict:
    """Business: mark a storefront order delivered, with an optional proof photo.

    This is your evidence if the buyer later falsely claims non-delivery — it
    does NOT release funds (only the buyer's code or the window does that).
    Scoped to the account owner so invited team members can act on shared orders.
    """
    row = _load_owner_escrow(db, data_owner_id, invoice_id)
    if not row:
        raise HTTPException(status_code=404, detail="Order not found.")
    escrow, buyer = row
    if escrow.status not in {"held", "disputed"}:
        raise HTTPException(status_code=409, detail="Delivery evidence can only be added to paid, open orders.")

    import datetime as dt

    proof_url = escrow.delivery_proof_url
    if file is not None and file.filename:
        proof_url = await _save_proof_photo(escrow, file, prefix="delivery-proof")

    escrow.seller_marked_delivered_at = dt.datetime.now(dt.timezone.utc)
    if note is not None:
        escrow.delivery_proof_note = note.strip()[:255] or None
    escrow.delivery_proof_url = proof_url
    db.commit()
    db.refresh(escrow)
    logger.info("Seller %s marked order %s delivered", data_owner_id, invoice_id)
    return {"escrow": _escrow_summary(escrow, buyer)}


def _book_courier_pickup(escrow_id: int, invoice_id: str) -> None:
    """Claim a persisted request before contacting the courier; never retry an unknown outcome."""
    import datetime as dt

    from app.db.session import SessionLocal
    from app.services.escrow_service import add_business_days
    from app.services.shipping import shipbubble

    with SessionLocal() as db:
        claimed = db.query(models.StorefrontOrderEscrow).filter(
            models.StorefrontOrderEscrow.id == escrow_id,
            models.StorefrontOrderEscrow.status == "held",
            models.StorefrontOrderEscrow.held_for_review.is_(False),
            models.StorefrontOrderEscrow.confirmed_at.is_(None),
            models.StorefrontOrderEscrow.delivery_status == "booking_pending",
            models.StorefrontOrderEscrow.shipbubble_order_id.is_(None),
            models.StorefrontOrderEscrow.dispatch_proof_url.isnot(None),
            models.StorefrontOrderEscrow.requires_delivery.is_(True),
        ).update(
            {"delivery_status": "booking_in_progress", "delivery_status_at": dt.datetime.now(dt.timezone.utc)},
            synchronize_session=False,
        )
        db.commit()
        if not claimed:
            logger.info("Courier booking request %s already claimed or no longer eligible", invoice_id)
            return
        escrow = db.query(models.StorefrontOrderEscrow).filter_by(id=escrow_id).with_for_update().one()
        try:
            if escrow.status != "held" or escrow.held_for_review or escrow.confirmed_at:
                raise shipbubble.BookingRejected("Order is no longer eligible for booking")
            if not settings.SHIPBUBBLE_CHECKOUT_ENABLED:
                raise shipbubble.BookingRejected("Courier checkout is disabled")
            if not (escrow.delivery_request_token and escrow.delivery_courier_id and escrow.delivery_service_code):
                raise shipbubble.BookingRejected("Courier booking details are incomplete")
            booking = shipbubble.create_shipment(
                request_token=escrow.delivery_request_token,
                courier_id=escrow.delivery_courier_id,
                service_code=escrow.delivery_service_code,
            )
            if not (booking and booking.get("order_id")):
                raise shipbubble.BookingOutcomeUnknown("Courier did not return a booking ID")
        except shipbubble.BookingRejected as exc:
            logger.warning("Courier rejected order %s: %s", invoice_id, exc)
            escrow.delivery_status = "booking_failed"
        except shipbubble.BookingOutcomeUnknown as exc:
            logger.error("Courier booking outcome unknown for order %s: %s", invoice_id, exc)
            escrow.delivery_status = "booking_unknown"
        else:
            escrow.shipbubble_order_id = str(booking["order_id"])[:60]
            escrow.shipbubble_tracking_url = booking.get("tracking_url") or None
            if booking.get("courier") and not escrow.dispatch_carrier:
                escrow.dispatch_carrier = str(booking["courier"])[:80]
            escrow.delivery_status = "booked"
            escrow.delivery_booked_at = dt.datetime.now(dt.timezone.utc)
            escrow.release_due_at = add_business_days(
                dt.datetime.now(dt.timezone.utc),
                settings.ESCROW_MAX_DELIVERY_DAYS,
            )
            logger.info(
                "Booked Shipbubble shipment %s for order %s (background)",
                booking["order_id"],
                invoice_id,
            )
        escrow.delivery_status_at = dt.datetime.now(dt.timezone.utc)
        db.commit()
        if escrow.delivery_status == "booked":
            handover = (
                "The seller must take the parcel to the designated drop-off station."
                if escrow.delivery_service_type == "dropoff"
                else "Awaiting collection from the seller by the courier."
            )
            _store_system_message(db, escrow, f"Courier booking confirmed. {handover}")
        else:
            _store_system_message(db, escrow, "Courier booking is not confirmed. The order is not marked as sent.")
        db.commit()


@router.post("/storefront/orders/{invoice_id}/mark-sent")
@limiter.limit("30/minute")
async def mark_order_sent(
    request: Request,
    invoice_id: str,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
    background_tasks: BackgroundTasks,
    tracking: Annotated[str | None, Form()] = None,
    note: Annotated[str | None, Form()] = None,
    carrier: Annotated[str | None, Form()] = None,
    eta: Annotated[str | None, Form()] = None,
    file: Annotated[UploadFile | None, File()] = None,
) -> dict:
    """Request a courier booking, or record dispatch for a manually shipped order.

    A package photo is required. Booking does not imply collection or release funds.

    Scoped to the account owner (data_owner_id) so invited team members can act
    on shared orders; current_user_id is still logged as the actual actor.
    """
    row = _load_owner_escrow(db, data_owner_id, invoice_id)
    if not row:
        raise HTTPException(status_code=404, detail="Order not found.")
    escrow, buyer = row

    import datetime as dt
    import time

    logger.info(
        "mark-sent request: order=%s seller=%s has_file=%s",
        invoice_id,
        current_user_id,
        bool(file is not None and file.filename),
    )
    db.refresh(escrow, with_for_update=True)
    courier_order = bool(escrow.delivery_courier_id or escrow.delivery_courier or escrow.shipbubble_order_id)
    if courier_order:
        from app.services.shipping import shipbubble

        if not escrow.delivery_status and escrow.effective_delivery_status == "booking_unknown":
            escrow.delivery_status = "booking_unknown"
            escrow.delivery_status_at = dt.datetime.now(dt.timezone.utc)
            db.commit()
            logger.warning("Legacy courier booking for %s requires reconciliation before retrying", invoice_id)
        if escrow.shipbubble_order_id or escrow.delivery_status in {
            "booking_pending", "booking_in_progress", "booking_unknown",
        }:
            return {"escrow": _escrow_summary(escrow, buyer)}
        if escrow.status != "held" or escrow.held_for_review or escrow.confirmed_at:
            raise HTTPException(status_code=409, detail="This order is not eligible for courier booking.")
        if not settings.SHIPBUBBLE_CHECKOUT_ENABLED or not shipbubble.enabled():
            raise HTTPException(status_code=503, detail="Courier booking is unavailable. Contact support.")
        if not (escrow.delivery_request_token and escrow.delivery_courier_id and escrow.delivery_service_code):
            raise HTTPException(
                status_code=409, detail="Courier details are incomplete. Contact support before booking."
            )

    # A photo of the packaged item is REQUIRED — it's the proof of quality and
    # shipment (and the buyer sees it), so a "sent out" mark is never empty.
    if not (file is not None and file.filename) and not escrow.dispatch_proof_url:
        raise HTTPException(status_code=400, detail="A photo of the packaged item is required to mark it sent out.")

    proof_url = escrow.dispatch_proof_url
    if file is not None and file.filename:
        _t0 = time.monotonic()
        proof_url = await _save_proof_photo(escrow, file, prefix="dispatch-proof")
        logger.info("mark-sent photo stored for %s in %.2fs", invoice_id, time.monotonic() - _t0)

    if not courier_order:
        escrow.seller_dispatched_at = dt.datetime.now(dt.timezone.utc)
    if tracking is not None:
        escrow.dispatch_tracking = tracking.strip()[:120] or None
    if note is not None:
        escrow.dispatch_note = note.strip()[:255] or None
    if carrier is not None:
        escrow.dispatch_carrier = carrier.strip()[:80] or None
    if eta is not None:
        # Accept an ISO date (YYYY-MM-DD); ignore anything unparseable.
        raw_eta = eta.strip()
        if raw_eta:
            try:
                escrow.dispatch_eta = dt.date.fromisoformat(raw_eta[:10])
            except ValueError:
                pass
        else:
            escrow.dispatch_eta = None
    escrow.dispatch_proof_url = proof_url
    if courier_order:
        escrow.delivery_status = "booking_pending"
        escrow.delivery_status_at = dt.datetime.now(dt.timezone.utc)
    db.commit()
    db.refresh(escrow)

    if courier_order:
        from app.workers.tasks.escrow_tasks import enqueue_courier_booking

        background_tasks.add_task(enqueue_courier_booking, escrow.id, invoice_id)
        return {"escrow": _escrow_summary(escrow, buyer)}

    # Tell the buyer their order is on the way (system notice in the thread).
    try:
        parts = ["📦 Your order has been sent out."]
        if escrow.dispatch_carrier:
            parts.append(f"Courier: {escrow.dispatch_carrier}.")
        if escrow.dispatch_tracking:
            parts.append(f"Tracking: {escrow.dispatch_tracking}.")
        if escrow.dispatch_eta:
            parts.append(f"Expected delivery: {escrow.dispatch_eta.strftime('%a %d %b %Y')}.")
        _store_system_message(db, escrow, " ".join(parts))
    except Exception:  # noqa: BLE001
        logger.exception("Failed to post dispatch notice for order %s", invoice_id)

    logger.info("Seller %s marked order %s sent out", current_user_id, invoice_id)
    return {"escrow": _escrow_summary(escrow, buyer)}


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


@public_router.get("/store/{slug}", dependencies=[Depends(_no_store)])
@limiter.limit("30/minute")
def get_public_storefront(request: Request, slug: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    """Public: a business's shareable inventory catalog."""
    from sqlalchemy.orm import joinedload

    from app.api.routes_stays import public_rules

    owner = db.query(models.User).filter(models.User.storefront_slug == slug.lower()).first()
    if not owner:
        raise HTTPException(status_code=404, detail="Storefront not found")

    # Slug exists but the store isn't live — the owner hasn't enabled it yet, or
    # it's under moderation. Return a graceful "offline" payload (HTTP 200) so a
    # shared link degrades to a friendly message instead of a dead 404.
    if not owner.storefront_enabled or owner.store_status != "active":
        reason = owner.store_status if owner.store_status in ("suspended", "delisted") else "disabled"
        return {
            "slug": slug.lower(),
            "business_name": owner.business_name or owner.name,
            "offline": True,
            "offline_reason": reason,
        }

    # Discovery analytics: count this view (best-effort, never blocks the page).
    try:
        owner.storefront_views = (owner.storefront_views or 0) + 1
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()

    products = (
        db.query(Product)
        .options(joinedload(Product.category))
        .filter(
            Product.user_id == owner.id,
            # Buyer protection: only list items that show a description AND a
            # photo, so buyers (and dispute reviews) can see exactly what was
            # ordered. Same rule as the live-search gate
            # (_listable_product_conditions) so a listed store is never empty.
            *_listable_product_conditions(),
        )
        .order_by(Product.storefront_featured.desc(), Product.name.asc())
        .all()
    )

    from app.services import tickets

    events = tickets.events_for_products(db, (p.id for p in products))
    # Past events drop off the store; started or sold-out ones stay visible but can't be bought.
    products = [p for p in products if p.id not in events or tickets.sale_state(events[p.id], p) != "ended"]

    is_open, open_from, open_to = _open_now(owner.storefront_hours)

    reviews = (
        db.query(models.StorefrontReview)
        .filter(
            models.StorefrontReview.user_id == owner.id,
            models.StorefrontReview.approved.is_(True),
        )
        .all()
    )
    review_count = len(reviews)
    review_avg = round(sum(r.rating for r in reviews) / review_count, 1) if review_count else None

    address_parts = [owner.storefront_address, owner.storefront_city, owner.storefront_state]
    full_address = ", ".join(p for p in address_parts if p) or None

    from app.services.flutterwave_subaccount_service import split_settlement_frozen
    from app.services.merchant_payment_policy import merchant_cards_available, merchant_collection_provider

    flutterwave = merchant_collection_provider(owner) == "flutterwave"
    provider_ready = bool(
        settings.ESCROW_ENABLED
        and (settings.FLUTTERWAVE_SECRET if flutterwave else settings.PAYSTACK_SECRET)
    )

    return {
        "slug": slug.lower(),
        "business_name": owner.business_name or owner.name,
        **public_verification(owner),
        # The owner's chosen niche (None until chosen); the frontend picks CTA wording from it.
        "business_niche": owner.business_niche,
        "description": owner.storefront_description,
        "logo_url": _presign(owner.logo_url, expires_in=_PUBLIC_ASSET_TTL),
        "storefront_cover_url": _presign(owner.storefront_cover_url, expires_in=_PUBLIC_ASSET_TTL),
        "online_payments_enabled": owner.online_payments_active,
        "usdt_checkout_available": bitnob_available(owner),
        "crypto_assets": checkout_assets() if bitnob_available(owner) else [],
        "international_cards_available": bool(
            owner.online_payments_active and not split_settlement_frozen(owner)
            and provider_ready and merchant_cards_available(owner)
        ),
        "whatsapp_url": _wa_url(owner),
        "announcement": owner.storefront_announcement,
        "links": public_links(owner.storefront_links),
        "location": {
            "address": full_address,
            "city": owner.storefront_city,
            "state": owner.storefront_state,
            "maps_url": (
                f"https://www.google.com/maps/search/?api=1&query=" f"{quote_plus(full_address)}"
                if full_address
                else None
            ),
        },
        "hours": owner.storefront_hours,
        # Booking terms shown before a customer books a time slot (FCCPC: state charges upfront).
        "booking_policy": appointments.policy(owner),
        "open_now": is_open,
        "open_from": open_from,
        "open_to": open_to,
        "reviews": {"count": review_count, "average": review_avg},
        "products": [
            {
                "id": p.id,
                "name": p.name,
                "description": p.description,
                "price": float(_storefront_price(p)) if p.selling_price is not None else None,
                "original_price": float(p.selling_price) if p.selling_price is not None else None,
                "discount_percent": p.storefront_discount_percent,
                "featured": p.storefront_featured,
                "bundle_label": p.storefront_bundle_label,
                "unit": p.unit,
                "category": p.category.name if p.category else None,
                "category_id": p.category_id,
                "image_url": _presign(p.image_url, expires_in=_PUBLIC_ASSET_TTL),
                "in_stock": ((not p.track_stock) or (p.quantity_in_stock > 0))
                and (p.id not in events or tickets.sale_state(events[p.id], p) == "on_sale"),
                "event": tickets.public_event(events.get(p.id), p),
                "fulfilment_type": getattr(p, "fulfilment_type", "physical"),
                "duration_minutes": (getattr(p, "duration_minutes", None) or 60)
                if getattr(p, "fulfilment_type", "physical") == "service" else None,
                # Category pack fee (₦) — one flat pack is added to an order that
                # contains any packaged item; the frontend shows it in the total.
                "pack_price": (float(p.category.pack_price) if p.category and p.category.pack_price else None),
                # Stay units: booking rules and prices only — never the address or directions.
                "stay": public_rules(p) if getattr(p, "fulfilment_type", None) == "stay" else None,
                # Item options and checkout questions; add-on prices are re-checked at checkout.
                "option_groups": getattr(p, "option_groups", None) or None,
                "checkout_questions": getattr(p, "checkout_questions", None) or None,
                "deposit_percent": getattr(p, "deposit_percent", None),
                "allow_repeat": bool(getattr(p, "allow_repeat", False)),
            }
            for p in products
        ],
    }


@public_router.post(
    "/store/{slug}/shopping-assistant", response_model=BuyerShoppingResponse, dependencies=[Depends(_no_store)]
)
@limiter.limit("10/minute")
async def ask_storefront_shopping_assistant(
    request: Request,
    slug: str,
    payload: BuyerShoppingRequest,
    db: Annotated[Session, Depends(get_db)],
) -> BuyerShoppingResponse:
    """Recommend only currently visible, available products from this store."""
    from sqlalchemy.orm import joinedload

    owner = db.query(models.User).filter(models.User.storefront_slug == slug.lower()).first()
    if not owner or not owner.storefront_enabled or owner.store_status != "active":
        raise HTTPException(status_code=404, detail="Storefront not found")
    if not merchant_verified(owner):
        raise HTTPException(status_code=403, detail="Shopping assistant unavailable for this store")

    products = (
        db.query(Product)
        .options(joinedload(Product.category))
        .filter(Product.user_id == owner.id, *_listable_product_conditions())
        .order_by(Product.storefront_featured.desc(), Product.name.asc())
        .all()
    )
    result = await BuyerShoppingAssistantService(db).recommend(
        owner_id=owner.id,
        query=payload.query,
        products=products,
        cart_product_ids=payload.cart_product_ids,
    )
    return BuyerShoppingResponse(**result)


def storefront_search_checks(db: Session):
    """Select these predicates for admin diagnostics and filter by them for shoppers."""
    user = models.User
    products = db.query(Product.user_id).filter(*_listable_product_conditions()).distinct()
    return {
        "Storefront turned off": user.storefront_enabled.is_(True),
        "Store not active": user.store_status == "active",
        "Owner flagged for review": user.flagged_for_review.is_(False),
        "No storefront link": func.trim(user.storefront_slug) != "",
        "No logo": func.trim(user.logo_url) != "",
        "Online payments not set up": user.online_payments_active,
        "No shopper-ready product (needs an active item with a photo and description)": user.id.in_(products),
        "No store description": func.trim(user.storefront_description) != "",
        "No location set": func.trim(user.storefront_state) != "",
    }


def live_storefronts_query(db: Session):
    """Discovery is independent of business verification and financial privileges."""
    return db.query(models.User).filter(*storefront_search_checks(db).values())


def count_live_storefronts(db: Session) -> int:
    """Number of storefronts visible in the public marketplace/global search."""
    return live_storefronts_query(db).count()


@public_router.get("/stores", dependencies=[Depends(_no_store)])
@limiter.limit("30/minute")
def list_public_stores(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    page: int = 1,
    page_size: int = 24,
    q: str | None = None,
) -> dict:
    """Public marketplace directory + global search across ALL stores.

    Listing gate: active, unflagged businesses that opted in AND have a logo AND online
    payments AND a shopper-visible product AND a description
    AND a location are listed — the SAME gate as the admin "Live in search"
    metric (``live_storefronts_query``). When ``q`` is given it searches business
    name, description, city/state and product names + categories across every
    store, so a shopper can find an item and pick which store to buy it from.
    """
    from sqlalchemy import or_

    from app.models.inventory_models import ProductCategory

    page = max(1, page)
    page_size = min(max(1, page_size), 48)
    term = (q or "").strip()

    # Single source of truth: the exact same gate as the "Live in search" count,
    # so the directory and the admin metric always agree.
    base = live_storefronts_query(db)

    if term:
        like = f"%{term}%"
        product_match_ids = (
            db.query(Product.user_id)
            .outerjoin(ProductCategory, Product.category_id == ProductCategory.id)
            .filter(
                *_listable_product_conditions(),
                or_(Product.name.ilike(like), ProductCategory.name.ilike(like)),
            )
            .distinct()
            .subquery()
        )
        base = base.filter(
            or_(
                models.User.business_name.ilike(like),
                models.User.name.ilike(like),
                models.User.storefront_description.ilike(like),
                models.User.storefront_city.ilike(like),
                models.User.storefront_state.ilike(like),
                models.User.id.in_(db.query(product_match_ids)),
            )
        )

    start = (page - 1) * page_size
    total = base.count()
    owners = (
        base.populate_existing()
        .options(selectinload(models.User.tax_profile), selectinload(models.User.merchant_verifications))
        .order_by(models.User.storefront_slug.asc(), models.User.id)
        .offset(start).limit(page_size).all()
    )

    # For search results, surface up to 3 matching product names per store.
    matched: dict[int, list[str]] = {}
    if term and owners:
        like = f"%{term}%"
        rows = (
            db.query(Product.user_id, Product.name)
            .outerjoin(ProductCategory, Product.category_id == ProductCategory.id)
            .filter(
                Product.user_id.in_([o.id for o in owners]),
                *_listable_product_conditions(),
                or_(Product.name.ilike(like), ProductCategory.name.ilike(like)),
            )
            .all()
        )
        for uid, pname in rows:
            lst = matched.setdefault(uid, [])
            if len(lst) < 3 and pname not in lst:
                lst.append(pname)

    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "query": term or None,
        "stores": [
            {
                "slug": o.storefront_slug,
                **public_verification(o),
                "business_name": o.business_name or o.name,
                "logo_url": _presign(o.logo_url),
                "description": o.storefront_description,
                "location": ", ".join(p for p in [o.storefront_city, o.storefront_state] if p) or None,
                "matched_products": matched.get(o.id, []),
            }
            for o in owners
        ],
    }


@public_router.post("/store/{slug}/delivery-quote")
@limiter.limit("10/minute")
async def store_delivery_quote(
    request: Request,
    slug: str,
    payload: StoreOrderIn,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Public: live courier delivery options for a prospective order (buyer pays
    delivery). Returns ``{"enabled": False, "options": []}`` unless the Shipbubble
    integration is switched on with a key + funded wallet — so the manual dispatch
    flow is the default and nothing here can break checkout.

    Cost-abuse hardened: identical quotes are cached briefly and per-store fresh
    fetches are capped daily, so this public endpoint can't be used to burn the
    Shipbubble quota (or as a free address-validation oracle).
    """
    from app.services.shipping import quote_cache, shipbubble

    if not shipbubble.enabled():
        return {"enabled": False, "options": []}

    slug_l = slug.lower()
    cart_sig = ",".join(sorted(f"{it.product_id}:{it.quantity}" for it in payload.items))
    # 1) Serve an identical recent quote from cache (no Shipbubble calls).
    cached = quote_cache.get_cached(slug_l, payload.customer_lat, payload.customer_lng, cart_sig)
    if cached is not None:
        return cached

    owner = (
        db.query(models.User)
        .filter(
            models.User.storefront_slug == slug_l,
            models.User.storefront_enabled.is_(True),
            models.User.store_status == "active",
        )
        .first()
    )
    if not owner:
        raise HTTPException(status_code=404, detail="Storefront not found")

    # 2) Per-store daily cap on fresh (uncached) quotes — abuse ceiling.
    if not quote_cache.store_quota_ok(slug_l):
        logger.warning("Delivery-quote daily cap hit for store %s", slug_l)
        return {"enabled": True, "options": []}

    quote = _shipbubble_quote(db, owner, payload) or {}
    result = {
        "enabled": True,
        "request_token": quote.get("request_token"),
        "options": [o.as_dict() for o in quote.get("options", [])],
    }
    quote_cache.set_cached(slug_l, payload.customer_lat, payload.customer_lng, cart_sig, result)
    return result


def _shipbubble_quote(db: Session, owner: models.User, payload: StoreOrderIn):
    """Validate both addresses and fetch live courier rates for this order.
    Returns ``{"request_token": str|None, "options": [DeliveryOption]}`` or None
    when the integration is off. Shared by the quote endpoint and checkout so the
    fee charged is always a fresh, server-verified rate (never a client value)."""
    from app.services.shipping import shipbubble

    if not shipbubble.enabled():
        return None

    from app.services.geocode_service import reverse_geocode_address

    # Shipbubble wants a DETAILED address, not "city, state". Use the seller's
    # pinned GPS reverse-geocoded to a street address where possible.
    seller_addr = None
    if owner.storefront_lat is not None and owner.storefront_lng is not None:
        seller_addr = reverse_geocode_address(owner.storefront_lat, owner.storefront_lng)
    if not seller_addr:
        seller_addr = ", ".join(p for p in [owner.storefront_city, owner.storefront_state, "Nigeria"] if p)
    sender_code = shipbubble.validate_address(
        name=shipbubble.clean_name(owner.business_name or owner.name, pad="Store"),
        email=owner.email or "store@suoops.com",
        phone=owner.phone or "",
        address=seller_addr or "Nigeria",
        latitude=owner.storefront_lat,
        longitude=owner.storefront_lng,
    )
    buyer_digits = "".join(ch for ch in payload.customer_phone if ch.isdigit())
    # Buyer's detailed delivery address: reverse-geocode their GPS pin (the same
    # street address we show the seller), plus any landmark note.
    buyer_addr = None
    if payload.customer_lat is not None and payload.customer_lng is not None:
        buyer_addr = reverse_geocode_address(payload.customer_lat, payload.customer_lng)
    buyer_addr = ", ".join(p for p in [buyer_addr, payload.delivery_note] if p) or "customer location"
    receiver_code = shipbubble.validate_address(
        name=shipbubble.clean_name(payload.customer_name, pad="Buyer"),
        email=f"{buyer_digits or 'buyer'}@buyer.suoops.com",
        phone=payload.customer_phone,
        address=buyer_addr,
        latitude=payload.customer_lat,
        longitude=payload.customer_lng,
    )
    if not (sender_code and receiver_code):
        return {"request_token": None, "options": []}

    prods = {p.id: p for p in db.query(Product).filter(Product.id.in_([it.product_id for it in payload.items])).all()}
    package_items = []
    for it in payload.items:
        p = prods.get(it.product_id)
        package_items.append(
            {
                "name": (getattr(p, "name", None) or "Item")[:60],
                "description": "order item",
                "unit_weight": str(getattr(p, "weight_kg", None) or 0.5),
                "unit_amount": str(int(getattr(p, "selling_price", 0) or 0)),
                "quantity": str(it.quantity),
            }
        )

    rates = shipbubble.fetch_rates(
        sender_address_code=sender_code,
        receiver_address_code=receiver_code,
        package_items=package_items,
    )
    if not rates:
        return {"request_token": None, "options": []}

    # Same-state deliveries should be fast: when the buyer is in the seller's
    # state, only offer couriers that deliver within 24h (same-day / N-hour
    # services), hiding multi-'working day' options. Fall back to all couriers
    # if none qualify, so the buyer is never left with zero delivery choices.
    if settings.STOREFRONT_SAME_STATE_FAST_ONLY and rates.get("options"):
        if _quote_is_same_state(owner, payload):
            fast = [o for o in rates["options"] if shipbubble.within_hours(o, 24)]
            if fast:
                rates["options"] = fast
    return rates


def _quote_is_same_state(owner: models.User, payload: StoreOrderIn) -> bool:
    """True when the buyer's pinned location is in the seller's storefront state."""
    seller_state = getattr(owner, "storefront_state", None)
    if not seller_state or payload.customer_lat is None or payload.customer_lng is None:
        return False
    from app.services.delivery_zones import same_state
    from app.services.geocode_service import reverse_geocode

    buyer_state, _ = reverse_geocode(payload.customer_lat, payload.customer_lng)
    return same_state(seller_state, buyer_state)


def _price_cart(
    db: Session, owner: models.User, payload: StoreCart, *, has_photo: bool | None = None,
) -> tuple[list[dict], Decimal, dict[int, Product]]:
    """Server-side lines and total. ``has_photo`` enforces required photo questions (manual requests)."""
    ids = [i.product_id for i in payload.items]
    from sqlalchemy.orm import joinedload as _joinedload

    products = (
        db.query(Product)
        # Eager-load category so the pack_price + fulfilment_type loops below
        # don't fire an N+1 SELECT per item.
        .options(_joinedload(Product.category))
        .filter(
            Product.user_id == owner.id,
            Product.id.in_(ids),
            *_listable_product_conditions(),
        )
        .all()
    )
    pmap = {p.id: p for p in products}
    from app.services import tickets

    wanted: dict[int, int] = {}
    for item in payload.items:
        wanted[item.product_id] = wanted.get(item.product_id, 0) + item.quantity
    tickets.check_cart(db, pmap, wanted)
    if payload.repeat_interval and not all(
        getattr(pmap.get(item.product_id), "allow_repeat", False) for item in payload.items
    ):
        raise HTTPException(422, "Only some items can be repeated. Remove the others or order once.")
    if any((item.options or item.answers) and not has_config(pmap.get(item.product_id)) for item in payload.items):
        raise HTTPException(422, "Options were sent for an item that has none. Refresh the store.")
    if stay_lines := _price_stay(payload, pmap):
        return stay_lines[0], stay_lines[1], pmap

    lines: list[dict] = []
    total = Decimal("0")
    for item in payload.items:
        product = pmap.get(item.product_id)
        if not product:
            raise HTTPException(status_code=400, detail="One or more products are unavailable.")
        if product.track_stock and product.quantity_in_stock < item.quantity:
            raise HTTPException(
                status_code=400,
                detail=f"{product.name}: only {product.quantity_in_stock} in stock.",
            )
        price = _storefront_price(product)
        extra: dict = {}
        description = product.name
        if has_config(product):
            try:
                priced = price_item(product, item.options, item.answers)
            except OptionError as exc:
                raise HTTPException(422, str(exc)) from exc
            if priced.needs_photo and has_photo is False:
                raise HTTPException(422, f"{product.name}: add a photo for “{priced.photo_label}”.")
            if priced.needs_photo and has_photo:
                priced.answers.append({"question": priced.photo_label, "value": "Photo attached", "type": "photo"})
            price += priced.add_on
            description = priced.describe(product.name)
            extra = priced.snapshot()
        lines.append(
            {
                "description": description,
                "quantity": item.quantity,
                "unit_price": price,
                "product_id": product.id,
                **extra,
            }
        )
        total += price * item.quantity

    if total < 0 or (total == 0 and not free_tickets(db, total, pmap)):
        raise HTTPException(status_code=400, detail="Order total must be greater than zero.")

    # Automatic packaging fee: ONE flat pack per order. If the cart contains any
    # product whose category carries a pack price, add a single "Packaging" line
    # using the highest pack price among those items (the biggest pack covers the
    # whole order). It's part of the seller's goods total, so the seller is paid
    # for it — the buyer never has to remember to add it themselves.
    pack_price = Decimal("0")
    for item in payload.items:
        prod = pmap.get(item.product_id)
        cat = getattr(prod, "category", None) if prod else None
        cat_pack = getattr(cat, "pack_price", None) if cat else None
        if cat_pack and Decimal(cat_pack) > pack_price:
            pack_price = Decimal(cat_pack)
    if pack_price > 0:
        lines.append(
            {
                "description": "Packaging",
                "quantity": 1,
                "unit_price": pack_price,
                "product_id": None,
            }
        )
        total += pack_price
    return lines, total, pmap


def _price_stay(payload: StoreCart, pmap: dict[int, Product]) -> tuple[list[dict], Decimal] | None:
    """Server-side price of a stay cart (one unit type, with dates). ``None`` for other carts."""
    from app.services import stays

    stay = [pmap[item.product_id] for item in payload.items if stays.is_stay(pmap.get(item.product_id))]
    if not stay:
        if payload.check_in or payload.check_out or payload.guests:
            raise HTTPException(422, "Dates and guests are only for stays.")
        return None
    if len(payload.items) != 1:
        others = [pmap.get(item.product_id) for item in payload.items]
        if any(getattr(p, "fulfilment_type", None) == "service" for p in others):
            raise HTTPException(400, "Stays can't be booked together with appointments. Book them separately.")
        raise HTTPException(400, "Book one unit type at a time, with nothing else in the cart.")
    if not (payload.check_in and payload.check_out):
        raise HTTPException(422, "Choose your check-in and check-out dates.")
    try:
        quote = stays.quote(
            stay[0], payload.check_in, payload.check_out, payload.guests or 1, payload.items[0].quantity,
        )
    except stays.StayError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return quote.lines(), quote.total


def _reserve_stay(
    db: Session, owner: models.User, payload: StoreCart, pmap: dict[int, Product], entry: models.StorefrontRequest,
):
    """Lock the unit, re-check the dates and attach the booking to the order. 409 if they were taken."""
    from app.services import stays

    product = pmap[payload.items[0].product_id]
    try:
        booking, _ = stays.reserve(
            db, owner, product, payload.check_in, payload.check_out, payload.guests or 1,
            payload.items[0].quantity, request=entry,
        )
    except stays.StayError as exc:
        db.rollback()
        raise HTTPException(exc.status, str(exc)) from exc
    return booking


def _stay_summary(booking, product: Product) -> str:
    from app.services import stays

    nights = (booking.check_out - booking.check_in).days
    units = f"{booking.units} × " if booking.units > 1 else ""
    return (
        f"{units}{product.name}, {stays.long_date(booking.check_in)} to {stays.long_date(booking.check_out)} "
        f"({nights} night{'s' if nights != 1 else ''}, {booking.guests} guest{'s' if booking.guests != 1 else ''})"
    )


def _notify_order_request(email: str | None, phone: str | None, request_id: int, amount: Decimal) -> None:
    message = (
        f"New storefront request #{request_id} for ₦{amount:,.2f}. No payment has been made.\n"
        "Review the items, then create and send a manual invoice:\n"
        f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/storefront/orders"
    )
    if not orders.notify_seller(email, phone, "New storefront invoice request", message):
        logger.warning("Storefront request %s available in dashboard only", request_id)


def _reference_photo(encoded: str) -> str:
    from PIL import Image, ImageOps

    try:
        content = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(content), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 2_000_000 or getattr(image, "is_animated", False):
                raise ValueError("Unsupported image dimensions or animation")
            photo = ImageOps.exif_transpose(image).convert("RGB")
            photo.thumbnail((800, 800))
            photo.info.clear()
            output = io.BytesIO()
            photo.save(output, format="WEBP", quality=75)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Choose a valid, smaller JPEG, PNG or WebP photo.") from exc
    if output.tell() > 200_000:
        raise HTTPException(422, "Choose a smaller reference photo.")
    return base64.b64encode(output.getvalue()).decode("ascii")


@public_router.post("/store/{slug}/requests", status_code=201)
@limiter.limit("10/hour")
def request_store_invoice(
    request: Request, slug: str, payload: StoreRequestIn, background_tasks: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    from app.utils.feature_gate import MIN_SALE_NAIRA

    owner = _lookup_store(db, slug, lock=True)
    # Free registrations are invoiced here even at stores with online checkout.
    if owner.online_payments_active and payload.expected_total_kobo != 0:
        raise HTTPException(409, "Online checkout is available. Refresh the store to pay online.")
    lines, total, products = _price_cart(db, owner, payload, has_photo=bool(payload.reference_photo))
    if free_tickets(db, total, products):
        if payload.expected_total_kobo != 0:
            raise HTTPException(409, "Prices changed. Refresh the store and review your items.")
        return _register_free(db, owner, payload, lines)
    if owner.online_payments_active:
        raise HTTPException(409, "Online checkout is available. Refresh the store to pay online.")
    is_stay = any(p.fulfilment_type == "stay" for p in products.values())
    if is_stay and payload.needed_by:
        raise HTTPException(422, "Stays use check-in and check-out dates, not a time.")
    physical = any(p.fulfilment_type not in ("service", "digital", "stay") for p in products.values())
    if payload.delivery_address and not physical:
        raise HTTPException(422, "A delivery address is not needed for this order.")
    if payload.fulfilment_method and not physical:
        raise HTTPException(422, "Pickup or delivery is not needed for this order.")
    method = (payload.fulfilment_method or ("delivery" if payload.delivery_address else "pickup")) if physical else None
    from app.services import booking_slots

    # A cart of services at a store with opening hours is a booking: it needs a free slot.
    booking_minutes = 0 if physical or not owner.storefront_hours else booking_slots.service_minutes(
        products, payload.items,
    )
    if booking_minutes and not payload.needed_by:
        raise HTTPException(422, "Choose a date and time for your booking.")
    if not physical and payload.needed_by and owner.storefront_hours:
        if not _within_hours(owner.storefront_hours, payload.needed_by):
            store_name = owner.business_name or owner.name or "the business"
            hours = _hours_summary(owner.storefront_hours)
            raise HTTPException(422, f"Choose a time when {store_name} is open: {hours}.")
    if total < MIN_SALE_NAIRA:
        raise HTTPException(422, f"Minimum order is ₦{MIN_SALE_NAIRA}.")
    if total * 100 != payload.expected_total_kobo:
        raise HTTPException(409, "Prices changed. Refresh the store and review your items.")

    photo = _reference_photo(payload.reference_photo) if payload.reference_photo is not None else None
    snapshot = [{**line, "unit_price": str(line["unit_price"])} for line in lines]
    pending = models.StorefrontRequest
    contact = dict(
        user_id=owner.id, customer_phone=payload.customer_phone or None, customer_email=payload.customer_email,
        delivery_address=payload.delivery_address, fulfilment_method=method, status="pending",
    )
    recent = db.query(pending).filter_by(**contact).filter(
        pending.created_at >= models.utcnow() - timedelta(minutes=5),
    )
    for row in recent:
        if row.lines == snapshot and row.reference_photo == photo and _same_time(row.needed_by, payload.needed_by):
            return {"received": True, "tracking_url": orders.tracking_url(row.tracking_token)}
    # Checked under the store row lock, so two buyers can't both take the last place in a slot.
    if booking_minutes and not booking_slots.is_free(db, owner, payload.needed_by, booking_minutes):
        raise HTTPException(409, "That time is no longer available. Choose another time.")
    entry = pending(
        **contact, customer_name=payload.customer_name, amount=total, lines=snapshot, reference_photo=photo,
        # Stored in UTC: every reader treats a time without an offset as UTC.
        needed_by=payload.needed_by.astimezone(timezone.utc) if payload.needed_by else None,
        tracking_token=orders.new_token(), duration_minutes=booking_minutes or None,
        draft_invoice=orders.draft_invoice(snapshot, total),
    )
    db.add(entry)
    db.flush()
    url = orders.tracking_url(entry.tracking_token)
    repeat_note, repeat_link = "", None
    if payload.repeat_interval:
        from app.services import repeat_orders

        try:
            repeat = repeat_orders.start_from_checkout(db, owner, payload, request=entry)
        except repeat_orders.RepeatError as exc:
            raise HTTPException(422, str(exc)) from exc
        repeat_link = repeat_orders.repeat_url(repeat.token)
        repeat_note = (
            f" You asked to repeat this order {repeat_orders.INTERVAL_LABELS[repeat.interval]}. "
            "It starts once the store sends your first invoice, and each repeat comes with its own invoice. "
            f"Skip or stop any time: {repeat_link}"
        )
    store_name = owner.business_name or owner.name or "the seller"
    seller_phone = owner.phone if owner.phone_verified else None
    if is_stay:
        booking = _reserve_stay(db, owner, payload, products, entry)
        summary = _stay_summary(booking, products[booking.product_id])
        booking.ack_sent_at = models.utcnow()
        background_tasks.add_task(
            orders.notify_seller, owner.email, seller_phone, "New booking request",
            f"New booking request #{entry.id}: {summary} for ₦{total:,.2f}. No payment has been made.\n"
            "The dates are held for 2 hours. Send the invoice now so the guest can pay:\n"
            f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/storefront/orders",
        )
        background_tasks.add_task(
            orders.notify_buyer, payload.customer_email, store_name,
            f"{store_name} received your booking request: {summary}. Your dates are held for 2 hours "
            "while they send your invoice; pay it promptly to secure them.", url, orders.buyer_phones(entry),
        )
    else:
        background_tasks.add_task(_notify_order_request, owner.email, seller_phone, entry.id, total)
        background_tasks.add_task(
            orders.notify_buyer, payload.customer_email, store_name,
            f"{store_name} received your order request. They will review it and send your invoice.{repeat_note}",
            url, orders.buyer_phones(entry),
        )
    db.commit()
    from app.workers.tasks.engagement_tasks import CELEBRATE_FIRST_STORE_ORDER, queue_celebration

    background_tasks.add_task(queue_celebration, owner.id, CELEBRATE_FIRST_STORE_ORDER)
    return {"received": True, "tracking_url": url, **({"repeat_url": repeat_link} if repeat_link else {})}


def free_tickets(db: Session, total: Decimal, products: dict[int, Product]) -> bool:
    """A ₦0 cart of event tickets: a free registration, invoiced at ₦0 on the organiser's wallet fee."""
    from app.services import tickets

    return total == 0 and bool(products) and set(products) <= set(tickets.events_for_products(db, products))


FREE_REGISTRATION_PAUSED = (
    "Registration is paused for now. {store} has been told; please try again later."
)


def _register_free(db: Session, owner: models.User, payload: StoreRequestIn, lines: list[dict]) -> dict:
    """Free tickets still go through an invoice: a ₦0 invoice to the attendee, settled at once.

    The organiser's wallet pays the minimum invoice fee when it is created; the paid
    invoice issues the tickets and sends the attendee their receipt and tickets.
    """
    from app.core.exceptions import InvoiceBalanceExhaustedError
    from app.services.invoice_service import build_invoice_service

    store_name = owner.business_name or owner.name or "The organiser"
    email = (payload.customer_email or "").lower() or None
    from sqlalchemy import or_

    phones = [c for c in (payload.customer_phone, (payload.customer_phone or "").lstrip("+") or None) if c]
    same_attendee = [models.Customer.phone.in_(phones)] if phones else []
    if email:
        same_attendee.append(func.lower(models.Customer.email) == email)
    already = (
        db.query(models.Invoice.invoice_id)
        .join(models.Customer, models.Customer.id == models.Invoice.customer_id)
        .join(models.InvoiceLine, models.InvoiceLine.invoice_id == models.Invoice.id)
        .filter(
            models.Invoice.issuer_id == owner.id, models.Invoice.invoice_type == "revenue",
            models.Invoice.status == "paid", models.Invoice.amount == 0,
            models.InvoiceLine.product_id.in_([line["product_id"] for line in lines]),
            or_(*same_attendee),
        )
        .first()
    )
    if already:
        raise HTTPException(409, "You're already registered. Your tickets were sent with your receipt.")
    svc = build_invoice_service(db, owner.id)
    try:
        invoice = svc.create_invoice(issuer_id=owner.id, data={
            "invoice_type": "revenue", "customer_name": payload.customer_name,
            "customer_phone": payload.customer_phone or None, "customer_email": payload.customer_email,
            "amount": Decimal("0"), "below_minimum_sale": True, "queue_whatsapp_delivery": False,
            "lines": [{**line, "unit_price": Decimal("0")} for line in lines],
        })
    except InvoiceBalanceExhaustedError:
        db.rollback()
        _report_paused_registration(owner)
        raise HTTPException(409, FREE_REGISTRATION_PAUSED.format(store=store_name)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    svc.update_status(owner.id, invoice.invoice_id, "paid")
    return {"received": True, "registered": True, "invoice_id": invoice.invoice_id}


def _report_paused_registration(owner: models.User) -> None:
    """Tell the organiser (at most every 6 hours) that an empty wallet is turning attendees away."""
    try:
        from app.db.redis_client import get_redis_client

        if not get_redis_client().set(f"tickets:free-paused:{owner.id}", "1", nx=True, ex=6 * 3600):
            return
    except Exception:  # noqa: BLE001 - fail open: telling the organiser matters more than a duplicate
        pass
    orders.notify_seller(
        owner.email, owner.phone if owner.phone_verified else None, "Top up to keep free registrations open",
        "Someone tried to register for your free event, but your wallet can't cover the ₦50 invoice fee. "
        f"Top up your wallet so registrations can continue:\n{settings.FRONTEND_URL.rstrip('/')}/dashboard/billing",
    )


@public_router.get("/store/{slug}/slots")
@limiter.limit("120/minute")
def store_booking_slots(
    request: Request, slug: str, db: Annotated[Session, Depends(get_db)],
    date: date_type = Query(...), minutes: int = Query(60, ge=15, le=720),
) -> dict:
    """Free booking start times (Lagos) on one day for a booking of ``minutes``."""
    from app.services import booking_slots

    owner = _lookup_store(db, slug)
    return {"date": date.isoformat(), "timezone": "Africa/Lagos",
            "slots": booking_slots.free_slots(db, owner, date, minutes)}


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _within_hours(hours: dict, when: datetime) -> bool:
    """Bookings must start during the store's Lagos opening hours that day."""
    from zoneinfo import ZoneInfo

    local = when.astimezone(ZoneInfo("Africa/Lagos"))
    day = hours.get(str(local.weekday()))
    return bool(day and day["open"] <= local.strftime("%H:%M") < day["close"])


def _hours_summary(hours: dict) -> str:
    return ", ".join(f"{_DAYS[int(day)]} {hours[day]['open']}–{hours[day]['close']}" for day in sorted(hours))


def _same_time(stored: datetime | None, requested: datetime | None) -> bool:
    if stored is None or requested is None:
        return stored is requested
    stored = stored if stored.tzinfo else stored.replace(tzinfo=timezone.utc)
    return stored == requested


@router.get("/storefront/requests")
def list_store_requests(
    response: Response, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)], offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    pending = models.StorefrontRequest
    query = db.query(pending).filter_by(user_id=data_owner_id, status="pending")
    rows = (
        query.add_columns(pending.reference_photo.is_not(None))
        .order_by(pending.id.desc()).offset(offset).limit(limit).all()
    )
    from app.models.stay_models import StayBooking
    from app.utils.feature_gate import paid_this_month

    paid_count = paid_this_month(db, data_owner_id) if rows else 0
    from app.services import repeat_orders

    product_ids = {line.get("product_id") for row, _ in rows for line in row.lines or []} - {None}
    product_map = {
        p.id: p for p in db.query(Product).filter(Product.user_id == data_owner_id, Product.id.in_(product_ids))
    } if product_ids else {}
    repeats = repeat_orders.brief_map(db, data_owner_id, [row for row, _ in rows])
    stay_ids = {request_id for (request_id,) in db.query(StayBooking.request_id).filter(
        StayBooking.request_id.in_([row.id for row, _ in rows]),
    )} if rows else set()
    return {
        "total": query.count(),
        "items": [
            _inbox_item(row, has_photo, paid_count, row.id in stay_ids, product_map, repeats.get(row.id))
            for row, has_photo in rows
        ],
    }


def _inbox_item(
    row: models.StorefrontRequest, has_photo: bool, paid_count: int, is_stay: bool,
    product_map: dict[int, Product], repeat: dict | None,
) -> dict:
    from app.services.stays import STAY_HOLD

    return {
        "id": row.id, "created_at": row.created_at.isoformat(), "amount": str(row.amount),
        # Contact details and the full address appear once the seller invoices.
        "customer_name": row.customer_name, "customer_phone": None, "customer_email": None,
        "has_phone": bool(row.customer_phone), "has_email": bool(row.customer_email),
        "delivery_address": None, "delivery_area": _delivery_area(row.delivery_address),
        "fulfilment_method": row.fulfilment_method,
        "needed_by": _iso(row.needed_by), "duration_minutes": row.duration_minutes,
        "has_photo": has_photo,
        "lines": [{**line, "unit_price": float(line["unit_price"])} for line in row.lines],
        "draft_invoice": orders.draft_out(row, paid_count),
        "expires_at": _iso(row.created_at + (STAY_HOLD if is_stay else orders.REQUEST_TTL)),
        **order_ops.inbox_extras(row),
        # Prefill for "Ask for a deposit first" from each item's deposit percent.
        "suggested_deposit": _str_or_none(suggested_deposit(row.lines or [], product_map)),
        "repeat": repeat,
    }


def _str_or_none(value) -> str | None:
    return None if value is None else str(value)


@router.get("/storefront/requests/{request_id:int}")
def get_store_request(
    request_id: int, response: Response, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """One pending request, as in the inbox, so it can be invoiced from elsewhere (e.g. the board)."""
    response.headers["Cache-Control"] = "private, no-store"
    row = db.query(models.StorefrontRequest).filter_by(
        id=request_id, user_id=data_owner_id, status="pending",
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Order request not found. It may already be invoiced.")
    from app.models.stay_models import StayBooking
    from app.services import repeat_orders
    from app.utils.feature_gate import paid_this_month

    is_stay = db.query(StayBooking.id).filter(StayBooking.request_id == row.id).first() is not None
    product_ids = {line.get("product_id") for line in row.lines or []} - {None}
    product_map = {
        p.id: p for p in db.query(Product).filter(Product.user_id == data_owner_id, Product.id.in_(product_ids))
    } if product_ids else {}
    return _inbox_item(
        row, row.reference_photo is not None, paid_this_month(db, data_owner_id), is_stay,
        product_map, repeat_orders.brief_map(db, data_owner_id, [row]).get(row.id),
    )


def _delivery_area(address: str | None) -> str | None:
    """The last part of an address, without house numbers or phone numbers, for pricing delivery."""
    parts = [part.strip() for part in (address or "").split(",") if part.strip()]
    if len(parts) < 2:
        return None
    area = re.sub(r"\d{2,}\w*", "", ", ".join(parts[-2:] if len(parts) > 2 else parts[-1:]))
    area = re.sub(r"\s{2,}", " ", area).strip(" ,")
    return area or None


@router.get("/storefront/requests/{request_id}/photo")
def request_photo(
    request_id: int, response: Response, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    pending = models.StorefrontRequest
    photo = db.query(pending.reference_photo).filter_by(id=request_id, user_id=data_owner_id).scalar()
    if not photo:
        raise HTTPException(404, "Reference photo not found.")
    response.headers["Cache-Control"] = "private, no-store"
    return {"reference_photo": photo}


@router.delete("/storefront/requests/{request_id}", status_code=204)
def dismiss_store_request(
    request_id: int, background_tasks: BackgroundTasks,
    data_owner_id: Annotated[int, Depends(get_data_owner_id)], db: Annotated[Session, Depends(get_db)],
):
    row = db.query(models.StorefrontRequest).filter_by(
        id=request_id, user_id=data_owner_id, status="pending",
    ).with_for_update().one_or_none()
    if row is None:
        raise HTTPException(404, "Order request not found.")
    email, phones = row.customer_email, orders.buyer_phones(row)
    # Declining deletes the draft invoice (no fee) and keeps only what the tracking page shows.
    orders.close_request(row, "declined")
    if row.repeat_order_id is not None:
        from app.services import repeat_orders

        repeat_orders.on_request_closed(db, row)
    owner = db.get(models.User, data_owner_id)
    store_name = owner.business_name or owner.name or "The seller"
    background_tasks.add_task(
        orders.notify_buyer, email, store_name, f"{store_name} could not take this order request.",
        orders.tracking_url(row.tracking_token), phones,
    )
    db.commit()


class IssueDraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The fee the seller saw on the review screen; issuing refuses if it changed since.
    expected_fee_kobo: int | None = Field(default=None, ge=0)


@router.post("/storefront/requests/{request_id}/issue")
async def issue_draft_invoice(
    request_id: int, payload: IssueDraftIn, request: Request, background_tasks: BackgroundTasks,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    data_owner_id: Annotated[int, Depends(get_data_owner_id)], db: Annotated[Session, Depends(get_db)],
):
    """Issue a request's draft invoice as-is and send it to the buyer. The fee is charged now."""
    from app.api.routes_invoice import create_invoice
    from app.models import schemas
    from app.utils.feature_gate import paid_this_month

    row = db.query(models.StorefrontRequest).filter_by(id=request_id, user_id=data_owner_id).one_or_none()
    if row is None or row.status != "pending" or not row.draft_invoice:
        raise HTTPException(404, "This order request is no longer available. Refresh your orders.")
    draft = orders.draft_out(row, paid_this_month(db, data_owner_id))
    if payload.expected_fee_kobo is not None and payload.expected_fee_kobo != draft["fee_kobo"]:
        raise HTTPException(409, "The invoice fee changed. Review the draft again before sending it.")
    data = schemas.InvoiceCreate(
        invoice_type="revenue", currency="NGN", storefront_request_id=row.id, customer_name=row.customer_name,
        amount=Decimal(row.draft_invoice["amount"]), lines=row.draft_invoice["lines"],
    )
    return await create_invoice(
        data=data, request=request, background_tasks=background_tasks,
        current_user_id=current_user_id, data_owner_id=data_owner_id, db=db,
    )


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def _active_orders(db: Session, owner_id: int):
    req = models.StorefrontRequest
    return (
        db.query(req, models.Invoice).join(models.Invoice, models.Invoice.id == req.invoice_id)
        .filter(
            req.user_id == owner_id, req.status == "invoiced", models.Invoice.status != "cancelled",
            func.coalesce(req.fulfilment_status, "") != "completed",
            # A booking the customer cancelled stays listed (marked cancelled) until its time passes.
            or_(func.coalesce(req.fulfilment_status, "") != "cancelled", req.needed_by > models.utcnow()),
        )
    )


def _order_out(
    row: models.StorefrontRequest, invoice: models.Invoice | None, cash: DeliveryCash | None = None,
) -> dict:
    # ``invoice`` is None only for merchant (dispatch) jobs, whose fee is billed on the merchant's invoice.
    current = orders.stage(row, invoice)
    cod_pending = cash is not None and cash.cod_amount is not None and cash.collected_at is None
    return {
        "id": row.id, "customer_name": row.customer_name, "customer_phone": row.customer_phone,
        "customer_email": row.customer_email,
        "delivery_address": getattr(invoice, "storefront_delivery_address", None) or row.delivery_address,
        "fulfilment_method": row.fulfilment_method, "needed_by": _iso(row.needed_by),
        "duration_minutes": row.duration_minutes,
        "stage": current, "stage_label": orders.label(current, row.fulfilment_method),
        "invoice_id": getattr(invoice, "invoice_id", None), "invoice_status": getattr(invoice, "status", None),
        "amount": str(row.order_total if row.deposit_amount is not None else getattr(invoice, "amount", row.amount)),
        "deposit_amount": None if row.deposit_amount is None else str(row.deposit_amount),
        "balance_due": None if row.deposit_amount is None or orders.fully_paid(row, invoice)
        else str(row.order_total - row.deposit_amount),
        "balance_invoice_id": getattr(orders.balance_invoice(row), "invoice_id", None),
        "can_send_balance": orders.can_send_balance(row, invoice),
        "lines": [
            {"description": line["description"], "quantity": line["quantity"], **_line_choices(line)}
            for line in row.lines
        ],
        "tracking_url": orders.tracking_url(row.tracking_token),
        "next_statuses": [
            {"status": status, "label": orders.label(status, row.fulfilment_method)}
            for status in orders.next_statuses(row, invoice)
        ],
        # Cash on delivery the rider hasn't confirmed collecting yet (a heads-up, not a block).
        "cod_pending": cod_pending, "cod_amount": str(cash.cod_amount) if cod_pending else None,
        **order_ops.seller_extras(row),
        "appointment": appointments.seller_view(row, invoice),
    }


@router.get("/storefront/requests/active")
def list_active_orders(
    response: Response, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)], offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50),
) -> dict:
    """Invoiced requests still being fulfilled, soonest needed first."""
    response.headers["Cache-Control"] = "private, no-store"
    req = models.StorefrontRequest
    query = _active_orders(db, data_owner_id)
    rows = query.order_by(req.needed_by.is_(None), req.needed_by, req.id).offset(offset).limit(limit).all()
    ids = [row.id for row, _ in rows]
    cash = {c.request_id: c for c in db.query(DeliveryCash).filter(DeliveryCash.request_id.in_(ids))} if ids else {}
    return {"total": query.count(), "items": [_order_out(row, invoice, cash.get(row.id)) for row, invoice in rows]}


@router.get("/storefront/requests/schedule")
def order_schedule(
    response: Response, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Items to prepare per Lagos day: overdue days plus the next two weeks."""
    from zoneinfo import ZoneInfo

    response.headers["Cache-Control"] = "private, no-store"
    lagos = ZoneInfo("Africa/Lagos")
    today = datetime.now(lagos).date()
    req = models.StorefrontRequest
    days: dict = {}
    for row, _invoice in _active_orders(db, data_owner_id).filter(req.needed_by.isnot(None)).limit(500):
        if row.fulfilment_status == "cancelled":
            continue
        due = row.needed_by if row.needed_by.tzinfo else row.needed_by.replace(tzinfo=timezone.utc)
        day = due.astimezone(lagos).date()
        if (day - today).days > 14:
            continue
        entry = days.setdefault(day, {"orders": 0, "items": {}})
        entry["orders"] += 1
        for line in row.lines:
            if line.get("product_id") is not None:
                entry["items"][line["description"]] = entry["items"].get(line["description"], 0) + line["quantity"]
    return {"days": [
        {
            "date": day.isoformat(), "overdue": day < today, "orders": entry["orders"],
            "items": [{"description": name, "quantity": qty} for name, qty in sorted(entry["items"].items())],
        }
        for day, entry in sorted(days.items())
    ]}


class OrderProgressIn(BaseModel):
    status: Literal["preparing", "ready", "out_for_delivery", "completed"]


@router.post("/storefront/requests/{request_id}/progress")
def update_order_progress(
    request_id: int, payload: OrderProgressIn, background_tasks: BackgroundTasks,
    data_owner_id: Annotated[int, Depends(get_data_owner_id)], db: Annotated[Session, Depends(get_db)],
) -> dict:
    row = db.query(models.StorefrontRequest).filter_by(
        id=request_id, user_id=data_owner_id, status="invoiced",
    ).with_for_update().one_or_none()
    if row is None:
        raise HTTPException(404, "Order not found.")
    invoice = db.get(models.Invoice, row.invoice_id) if row.invoice_id else None
    if payload.status not in orders.next_statuses(row, invoice):
        if row.deposit_amount is not None and orders.balance_invoice(row) is None and payload.status != "preparing":
            raise HTTPException(409, "Send the balance invoice before you hand over this order.")
        raise HTTPException(409, "This order can't move to that step. Refresh your orders.")
    if payload.status in ("out_for_delivery", "completed"):
        blocked = cod.dispatch_block(db, row)
        if blocked:
            raise HTTPException(409, blocked)
    row.fulfilment_status = payload.status
    row.fulfilment_updated_at = models.utcnow()
    if payload.status == "completed":
        order_ops.clear_location(row)
    owner = db.get(models.User, data_owner_id)
    store_name = owner.business_name or owner.name or "The seller"
    message = f"Update from {store_name}: {orders.label(payload.status, row.fulfilment_method)}."
    if payload.status == "completed" and owner.storefront_slug and row.tracking_token:
        message += (
            f"\n\nThank you for your order. Order again: "
            f"{settings.FRONTEND_URL.rstrip('/')}/store/{owner.storefront_slug}?reorder={row.tracking_token}"
        )
    background_tasks.add_task(
        orders.notify_buyer, row.customer_email, store_name, message, orders.tracking_url(row.tracking_token),
        orders.buyer_phones(row),
    )
    db.commit()
    return _order_out(row, invoice, cod.cash_for(db, row))


def _asset_bytes(url: str | None) -> bytes | None:
    if not url:
        return None
    try:
        from app.storage.s3_client import s3_client

        key = s3_client.extract_key_from_url(url)
        return s3_client.download_bytes(key) if key else None
    except Exception:  # noqa: BLE001 - a missing image falls back to a placeholder
        logger.warning("Share card asset unavailable")
        return None


@router.get("/products/{product_id}/share-card")
def product_share_card(
    product_id: int, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)], layout: Literal["story", "square"] = "story",
) -> Response:
    """A branded product image with price and an order QR for Status, Instagram or TikTok."""
    from app.services.share_cards import render_card

    owner = db.get(models.User, data_owner_id)
    product = db.query(Product).filter(
        Product.id == product_id, Product.user_id == data_owner_id, Product.is_active.is_(True),
    ).first()
    if owner is None or product is None:
        raise HTTPException(404, "Product not found")
    if not (owner.storefront_enabled and owner.storefront_slug and owner.store_status == "active"):
        raise HTTPException(400, "Turn on your storefront first. The card's QR opens your store.")
    if product.selling_price is None:
        raise HTTPException(400, "Add a selling price before sharing this item.")
    price = _storefront_price(product)
    png = render_card(
        layout=layout, product_name=product.name, price=price,
        original_price=Decimal(product.selling_price) if price < Decimal(product.selling_price) else None,
        business_name=owner.business_name or owner.name or "",
        link=f"{settings.FRONTEND_URL}/store/{owner.storefront_slug}?p={product.id}",
        product_image=_asset_bytes(product.image_url), logo=_asset_bytes(owner.logo_url),
    )
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, no-store"})


@router.get("/storefront/share-card")
def storefront_share_card(
    data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)], layout: Literal["story", "square"] = "story",
) -> Response:
    """A branded card for the whole store with a 'Scan to order' QR, for Status, Instagram or print."""
    from app.services.share_cards import hours_summary, render_store_card

    owner = db.get(models.User, data_owner_id)
    if owner is None or not (owner.storefront_enabled and owner.storefront_slug and owner.store_status == "active"):
        raise HTTPException(400, "Turn on your storefront first. The card's QR opens your store.")
    images = [
        p.image_url for p in db.query(Product).filter(
            Product.user_id == data_owner_id, Product.is_active.is_(True), Product.image_url.isnot(None),
        ).order_by(Product.storefront_featured.desc(), Product.id.desc()).limit(3)
    ]
    png = render_store_card(
        layout=layout, business_name=owner.business_name or owner.name or "",
        description=owner.storefront_description, city=owner.storefront_city,
        hours=hours_summary(owner.storefront_hours), link=_link_for(owner.storefront_slug) or "",
        logo=_asset_bytes(owner.logo_url),
        product_images=[b for b in (_asset_bytes(url) for url in images) if b],
    )
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, no-store"})


@router.get("/storefront/top-customers")
def top_customers(
    response: Response, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)], days: int = Query(90, ge=7, le=365),
) -> dict:
    """Buyers who paid the most recently, to invite back with a new invoice or the store link."""
    response.headers["Cache-Control"] = "private, no-store"
    inv, customer = models.Invoice, models.Customer
    total = func.sum(inv.amount)
    rows = (
        db.query(customer.name, customer.phone, customer.email, func.count(inv.id), total, func.max(inv.paid_at))
        .join(inv, inv.customer_id == customer.id)
        .filter(
            inv.issuer_id == data_owner_id, inv.invoice_type == "revenue", inv.status == "paid",
            inv.currency == "NGN", inv.paid_at >= models.utcnow() - timedelta(days=days),
        )
        .group_by(customer.id, customer.name, customer.phone, customer.email)
        .order_by(total.desc()).limit(10).all()
    )
    owner = db.get(models.User, data_owner_id)
    link = _link_for(owner.storefront_slug) if owner and owner.storefront_enabled else None
    return {"days": days, "store_link": link, "customers": [
        {"name": name, "phone": phone, "email": email, "orders": orders, "total": str(amount),
         "last_paid_at": _iso(last)}
        for name, phone, email, orders, amount, last in rows
    ]}


class MeasurementEntry(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=40)
    value: str = Field(min_length=1, max_length=60)


class MeasurementsIn(BaseModel):
    entries: list[MeasurementEntry] = Field(max_length=30)


def _measurement_key(db: Session, request_id: int, owner_id: int) -> str:
    row = db.query(models.StorefrontRequest).filter_by(id=request_id, user_id=owner_id).one_or_none()
    key = (row.customer_phone or (row.customer_email or "").lower()) if row else ""
    if not key:
        raise HTTPException(404, "No buyer contact for this order.")
    return key


@router.get("/storefront/requests/{request_id}/measurements")
def get_measurements(
    request_id: int, response: Response, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """This business's saved measurements or notes for the buyer, matched by phone or email."""
    response.headers["Cache-Control"] = "private, no-store"
    key = _measurement_key(db, request_id, data_owner_id)
    saved = db.query(models.CustomerMeasurement).filter_by(user_id=data_owner_id, contact_key=key).one_or_none()
    return {"entries": saved.entries if saved else [], "updated_at": _iso(saved.updated_at) if saved else None}


@router.put("/storefront/requests/{request_id}/measurements")
def save_measurements(
    request_id: int, payload: MeasurementsIn, data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    key = _measurement_key(db, request_id, data_owner_id)
    saved = db.query(models.CustomerMeasurement).filter_by(
        user_id=data_owner_id, contact_key=key,
    ).with_for_update().one_or_none()
    entries = [entry.model_dump() for entry in payload.entries]
    if saved is None:
        saved = models.CustomerMeasurement(user_id=data_owner_id, contact_key=key, entries=entries)
        db.add(saved)
    else:
        saved.entries = entries
    db.commit()
    return {"entries": saved.entries, "updated_at": _iso(saved.updated_at)}


@public_router.get("/orders/{token}")
@limiter.limit("60/minute")
def track_order(
    request: Request, token: str, response: Response, db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Buyer's private status page. Never exposes the buyer's contact details or address."""
    from app.services.payment_provenance import payment_confirmation

    if not 20 <= len(token) <= 64:
        raise HTTPException(404, "Order not found.")
    row = db.query(models.StorefrontRequest).filter_by(tracking_token=token).one_or_none()
    if row is None:
        raise HTTPException(404, "Order not found.")
    response.headers["Cache-Control"] = "private, no-store"
    owner = db.get(models.User, row.user_id)
    invoice = db.get(models.Invoice, row.invoice_id) if row.invoice_id else None
    current = orders.stage(row, invoice)
    due = orders.payable(row, invoice)
    settled = orders.balance_invoice(row) or invoice
    cash = cod.cash_for(db, row) if row.fulfilment_method == "delivery" else None
    cod_amount = cash.cod_amount if cash is not None and cash.cod_amount is not None else None
    merchant_job = orders.is_merchant_job(row)
    if merchant_job:
        # The receiver never sees the dispatch fee the merchant pays: only what they hand the rider.
        amount = str(cod.money(cod_amount)) if cod_amount else "0.00"
    else:
        amount = str(row.order_total or (invoice.amount if invoice else row.amount))
    return {
        "store": {
            "name": owner.business_name or owner.name, "slug": owner.storefront_slug,
            "logo_url": _presign(owner.logo_url, expires_in=_PUBLIC_ASSET_TTL), "whatsapp_url": _wa_url(owner),
        },
        "stage": current, "stage_label": orders.label(current, row.fulfilment_method),
        "steps": [] if current in ("declined", "cancelled", "no_show") else orders.steps(row, invoice),
        "fulfilment_method": row.fulfilment_method, "needed_by": _iso(row.needed_by),
        "duration_minutes": row.duration_minutes,
        "created_at": _iso(row.created_at), "updated_at": _iso(row.fulfilment_updated_at),
        "amount": amount,
        "deposit_amount": None if row.deposit_amount is None else str(row.deposit_amount),
        "merchant_job": merchant_job,
        "cod_amount": (str(cod.money(cod_amount)) if cod_amount and (cash.collected_at is None or merchant_job)
                       else None),
        "already_paid": merchant_job and not cod_amount,
        "lines": [
            {"description": line["description"], "quantity": line["quantity"], "product_id": line.get("product_id"),
             **_line_choices(line)}
            for line in row.lines
        ],
        "repeat": _tracking_repeat(db, row),
        "pay_url": f"{settings.FRONTEND_URL.rstrip('/')}/pay/{due.invoice_id}" if due else None,
        "payment_confirmation": payment_confirmation(settled, db) if settled else None,
        "stay": _tracking_stay(db, row, invoice),
        "appointment": appointments.customer_view(row, invoice, owner, datetime.now(timezone.utc)),
        "rebook_opt_out": bool(row.rebook_opt_out),
        **order_ops.tracking_extras(row),
    }


def _line_choices(line: dict) -> dict:
    """The buyer's picked options and answers on a request line (absent for plain items)."""
    return {key: line[key] for key in ("options", "answers") if line.get(key)}


def _tracking_repeat(db: Session, row: models.StorefrontRequest) -> dict | None:
    """The buyer's own repeat link, shown on orders a repeat created or started."""
    from app.services import repeat_orders

    return repeat_orders.for_tracking(db, row)


def _tracking_stay(db: Session, row: models.StorefrontRequest, invoice: models.Invoice | None) -> dict | None:
    from app.api.routes_stays import booking_out_public
    from app.services import stays

    booking = stays.booking_for_request(db, row.id)
    return booking_out_public(booking, row, invoice) if booking is not None else None


@public_router.post("/store/{slug}/order")
@limiter.limit("20/hour")
async def create_store_order(
    request: Request,
    slug: str,
    payload: StoreOrderIn,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Public: place an online order from a storefront."""
    owner = _lookup_store(db, slug)
    if not owner.online_payments_active:
        raise HTTPException(status_code=409, detail="This store isn't accepting online orders yet.")
    if payload.usdt_checkout and payload.crypto_asset is not None:
        raise HTTPException(409, "Choose only one coin.")
    coin = "USDT" if payload.usdt_checkout else payload.crypto_asset
    if coin is not None and (not bitnob_available(owner) or coin not in checkout_assets()):
        raise HTTPException(409, "This coin is unavailable for this store.")
    lines, total, pmap = _price_cart(db, owner, payload)

    # Service/digital products aren't shipped. An order made up ENTIRELY of them
    # is a "no-delivery" order: no delivery address, no courier, and a faster
    # buyer-protection window. Any physical item makes it a normal delivery order.
    no_delivery = all(
        getattr(pmap.get(i.product_id), "fulfilment_type", "physical") != "physical" for i in payload.items
    )

    # Delivery address is REQUIRED for physical orders. The buyer's GPS pin may
    # not be where they want delivery (they could be ordering from elsewhere),
    # so a typed address + landmark is mandatory for the seller/courier to
    # deliver to the right place. Service/digital orders skip this entirely.
    if not no_delivery and (not payload.delivery_note or len(payload.delivery_note.strip()) < 4):
        raise HTTPException(
            status_code=400,
            detail="Please add your delivery address and a landmark.",
        )

    from app.core.admin_security import get_client_ip
    from app.services.escrow_service import (
        collection_limit_error,
        create_order_escrow,
        detect_order_collusion,
        lock_collection_seller,
        seller_velocity_hold_reason,
    )

    # Reject before creating an invoice; invoice creation commits, so repeat
    # under the seller lock when reserving capacity below.
    order_kobo = int(total * 100)
    if error := collection_limit_error(db, owner, order_kobo):
        raise HTTPException(status_code=409, detail=error)

    from app.services.invoice_payment_service import (
        PaymentInitError,
        reserve_bitnob_checkout,
        start_invoice_payment,
    )
    from app.services.invoice_service import build_invoice_service

    # Buyer-pays-delivery: re-quote the chosen courier server-side so the fee
    # can't be tampered, and add it to the amount charged. The delivery fee is
    # retained by SuoOps to fund the courier — it is NOT part of the seller's
    # goods total, so the seller is always paid on goods only. This is computed
    # for EVERY seller (trusted or not); a courier order then forces the hold
    # path below so the fee is never split to the seller.
    delivery_fee = Decimal("0")
    delivery_sel: dict | None = None
    if settings.SHIPBUBBLE_CHECKOUT_ENABLED and payload.delivery_courier_id and not no_delivery:
        quote = _shipbubble_quote(db, owner, payload) or {}
        token = quote.get("request_token")
        chosen = next(
            (
                o
                for o in quote.get("options", [])
                if str(o.courier_id) == str(payload.delivery_courier_id)
                and (not payload.delivery_service_code or o.service_code == payload.delivery_service_code)
            ),
            None,
        )
        if not (token and chosen):
            raise HTTPException(
                status_code=409,
                detail="That delivery option is no longer available — please pick a courier again.",
            )
        delivery_fee = Decimal(str(chosen.amount))
        station = chosen.dropoff_station or {}
        station_str = None
        if station:
            station_str = " — ".join(s for s in [station.get("name"), station.get("address")] if s)
            if station.get("phone"):
                station_str = f"{station_str} ({station['phone']})"
        delivery_sel = {
            "token": token,
            "courier_id": str(chosen.courier_id),
            "service_code": str(chosen.service_code),
            "courier": chosen.name,
            "service_type": chosen.service_type,
            "station": (station_str or None),
        }

    # EVERY storefront order settles through escrow (hold-&-release) — there is
    # NO instant payout to sellers on storefront orders, trusted or not. This
    # keeps buyer protection on every order and means the delivery fee is always
    # held (never split to the seller); the Paystack subaccount split is never
    # used for storefront checkout.
    held = settings.ESCROW_ENABLED

    # The seller's invoice records the GOODS value only (P). The platform service
    # fee and any delivery are charged to the BUYER on top at the payment layer,
    # so the seller's revenue/tax figures (which read invoice.amount) are never
    # inflated by our fee. Buyer's total charge = goods + service fee + delivery.
    from app.utils.feature_gate import MIN_SALE_NAIRA, platform_fee_kobo

    if free_tickets(db, total, pmap):
        raise HTTPException(409, "These tickets are free. Register for them instead of checking out.")
    if total < MIN_SALE_NAIRA:
        raise HTTPException(status_code=422, detail=f"Minimum order before fees and delivery is ₦{MIN_SALE_NAIRA}.")
    service_fee_kobo = platform_fee_kobo(total)
    charge_kobo = int(total * 100) + service_fee_kobo + int(delivery_fee * 100)
    if payload.expected_total_kobo is not None and payload.expected_total_kobo != charge_kobo:
        raise HTTPException(
            status_code=409,
            detail=(
                "Prices or delivery fees have changed. Refresh this store and review your order before paying. "
                "No payment was started."
            ),
        )

    deposit_rate = None
    if coin:
        from app.services.bitnob_live import (
            BitnobLiveError,
            estimate_deposit_units,
            fetch_deposit_rate,
            supported_deposit_total,
        )

        if not supported_deposit_total(charge_kobo):
            raise HTTPException(422, "Crypto is unavailable for this total. Choose another payment method.")
        try:
            deposit_rate = fetch_deposit_rate(settings, coin)
            estimate_deposit_units(charge_kobo, coin, deposit_rate)
        except BitnobLiveError as exc:
            raise HTTPException(422, "Cannot quote this coin. No payment started. Choose another method.") from exc

    stay_entry = None
    if any(p.fulfilment_type == "stay" for p in pmap.values()):
        # A stay is tracked like an order request so the guest gets a booking link and the
        # automated check-in messages. The booking is flushed before the invoice commits,
        # under the unit's row lock, so a concurrent checkout can't take the same nights.
        stay_entry = models.StorefrontRequest(
            user_id=owner.id, customer_name=payload.customer_name.strip(),
            customer_phone=payload.customer_phone.strip(), amount=total,
            lines=[{**line, "unit_price": str(line["unit_price"])} for line in lines],
            status="invoiced", tracking_token=orders.new_token(),
        )
        db.add(stay_entry)
        db.flush()
        stay_booking = _reserve_stay(db, owner, payload, pmap, stay_entry)
        stay_booking.ack_sent_at = models.utcnow()

    svc = build_invoice_service(db)
    invoice = svc.create_invoice(
        owner.id,
        {
            "customer_name": payload.customer_name.strip(),
            "customer_phone": payload.customer_phone.strip(),
            "amount": total,
            "currency": "NGN",
            "lines": lines,
            "channel": "storefront",
        },
        async_pdf=True,
        consume_balance=False,
    )
    if stay_entry is not None:
        stay_entry.invoice_id = invoice.id
        invoice.caution_amount = stay_booking.caution_fee or None
        db.commit()

    # Surface delivery details to the business on the order/invoice. We send the
    # location as readable TEXT (reverse-geocoded address) so the seller can read
    # it in their notification, plus the GPS pin (a Google Maps link) for
    # turn-by-turn navigation. The buyer can add an optional landmark note.
    delivery_lines: list[str] = []
    if payload.customer_lat is not None and payload.customer_lng is not None:
        from app.services.geocode_service import reverse_geocode_address

        address = reverse_geocode_address(payload.customer_lat, payload.customer_lng)
        if address:
            delivery_lines.append(f"📍 Deliver to: {address}")
        delivery_lines.append(f"Map: https://www.google.com/maps?q=" f"{payload.customer_lat},{payload.customer_lng}")
    note = (payload.delivery_note or "").strip()
    if note:
        delivery_lines.append(f"Landmark/note: {note}")
    if delivery_lines:
        header = "Service details" if no_delivery else "Storefront delivery"
        invoice.notes = header + "\n" + "\n".join(delivery_lines)
        db.commit()

    # Persist the entire protection record before any payment can be initialized.
    delivery_code: str | None = None
    if held:
        order_invoice_id = invoice.invoice_id
        try:
            owner = lock_collection_seller(db, owner.id)
            if error := collection_limit_error(db, owner, order_kobo):
                raise HTTPException(status_code=409, detail=error)
            # Self-dealing detection: buyer sharing the seller's IP / sitting on
            # the seller's own location → hold for admin review, never auto-release.
            review_reason = detect_order_collusion(
                owner,
                buyer_ip=get_client_ip(request),
                customer_lat=payload.customer_lat,
                customer_lng=payload.customer_lng,
                buyer_phone=payload.customer_phone,
            )
            # Velocity guard: recent settled volume / dispute rate also holds for
            # review (catches laundering spread across days).
            velocity_reason = seller_velocity_hold_reason(db, owner, total)
            review_reason = ", ".join(r for r in (review_reason, velocity_reason) if r) or None
            if review_reason:
                review_reason = review_reason[:120]
            escrow = create_order_escrow(
                db,
                invoice=invoice,
                seller=owner,
                gross_naira=total,
                customer_lat=payload.customer_lat,
                customer_lng=payload.customer_lng,
                review_reason=review_reason,
                no_delivery=no_delivery,
                commit=False,
            )
            delivery_code = escrow.confirmation_code
            if delivery_sel:
                # Retain the buyer's delivery fee to fund the courier; store the
                # selection so the shipment can be booked at "mark as sent".
                escrow.delivery_fee_kobo = int(delivery_fee * 100)
                escrow.delivery_courier = delivery_sel["courier"][:80]
                escrow.delivery_service_type = delivery_sel.get("service_type") or None
                escrow.delivery_dropoff_station = (delivery_sel.get("station") or None) and delivery_sel["station"][
                    :300
                ]
                escrow.delivery_request_token = delivery_sel["token"][:200]
                escrow.delivery_courier_id = delivery_sel["courier_id"][:60]
                escrow.delivery_service_code = delivery_sel["service_code"][:60]
            if review_reason:
                owner.flagged_for_review = True
            db.commit()
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            logger.exception("Failed to create escrow hold for order %s", order_invoice_id)
            raise HTTPException(
                status_code=503,
                detail="Could not set up buyer protection. No payment was started. Please try again.",
            ) from exc

    try:
        if coin:
            if not held:
                raise PaymentInitError("Buyer protection is not ready for this order.", 409)
            reserve_bitnob_checkout(db, invoice, owner, asset=coin, deposit_rate=deposit_rate)
            pay = {"authorization_url": f"{settings.FRONTEND_URL}/pay/{invoice.invoice_id}"}
        else:
            pay = await start_invoice_payment(db, invoice, owner, hold=held, charge_amount_kobo=charge_kobo)
    except PaymentInitError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    logger.info(
        "Storefront order %s created for store %s (user %s, held=%s)",
        invoice.invoice_id,
        slug,
        owner.id,
        held,
    )
    resp = {"invoice_id": invoice.invoice_id, **pay}
    if payload.repeat_interval:
        from app.services import repeat_orders

        try:
            repeat = repeat_orders.start_from_checkout(db, owner, payload, invoice=invoice)
            repeat.delivery_address = (payload.delivery_note or "").strip()[:200] or None
            repeat.fulfilment_method = None if no_delivery else "delivery"
            db.commit()
            resp["repeat_url"] = repeat_orders.repeat_url(repeat.token)
        except repeat_orders.RepeatError:
            db.rollback()
    if stay_entry is not None:
        resp["tracking_url"] = orders.tracking_url(stay_entry.tracking_token)
    if delivery_code:
        resp["delivery_code"] = delivery_code
    if service_fee_kobo > 0:
        resp["service_fee"] = float(service_fee_kobo) / 100
    if delivery_fee > 0:
        resp["delivery_fee"] = float(delivery_fee)
    return resp


def _lookup_store(db: Session, slug: str, *, require_live: bool = True, lock: bool = False) -> models.User:
    query = db.query(models.User).filter(models.User.storefront_slug == slug.lower())
    if require_live:
        query = query.filter(
            models.User.storefront_enabled.is_(True),
            models.User.store_status == "active",
        )
    owner = (query.with_for_update() if lock else query).first()
    if not owner:
        raise HTTPException(status_code=404, detail="Storefront not found")
    return owner


class StockNotifyIn(BaseModel):
    product_id: int
    phone: str = Field(min_length=6, max_length=20)


@public_router.post("/store/{slug}/notify")
@limiter.limit("10/hour")
def notify_when_in_stock(
    request: Request,
    slug: str,
    payload: StockNotifyIn,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Public: capture a phone number to alert when a sold-out item returns."""
    owner = _lookup_store(db, slug)
    product = (
        db.query(Product)
        .filter(
            Product.id == payload.product_id,
            Product.user_id == owner.id,
            Product.is_active.is_(True),
        )
        .first()
    )
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    if (not product.track_stock) or (product.quantity_in_stock > 0):
        return {"ok": True, "message": "Good news — this item is available now."}

    phone = payload.phone.strip()
    exists = (
        db.query(models.StorefrontStockNotification)
        .filter(
            models.StorefrontStockNotification.product_id == product.id,
            models.StorefrontStockNotification.phone == phone,
            models.StorefrontStockNotification.notified.is_(False),
        )
        .first()
    )
    if not exists:
        db.add(models.StorefrontStockNotification(user_id=owner.id, product_id=product.id, phone=phone))
        db.commit()
    return {"ok": True, "message": "We'll text you when it's back in stock."}


class ReviewIn(BaseModel):
    phone: str = Field(min_length=6, max_length=20)
    rating: int = Field(ge=1, le=5)
    text: str | None = Field(default=None, max_length=500)


@public_router.post("/store/{slug}/review")
@limiter.limit("10/hour")
def submit_review(
    request: Request,
    slug: str,
    payload: ReviewIn,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Public: leave a review — gated to customers who actually paid this store."""
    from app.utils.phone import normalize_phone

    owner = _lookup_store(db, slug)
    normalized = normalize_phone(payload.phone.strip())
    candidates = {payload.phone.strip(), normalized}

    paid = (
        db.query(models.Invoice)
        .join(models.Customer, models.Invoice.customer_id == models.Customer.id)
        .filter(
            models.Invoice.issuer_id == owner.id,
            models.Invoice.status == "paid",
            models.Customer.phone.in_(candidates),
        )
        .order_by(models.Invoice.id.desc())
        .first()
    )
    if not paid:
        raise HTTPException(
            status_code=403,
            detail="Only customers who've completed a paid order here can leave a review.",
        )

    customer = paid.customer
    existing = (
        db.query(models.StorefrontReview)
        .filter(
            models.StorefrontReview.user_id == owner.id,
            models.StorefrontReview.customer_id == customer.id,
        )
        .first()
    )
    text = (payload.text or "").strip() or None
    if existing:
        existing.rating = payload.rating
        existing.text = text
    else:
        db.add(
            models.StorefrontReview(
                user_id=owner.id,
                customer_id=customer.id,
                rating=payload.rating,
                text=text,
                reviewer_name=(customer.name or "Customer")[:100],
            )
        )
    db.commit()
    return {"ok": True, "message": "Thanks for your review!"}


@public_router.get("/store/{slug}/reviews")
@limiter.limit("30/minute")
def list_reviews(
    request: Request,
    slug: str,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Public: approved reviews for a storefront."""
    owner = _lookup_store(db, slug)
    rows = (
        db.query(models.StorefrontReview)
        .filter(
            models.StorefrontReview.user_id == owner.id,
            models.StorefrontReview.approved.is_(True),
        )
        .order_by(models.StorefrontReview.created_at.desc())
        .limit(50)
        .all()
    )
    count = len(rows)
    average = round(sum(r.rating for r in rows) / count, 1) if count else None
    return {
        "count": count,
        "average": average,
        "reviews": [
            {
                "rating": r.rating,
                "text": r.text,
                "name": r.reviewer_name or "Customer",
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


class ConfirmDeliveryIn(BaseModel):
    # The buyer-only delivery code (sent to the buyer, shown at checkout). Only
    # someone who physically received the order should know it — so a hijacked
    # store can't self-confirm delivery to release funds early.
    code: str = Field(min_length=4, max_length=12)


@public_router.post("/store/{slug}/confirm-delivery")
@limiter.limit("20/hour")
def confirm_delivery(
    request: Request,
    slug: str,
    payload: ConfirmDeliveryIn,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Public: confirm delivery with the buyer's delivery code → ends the
    buyer-protection window early. The seller is paid on our T+1 settlement
    cadence (the next daily settlement run), never same-day.

    The code is only ever shown to the buyer, so the seller can't self-release.
    """
    import datetime as dt

    from app.services.escrow_code_guard import (
        clear_code_failures,
        is_code_locked,
        register_code_failure,
    )

    owner = _lookup_store(db, slug, require_live=False)
    if is_code_locked(owner.id):
        raise HTTPException(
            status_code=429,
            detail="Too many attempts on this store. Please try again later.",
        )
    code = payload.code.strip()

    escrow = _escrow_by_code(db, owner.id, code, lock=True)

    if not escrow:
        register_code_failure(owner.id)
        logger.warning("Invalid delivery-code attempt on store %s", slug)
        raise HTTPException(status_code=404, detail="That delivery code isn't valid.")
    clear_code_failures(owner.id)

    if escrow.status == "released":
        return {"ok": True, "message": "This order was already completed — thank you!"}
    if escrow.status == "refunded":
        return {"ok": True, "message": "A refund has already been initiated for this order."}
    if escrow.status != "held":
        raise HTTPException(
            status_code=409,
            detail="This order can't be confirmed right now.",
        )
    if escrow.held_for_review:
        # A flagged order shouldn't release on a code — it's under review.
        raise HTTPException(
            status_code=409,
            detail="This order is under review. Our team will be in touch.",
        )

    if escrow.confirmed_at is None:
        escrow.confirmed_at = dt.datetime.now(dt.timezone.utc)
    db.commit()

    # Confirmation ENDS buyer protection, but the payout follows our T+1
    # settlement cadence — the daily settlement run pays the seller (never
    # same-day), funded by settled collections. No transfer is initiated here.
    return {
        "ok": True,
        "message": "Thank you for confirming! The seller will be settled in our next payout run.",
    }


class OrderProblemIn(BaseModel):
    # The buyer proves ownership with their release code (a secret only the buyer
    # has), so a third party who merely knows a phone number can't file a dispute
    # or get the seller flagged.
    code: str = Field(min_length=4, max_length=12)
    reason: str = Field(min_length=3, max_length=255)


@public_router.post("/store/{slug}/report-problem")
@limiter.limit("10/hour")
def report_order_problem(
    request: Request,
    slug: str,
    payload: OrderProblemIn,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Public: the buyer reports a problem with a held order (e.g. never
    delivered, wrong item). Puts the hold into ``disputed`` so no auto-payout
    happens. Gated by the buyer's RELEASE CODE (a secret only the buyer has), so
    a third party who knows a phone number can't dispute someone else's order.
    """
    import datetime as dt

    from app.services.escrow_code_guard import (
        clear_code_failures,
        is_code_locked,
        register_code_failure,
    )

    owner = _lookup_store(db, slug, require_live=False)
    # Brute-force guard: a wrong release code counts against the store's shared
    # failure budget (same lockout as delivery confirmation).
    if is_code_locked(owner.id):
        raise HTTPException(
            status_code=429,
            detail="Too many attempts on this store. Please try again later.",
        )
    escrow = _escrow_by_code(db, owner.id, payload.code.strip(), lock=True)
    if not escrow:
        register_code_failure(owner.id)
        logger.warning("Invalid report-problem code on store %s", slug)
        raise HTTPException(
            status_code=404,
            detail="That release code isn't valid.",
        )
    clear_code_failures(owner.id)

    if escrow.status == "refunded":
        return {"ok": True, "message": "A refund has already been initiated for this order."}
    if escrow.status == "released":
        raise HTTPException(
            status_code=409,
            detail="This order was already completed. Please contact support@suoops.com.",
        )
    if escrow.status == "disputed":
        return {"ok": True, "message": "We've already got your report — our team is on it."}
    if escrow.status != "held":
        raise HTTPException(status_code=409, detail="This order can't be reported right now.")
    if escrow.transfer_reference and not escrow.transfer_not_submitted:
        raise HTTPException(
            status_code=409,
            detail="Seller payout has already started. Contact support@suoops.com so we can investigate your payment.",
        )
    if len(payload.reason.strip()) < 3:
        raise HTTPException(status_code=422, detail="Please describe the problem with your order.")

    escrow.status = "disputed"
    escrow.disputed_at = dt.datetime.now(dt.timezone.utc)
    escrow.dispute_reason = payload.reason.strip()[:255]
    # We deliberately DON'T set owner.flagged_for_review here. The disputed order
    # already freezes the payout, blocks the seller from trusted status
    # (is_trusted_seller treats any disputed order as disqualifying) and surfaces
    # in the Trust & Safety queue. A single dispute shouldn't also force ALL the
    # seller's other new orders into manual review — the dispute-velocity guard
    # escalates repeat disputes instead.
    db.commit()

    # Track the buyer's dispute history (deters serial false "not delivered"
    # claims). Use the order's own customer phone.
    try:
        from app.services.escrow_service import record_buyer_dispute

        cust = (
            db.query(models.Customer)
            .join(models.Invoice, models.Invoice.customer_id == models.Customer.id)
            .filter(models.Invoice.id == escrow.invoice_id)
            .first()
        )
        if cust and cust.phone:
            record_buyer_dispute(db, cust.phone)
    except Exception:  # noqa: BLE001
        logger.exception("Failed to record buyer dispute for %s", slug)

    logger.info(
        "Escrow %s disputed by buyer for store %s (seller %s)",
        escrow.id,
        slug,
        owner.id,
    )
    return {
        "ok": True,
        "message": "Thanks for letting us know. Your payment is safe and our team will review this.",
    }


# ── Order-scoped messaging (guarded buyer/seller chat) ─────────────────────────
# Delivery-coordination only, and only while an order is live (held). Every
# message is scanned: leak vectors (contact/account/links + the delivery code)
# are masked, off-platform pushes are blocked, and seller circumvention attempts
# flag the store. This keeps the escrow + commission on-platform.

_MSG_MAX = 1000


class BuyerMessageIn(BaseModel):
    code: str = Field(min_length=4, max_length=12)  # buyer-only delivery code
    body: str = Field(min_length=1, max_length=_MSG_MAX)


class BuyerThreadIn(BaseModel):
    code: str = Field(min_length=4, max_length=12)


class SellerMessageIn(BaseModel):
    body: str = Field(min_length=1, max_length=_MSG_MAX)


def _escrow_by_code(db: Session, owner_id: int, code: str, *, lock: bool = False):
    query = (
        db.query(models.StorefrontOrderEscrow)
        .filter(
            models.StorefrontOrderEscrow.seller_id == owner_id,
            models.StorefrontOrderEscrow.confirmation_code == code,
        )
        .order_by(models.StorefrontOrderEscrow.id.desc())
    )
    if lock:
        query = query.populate_existing().with_for_update()
    return query.first()


def _messaging_open(escrow: models.StorefrontOrderEscrow) -> bool:
    # Only for a live (held) order — not before payment or after it closes.
    return escrow.status == "held"


def _msg_out(m: models.OrderMessage, viewer_role: str) -> dict:
    return {
        "id": m.id,
        "sender_role": m.sender_role,
        "mine": m.sender_role == viewer_role,
        "body": m.body_redacted,
        "flagged": bool(m.flagged),
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def _buyer_order_view(escrow: models.StorefrontOrderEscrow) -> dict:
    """Buyer-safe order status for the thread modal (dispatch/delivery updates).

    Lets the buyer see 'sent out' with the courier tracking + packaged-item
    photo, so they know their order is on the way.
    """
    delivery_status = escrow.effective_delivery_status
    return {
        "status": escrow.status,
        "dispatched_at": (escrow.seller_dispatched_at.isoformat() if escrow.seller_dispatched_at else None),
        "dispatch_tracking": escrow.dispatch_tracking,
        "dispatch_carrier": escrow.dispatch_carrier,
        "dispatch_eta": escrow.dispatch_eta.isoformat() if escrow.dispatch_eta else None,
        "dispatch_tracking_url": escrow.shipbubble_tracking_url,
        "dispatch_proof_url": _presign(escrow.dispatch_proof_url),
        "delivery_status": delivery_status,
        "delivery_status_label": _delivery_status_label(delivery_status, escrow.delivery_service_type),
        "delivered_at": (escrow.seller_marked_delivered_at.isoformat() if escrow.seller_marked_delivered_at else None),
    }


def _thread(db: Session, escrow_id: int) -> list[models.OrderMessage]:
    return (
        db.query(models.OrderMessage)
        .filter(
            models.OrderMessage.escrow_id == escrow_id,
            models.OrderMessage.blocked.is_(False),  # blocked = stored for audit, never delivered
        )
        .order_by(models.OrderMessage.id.asc())
        .all()
    )


def _mark_read(db: Session, escrow_id: int, sender_role: str) -> None:
    import datetime as dt

    (
        db.query(models.OrderMessage)
        .filter(
            models.OrderMessage.escrow_id == escrow_id,
            models.OrderMessage.sender_role == sender_role,
            models.OrderMessage.read_at.is_(None),
        )
        .update({models.OrderMessage.read_at: dt.datetime.now(dt.timezone.utc)}, synchronize_session=False)
    )
    db.commit()


def _store_message(db: Session, escrow, *, sender_role: str, sender_user_id: int | None, body: str):
    from app.services.message_guard import (
        encoded_contact_score,
        is_number_fragment,
        mask_encoded_numbers,
        mask_number_words,
        scan_message,
    )

    result = scan_message(body)

    # Cross-message evasion: a phone number split across several short messages —
    # spelled out ("six seven eight" … "zero zero"), in digit groups ("080" …
    # "312"), binary ("001" … "110") or roman — slips past the single-message
    # filter. Sum the number 'positions' this sender used across their recent
    # messages; a phone-length total (>=7) is a shared contact number.
    current_score = encoded_contact_score(body)
    if "spelled_contact" not in result.reasons and current_score > 0:
        recent_score = sum(
            encoded_contact_score(b or "")
            for (b,) in (
                db.query(models.OrderMessage.body_raw)
                .filter(
                    models.OrderMessage.escrow_id == escrow.id,
                    models.OrderMessage.sender_role == sender_role,
                )
                .order_by(models.OrderMessage.id.desc())
                .limit(5)
                .all()
            )
        )
        if recent_score + current_score >= 7:
            result.reasons.append("spelled_contact")
            if not result.blocked:
                result.redacted = (
                    mask_encoded_numbers(result.redacted)
                    if is_number_fragment(body)
                    else mask_number_words(result.redacted)
                )

    m = models.OrderMessage(
        escrow_id=escrow.id,
        sender_role=sender_role,
        sender_user_id=sender_user_id,
        body_raw=body,
        body_redacted=("" if result.blocked else result.redacted),
        flagged=result.flagged,
        flag_reasons=(",".join(result.reasons) or None),
        blocked=result.blocked,
    )
    db.add(m)
    db.commit()
    db.refresh(m)
    # First time a thread trips the leak filter, drop a one-time system nudge so
    # both parties know contact/payment must stay on SuoOps (deterrent).
    if result.flagged:
        _maybe_warn_circumvention(db, escrow)
    return m, result


def _store_system_message(db: Session, escrow, body: str):
    """Insert a system notice into the order thread (never guard-redacted).

    Used for platform-generated updates (e.g. "order sent out") so tracking codes
    and links aren't masked the way buyer/seller messages are.
    """
    m = models.OrderMessage(
        escrow_id=escrow.id,
        sender_role="system",
        sender_user_id=None,
        body_raw=body,
        body_redacted=body,
        flagged=False,
        flag_reasons=None,
        blocked=False,
    )
    db.add(m)
    db.commit()
    db.refresh(m)
    return m


_CIRCUMVENTION_WARNING = (
    "🔒 For everyone's protection, keep contact and payment on SuoOps. Sharing "
    "phone numbers or arranging payment off-platform voids buyer protection and "
    "can flag the seller."
)


def _maybe_warn_circumvention(db: Session, escrow) -> None:
    """Post the anti-circumvention nudge into a thread once (the first time it
    trips the leak filter), so both parties are warned without spamming."""
    already = (
        db.query(models.OrderMessage.id)
        .filter(
            models.OrderMessage.escrow_id == escrow.id,
            models.OrderMessage.sender_role == "system",
            models.OrderMessage.body_raw == _CIRCUMVENTION_WARNING,
        )
        .first()
    )
    if not already:
        _store_system_message(db, escrow, _CIRCUMVENTION_WARNING)


@public_router.post("/store/{slug}/messages")
@limiter.limit("20/hour")
def buyer_send_message(
    request: Request,
    slug: str,
    payload: BuyerMessageIn,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Public: buyer sends a message on their order, authenticated by the
    buyer-only delivery code."""
    from app.services.escrow_code_guard import (
        clear_code_failures,
        is_code_locked,
        register_code_failure,
    )

    owner = _lookup_store(db, slug, require_live=False)
    if is_code_locked(owner.id):
        raise HTTPException(
            status_code=429,
            detail="Too many attempts on this store. Please try again later.",
        )
    escrow = _escrow_by_code(db, owner.id, payload.code.strip())
    if not escrow:
        register_code_failure(owner.id)
        logger.warning("Invalid delivery-code attempt (message) on store %s", slug)
        raise HTTPException(status_code=404, detail="That delivery code isn't valid.")
    clear_code_failures(owner.id)
    if not _messaging_open(escrow):
        raise HTTPException(status_code=409, detail="Messaging is closed for this order.")

    m, result = _store_message(db, escrow, sender_role="buyer", sender_user_id=None, body=payload.body)
    if result.blocked:
        return {
            "ok": False,
            "blocked": True,
            "message": "Keep payments and contact on SuoOps so you stay protected — that message wasn't sent.",
        }
    return {
        "ok": True,
        "message": _msg_out(m, "buyer"),
        "warning": "Some details were hidden to keep you protected." if result.flagged else None,
    }


@public_router.post("/store/{slug}/messages/list")
@limiter.limit("20/hour")
def buyer_list_messages(
    request: Request,
    slug: str,
    payload: BuyerThreadIn,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Public: buyer reads their order thread (delivery code = access)."""
    from app.services.escrow_code_guard import (
        clear_code_failures,
        is_code_locked,
        register_code_failure,
    )

    owner = _lookup_store(db, slug, require_live=False)
    if is_code_locked(owner.id):
        raise HTTPException(
            status_code=429,
            detail="Too many attempts on this store. Please try again later.",
        )
    escrow = _escrow_by_code(db, owner.id, payload.code.strip())
    if not escrow:
        register_code_failure(owner.id)
        logger.warning("Invalid delivery-code attempt (thread) on store %s", slug)
        raise HTTPException(status_code=404, detail="That delivery code isn't valid.")
    clear_code_failures(owner.id)
    _mark_read(db, escrow.id, "seller")  # buyer has now seen the seller's messages
    return {
        "messages": [_msg_out(m, "buyer") for m in _thread(db, escrow.id)],
        "order": _buyer_order_view(escrow),
    }


@router.get("/storefront/orders/{invoice_id}/messages")
def seller_list_messages(
    invoice_id: str,
    data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Seller reads the thread for one of their storefront orders."""
    row = _load_owner_escrow(db, data_owner_id, invoice_id)
    if not row:
        raise HTTPException(status_code=404, detail="Order not found")
    escrow, _buyer = row
    _mark_read(db, escrow.id, "buyer")
    return {"messages": [_msg_out(m, "seller") for m in _thread(db, escrow.id)]}


@router.post("/storefront/orders/{invoice_id}/messages")
def seller_send_message(
    invoice_id: str,
    payload: SellerMessageIn,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    data_owner_id: Annotated[int, Depends(get_data_owner_id)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Seller replies on one of their storefront orders. Circumvention attempts
    (masked contact/account or off-platform pushes) flag the store. Scoped to the
    account owner so team members can reply; current_user_id records who sent it."""
    row = _load_owner_escrow(db, data_owner_id, invoice_id)
    if not row:
        raise HTTPException(status_code=404, detail="Order not found")
    escrow, _buyer = row
    if not _messaging_open(escrow):
        raise HTTPException(status_code=409, detail="Messaging is closed for this order.")

    m, result = _store_message(db, escrow, sender_role="seller", sender_user_id=current_user_id, body=payload.body)
    if result.flagged:
        try:
            from app.services.escrow_service import record_seller_circumvention

            seller = db.query(models.User).filter(models.User.id == current_user_id).first()
            if seller:
                record_seller_circumvention(db, seller)
        except Exception:  # noqa: BLE001
            logger.exception("Failed to record seller circumvention for order %s", invoice_id)

    if result.blocked:
        return {
            "ok": False,
            "blocked": True,
            "message": (
                "Payments and contact must stay on SuoOps. "
                "That message wasn't sent — repeated attempts flag your store."
            ),
        }
    return {
        "ok": True,
        "message": _msg_out(m, "seller"),
        "warning": "Sharing contact or payment details off-platform is not allowed and was hidden."
        if result.flagged
        else None,
    }
