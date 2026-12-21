"""Concierge setup: SuoOps admins set up a business's order/booking page with the owner's consent.

Every write needs a recorded owner consent from the last 48 hours and is logged.
Bank, payout, wallet, invoices, customers and messages are deliberately out of reach.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.rate_limit import limiter
from app.api.routes_admin_auth import get_current_admin
from app.api.routes_inventory.products import store_product_image
from app.api.routes_storefront import (
    _SLUG_RE,
    StorefrontUpdateIn,
    _apply_storefront_profile,
    _slugify,
    _storefront_out,
    _unique_slug,
)
from app.api.routes_user_logo import _upload_branding_image
from app.core.audit import log_audit_event
from app.db.session import get_db
from app.models import inventory_schemas, models
from app.models.admin_models import AdminUser, ConciergeLog
from app.models.inventory_models import Product
from app.services.inventory import build_inventory_service

router = APIRouter(prefix="/admin/concierge", tags=["admin"])

CONSENT_HOURS = 48
MAX_BULK_LINES = 100


def _business(db: Session, user_id: int) -> models.User:
    user = db.get(models.User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Business not found")
    return user


def _consent(db: Session, user_id: int) -> ConciergeLog | None:
    since = dt.datetime.now(dt.UTC) - dt.timedelta(hours=CONSENT_HOURS)
    return (
        db.query(ConciergeLog)
        .filter(ConciergeLog.user_id == user_id, ConciergeLog.action == "consent", ConciergeLog.created_at >= since)
        .order_by(ConciergeLog.id.desc())
        .first()
    )


def _require_consent(db: Session, user_id: int) -> None:
    if not _consent(db, user_id):
        raise HTTPException(
            status_code=403,
            detail="Record the owner's agreement first. It unlocks setup for 48 hours.",
        )


def _log(db: Session, admin: AdminUser, user_id: int, action: str, detail: dict | None = None) -> None:
    db.add(
        ConciergeLog(user_id=user_id, admin_id=admin.id, admin_email=admin.email, action=action, detail=detail or {})
    )
    log_audit_event(f"admin.concierge.{action}", user_id=admin.id, business_id=user_id, detail=detail or {})


def record_onboarding_consent(db: Session, admin: AdminUser, user_id: int, business_name: str) -> None:
    """New accounts created through concierge onboarding start with setup unlocked."""
    _log(db, admin, user_id, "consent", {"note": f"Account created by SuoOps concierge onboarding for {business_name}"})


def _products(db: Session, user_id: int) -> list[dict]:
    rows = db.query(Product).filter(Product.user_id == user_id).order_by(Product.id.desc()).limit(200).all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "price": str(p.selling_price),
            "fulfilment_type": p.fulfilment_type,
            "description": p.description,
            "image_url": p.image_url,
            "active": bool(p.is_active),
        }
        for p in rows
    ]


def _summary(db: Session, user: models.User) -> dict:
    consent = _consent(db, user.id)
    log = (
        db.query(ConciergeLog).filter(ConciergeLog.user_id == user.id).order_by(ConciergeLog.id.desc()).limit(50).all()
    )
    return {
        "business": {
            "id": user.id,
            "name": user.name,
            "business_name": user.business_name,
            "has_phone": bool(user.phone),
            "has_email": bool(user.email),
            "logo_url": user.logo_url,
        },
        "storefront": _storefront_out(db, user).model_dump(),
        "products": _products(db, user.id),
        "consent": (
            {
                "admin_email": consent.admin_email,
                "note": consent.detail.get("note"),
                "expires_at": (consent.created_at + dt.timedelta(hours=CONSENT_HOURS)).isoformat(),
            }
            if consent
            else None
        ),
        "log": [
            {
                "action": e.action,
                "admin_email": e.admin_email,
                "detail": e.detail,
                "created_at": e.created_at.isoformat(),
            }
            for e in log
        ],
    }


@router.get("/{user_id}")
def get_concierge(user_id: int, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> dict:
    return _summary(db, _business(db, user_id))


class ConsentIn(BaseModel):
    agreed: Literal[True]
    note: str = Field(min_length=10, max_length=500)


@router.post("/{user_id}/consent")
@limiter.limit("20/minute")
def record_consent(
    request: Request,
    user_id: int,
    payload: ConsentIn,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
) -> dict:
    user = _business(db, user_id)
    _log(db, admin, user_id, "consent", {"note": payload.note.strip()})
    db.commit()
    return _summary(db, user)


class ConciergeStorefrontIn(StorefrontUpdateIn):
    enable: bool = True


@router.patch("/{user_id}/storefront")
@limiter.limit("30/minute")
def update_storefront(
    request: Request,
    user_id: int,
    payload: ConciergeStorefrontIn,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
) -> dict:
    user = _business(db, user_id)
    _require_consent(db, user_id)
    if payload.slug is not None:
        slug = _slugify(payload.slug)
        if not slug or slug == "shop" or not _SLUG_RE.match(slug):
            raise HTTPException(status_code=400, detail="Choose a valid page link: letters, numbers and hyphens.")
        if slug != user.storefront_slug:
            user.storefront_slug = _unique_slug(db, slug, user.id)
    if payload.enable and not user.storefront_enabled:
        user.storefront_slug = user.storefront_slug or _unique_slug(
            db, _slugify(user.business_name or user.name or f"shop-{user.id}"), user.id
        )
        user.storefront_enabled = True
    _apply_storefront_profile(db, user, payload)
    changed = sorted(k for k, v in payload.model_dump(exclude_unset=True).items() if v is not None)
    _log(db, admin, user_id, "storefront", {"fields": changed})
    db.commit()
    return _summary(db, user)


@router.post("/{user_id}/logo")
@limiter.limit("10/minute")
async def upload_logo(
    request: Request,
    user_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
) -> dict:
    user = _business(db, user_id)
    _require_consent(db, user_id)
    await _upload_branding_image(
        file=file, current_user_id=user_id, db=db, field_name="logo_url", key_prefix="logos", label="Logo"
    )
    _log(db, admin, user_id, "logo")
    db.commit()
    db.refresh(user)
    return _summary(db, user)


class ConciergeProductIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    price: Decimal = Field(ge=0, le=Decimal("100000000"))
    description: str | None = Field(default=None, max_length=1000)
    fulfilment_type: Literal["physical", "service", "digital"] = "physical"
    duration_minutes: int | None = Field(default=None, ge=15, le=720)


def _create_product(db: Session, user_id: int, item: ConciergeProductIn):
    # Stock tracking stays off so items never show "out of stock" before the owner sets quantities.
    data = inventory_schemas.ProductCreate(
        name=item.name.strip(),
        selling_price=item.price,
        description=(item.description or "").strip() or None,
        fulfilment_type=item.fulfilment_type,
        duration_minutes=item.duration_minutes if item.fulfilment_type == "service" else None,
        track_stock=False,
        unit="service" if item.fulfilment_type == "service" else "pcs",
    )
    try:
        return build_inventory_service(db, user_id).create_product(data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{user_id}/products")
@limiter.limit("60/minute")
def add_product(
    request: Request,
    user_id: int,
    payload: ConciergeProductIn,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
) -> dict:
    user = _business(db, user_id)
    _require_consent(db, user_id)
    product = _create_product(db, user_id, payload)
    _log(db, admin, user_id, "product", {"product_id": product.id, "name": product.name})
    db.commit()
    return _summary(db, user)


_SEPARATORS = " \t-–—:|="
MAX_LINE = 300


def _split_price(line: str) -> tuple[str, Decimal] | None:
    """Split 'name … 25,000' / '₦18,500' / '5k' from the end of a line in linear time (no backtracking)."""
    text = line.rstrip()
    multiplier = Decimal(1)
    if text[-1:].lower() == "k":
        multiplier, text = Decimal(1000), text[:-1].rstrip()
    end = len(text)
    i = end
    while i > 0 and (text[i - 1].isdigit() or text[i - 1] in ",."):
        i -= 1
    digits = text[i:end].replace(",", "")
    if not digits or not digits[0].isdigit():
        return None
    try:
        amount = Decimal(digits)
    except InvalidOperation:
        return None
    if amount.as_tuple().exponent < -2:
        return None
    head = text[:i].rstrip()
    for prefix in ("₦", "NGN", "N"):
        # The naira prefix only counts when it isn't the end of a word ("session 5k" keeps its "n").
        if head.upper().endswith(prefix) and not head[: len(head) - len(prefix)][-1:].isalpha():
            head = head[: len(head) - len(prefix)]
            break
    head = head.rstrip(_SEPARATORS)
    for word in (" at", " for"):
        if head.lower().endswith(word):
            head = head[: -len(word)].rstrip(_SEPARATORS)
    return (head, amount * multiplier) if head else None


def parse_price_list(text: str) -> tuple[list[tuple[str, Decimal]], list[str]]:
    """'Chocolate cake – 25000', 'Red velvet: ₦18,500', 'Small chops 5k' -> (name, price); others skipped."""
    items: list[tuple[str, Decimal]] = []
    skipped: list[str] = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("•*-– ").strip()
        if not line:
            continue
        parsed = _split_price(line) if len(line) <= MAX_LINE else None
        if not parsed or len(parsed[0]) > 200:
            skipped.append(raw.strip()[:120])
            continue
        items.append(parsed)
    return items, skipped


class BulkIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    fulfilment_type: Literal["physical", "service", "digital"] = "physical"


@router.post("/{user_id}/products/bulk")
@limiter.limit("10/minute")
def add_products_bulk(
    request: Request,
    user_id: int,
    payload: BulkIn,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
) -> dict:
    user = _business(db, user_id)
    _require_consent(db, user_id)
    items, skipped = parse_price_list(payload.text)
    if len(items) > MAX_BULK_LINES:
        raise HTTPException(status_code=400, detail=f"Add at most {MAX_BULK_LINES} items at a time.")
    created = [
        _create_product(
            db, user_id, ConciergeProductIn(name=name, price=price, fulfilment_type=payload.fulfilment_type)
        )
        for name, price in items
    ]
    if created:
        _log(db, admin, user_id, "products_bulk", {"count": len(created), "names": [p.name for p in created][:20]})
    db.commit()
    return {**_summary(db, user), "created": len(created), "skipped": skipped}


@router.post("/{user_id}/products/{product_id}/image")
@limiter.limit("30/minute")
async def upload_product_image(
    request: Request,
    user_id: int,
    product_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
) -> dict:
    user = _business(db, user_id)
    _require_consent(db, user_id)
    product = await store_product_image(build_inventory_service(db, user_id), product_id, file)
    _log(db, admin, user_id, "product_image", {"product_id": product.id})
    db.commit()
    return _summary(db, user)


@router.post("/{user_id}/handover")
@limiter.limit("10/minute")
def handover(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
) -> dict:
    """Send the owner their link: WhatsApp inside the free 24-hour window, otherwise email."""
    from app.services.storefront_orders import whatsapp_if_open
    from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

    user = _business(db, user_id)
    _require_consent(db, user_id)
    out = _storefront_out(db, user)
    if not out.link_active or not out.link:
        raise HTTPException(status_code=409, detail="Turn on the page first so the link works.")
    first = (user.name or "").split(" ")[0] or "there"
    business = user.business_name or "your business"
    message = (
        f"Hi {first}, your SuoOps page for {business} is ready: {out.link}\n\n"
        "Share it on WhatsApp Status and Instagram so customers can order or book in one go. "
        "Log in at suoops.com with your number to check your products, prices and opening hours. "
        "Reply here if you'd like any changes."
    )
    channel = None
    if whatsapp_if_open(user.phone, message):
        channel = "whatsapp"
    elif user.email:
        try:
            if send_smtp_email(user.email, f"Your SuoOps page for {business} is ready", None, message):
                channel = "email"
        except EmailOutcomeUnknown:
            channel = "email"
        except Exception:  # noqa: BLE001
            channel = None
    if not channel:
        raise HTTPException(
            status_code=409,
            detail=(
                "Couldn't reach the owner: no WhatsApp chat in the last 24 hours and no working email. "
                "Share the link yourself."
            ),
        )
    _log(db, admin, user_id, "handover", {"channel": channel})
    db.commit()
    return {**_summary(db, user), "sent_via": channel}
