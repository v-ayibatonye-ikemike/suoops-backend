"""User profile and settings management endpoints."""

import logging
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUserDep, DataOwnerDep, require_admin_role
from app.api.rate_limit import limiter
from app.api.routes_admin_auth import get_current_admin
from app.api.routes_auth import get_current_user_id
from app.core.cache import cached
from app.core.encryption import decrypt_value
from app.db.session import get_db
from app.models import models, schemas
from app.services.account_deletion_service import (
    AccountDeletionBlockedError,
    AccountDeletionService,
)
from app.services.otp_service import OTPService

logger = logging.getLogger(__name__)
router = APIRouter()
otp_service = OTPService()


class InvoiceUsage(BaseModel):
    used_this_month: int
    limit: int | None = None
    remaining: int | None = None
    can_create_more: bool
    limit_message: str | None = None


class FeatureAccessOut(BaseModel):
    """Commission-model feature access; excludes internal user_id."""

    current_plan: str
    plan_price: float | None = None
    is_free_tier: bool
    features: dict[str, object]
    invoice_usage: InvoiceUsage
    upgrade_available: bool
    upgrade_url: str | None = None


class ActivationStateOut(BaseModel):
    """Derived activation facts; storefront setup is recommended, not required for 100%."""

    business_profile_ready: bool = Field(description="True when a non-empty business name is saved.")
    bank_details_ready: bool = Field(
        description="True when bank name, account number, and verified account name are all saved."
    )
    storefront_enabled: bool = Field(description="True when the public storefront is enabled.")
    storefront_profile_ready: bool = Field(
        description=(
            "True when logo, storefront description and state are saved and at least one active product "
            "has both a photo and description. This is recommended and does not affect progress_percent."
        )
    )
    product_count: int = Field(description="Total number of products, including inactive products.")
    online_payments_enabled: bool = Field(description="True when the user has an active merchant settlement account.")
    invoice_count: int = Field(description="Total revenue invoices; expense invoices are excluded.")
    paid_invoice_count: int = Field(description="Revenue invoices whose status is paid; expenses are excluded.")
    progress_percent: int = Field(
        ge=0,
        le=100,
        description=(
            "Percentage of six core milestones completed: business profile, bank details, first product, "
            "online payments, first revenue invoice, and first paid revenue invoice. Storefront milestones "
            "are recommendations and never block 100%."
        ),
    )
    onboarding_completed_at: str | None = Field(
        None, description="ISO timestamp when the user finished dashboard onboarding, or null."
    )
    first_invoice_at: str | None = Field(
        None, description="ISO timestamp of the business's first revenue invoice (any channel), or null."
    )
    first_store_order_at: str | None = Field(
        None, description="ISO timestamp of the first storefront order or storefront-checkout invoice, or null."
    )
    first_paid_at: str | None = Field(
        None,
        description=(
            "ISO timestamp when the first revenue invoice was paid (paid_at, else the status change time), "
            "ignoring payments still under review or rejected; null if none."
        ),
    )


class FeatureUsageOut(BaseModel):
    """Which features the current business already uses; drives the "What's next" suggestions.

    Team members get their team owner's business usage.
    """

    invoices_count: int = Field(description="Revenue invoices, including quick sales.")
    paid_invoices_count: int = Field(description="Revenue invoices whose status is paid.")
    unpaid_invoices_count: int = Field(description="Revenue invoices awaiting payment or confirmation.")
    overdue_invoices_count: int = Field(description="Unpaid revenue invoices past their due date.")
    has_quick_sale: bool = Field(description="At least one paid sale was recorded with Record a paid sale.")
    has_whatsapp_invoice: bool = Field(description="An invoice was created by chatting with SuoOps on WhatsApp.")
    expenses_count: int = Field(description="Recorded expenses.")
    has_order_costs: bool = Field(description="At least one expense is linked to a sale/order to show its profit.")
    products_count: int = Field(description="Active products and services.")
    products_with_photo_count: int = Field(description="Active products and services that have a photo.")
    has_stays: bool = Field(description="At least one active stay unit (shortlet/hotel room) exists.")
    has_calendar_sync: bool = Field(description="At least one external calendar (Airbnb, Booking.com…) is imported.")
    has_rooms: bool = Field(default=False, description="At least one named hotel room is set up.")
    has_guest_register: bool = Field(default=False, description="At least one guest register entry exists.")
    has_stay_settings: bool = Field(
        default=False, description="Stay price rules, discounts, deposit or ID check are set on a unit.",
    )
    business_niche: str | None = Field(default=None, description="The business niche, if set.")
    business_niche_set: bool = Field(default=False, description="The owner confirmed the business niche.")
    menu_tools: dict[str, bool] | None = Field(
        default=None, description="Optional tools the owner turned on or off in the menu (others follow the niche).",
    )
    has_bookable_services: bool = Field(description="At least one active service item customers can book.")
    has_rebook_nudges: bool = Field(
        default=False, description="At least one active service reminds customers to rebook after some weeks.",
    )
    has_booking_policy: bool = Field(default=False, description="A written cancellation policy is saved for bookings.")
    has_store: bool = Field(description="The public storefront is enabled and active.")
    storefront_orders_count: int = Field(description="Storefront order and booking requests, including logged orders.")
    has_logged_order: bool = Field(description="The seller has logged an order from chat or a call.")
    has_rider_link: bool = Field(description="A rider link has been created for a delivery.")
    has_group_order: bool = Field(description="At least one group order exists.")
    has_board_card: bool = Field(default=False, description="A job on the production board was moved or assigned.")
    has_cod: bool = Field(default=False, description="A delivery was marked cash on delivery.")
    has_dispatch_merchant: bool = Field(default=False, description="A merchant was added for dispatch deliveries.")
    has_ticket_event: bool = Field(description="At least one ticketed event exists.")
    has_part_payment: bool = Field(description="A part payment has been recorded by hand.")
    has_bank_match: bool = Field(description="A payment was recorded by matching a bank alert.")
    has_reviews: bool = Field(description="The store has at least one customer review.")
    has_sent_reminder: bool = Field(description="A reviewed payment reminder has been sent from Collections.")
    has_job_cards: bool = Field(default=False, description="At least one job card (item left for repair) exists.")
    has_quotes: bool = Field(default=False, description="At least one quote exists.")
    has_approved_quote: bool = Field(default=False, description="An approved quote is waiting to be invoiced.")
    online_payments_enabled: bool = Field(description="Online payments are active.")
    has_logo: bool = Field(description="A business logo is saved.")
    whatsapp_connected: bool = Field(description="The signed-in user's own WhatsApp number is verified.")
    bank_details_set: bool = Field(description="Bank name, account number and account name are saved.")
    tax_profile_set: bool = Field(description="The tax profile has a TIN, turnover or VAT registration saved.")
    team_members_count: int = Field(description="Members in the business owner's team (excluding the owner).")


@router.get("/me/feature-usage", response_model=FeatureUsageOut)
def get_feature_usage(
    current_user_id: CurrentUserDep, data_owner_id: DataOwnerDep, db: Annotated[Session, Depends(get_db)]
) -> FeatureUsageOut:
    """Return cheap usage facts for the current business (team members see the owner's business)."""
    from app.services.feature_usage import get_feature_usage as compute_feature_usage

    usage = compute_feature_usage(db, data_owner_id, current_user_id)
    if usage is None:
        raise HTTPException(status_code=404, detail="User not found")
    return FeatureUsageOut(**usage)


def _check_is_influencer(db: Session, user_id: int) -> bool:
    """Check if user has an active influencer referral code."""
    from app.models.referral_models import ReferralCode

    code = (
        db.query(ReferralCode.is_influencer)
        .filter(
            ReferralCode.user_id == user_id,
            ReferralCode.is_influencer.is_(True),
        )
        .first()
    )
    return bool(code)


@router.get("/me/activation-state", response_model=ActivationStateOut)
def get_activation_state(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    data_owner_id: DataOwnerDep,
    db: Annotated[Session, Depends(get_db)],
) -> ActivationStateOut:
    """Return current activation state derived entirely from existing records."""
    from app.models.inventory_models import Product
    from app.models.models import Invoice

    user = db.query(models.User).filter(models.User.id == current_user_id).one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    product_count, listable_product_count = (
        db.query(
            func.count(Product.id),
            func.sum(
                case(
                    (
                        Product.is_active.is_(True)
                        & Product.description.isnot(None)
                        & (Product.description != "")
                        & Product.image_url.isnot(None)
                        & (Product.image_url != ""),
                        1,
                    ),
                    else_=0,
                )
            ),
        )
        .filter(Product.user_id == current_user_id)
        .one()
    )
    invoice_count, paid_invoice_count = (
        db.query(
            func.count(Invoice.id),
            func.sum(case((Invoice.status == "paid", 1), else_=0)),
        )
        .filter(
            Invoice.issuer_id == current_user_id,
            Invoice.invoice_type == "revenue",
        )
        .one()
    )

    business_profile_ready = bool((user.business_name or "").strip())
    bank_details_ready = bool(user.bank_name and user.account_number and user.account_name)
    online_payments_enabled = user.online_payments_active
    product_count = int(product_count or 0)
    invoice_count = int(invoice_count or 0)
    paid_invoice_count = int(paid_invoice_count or 0)
    storefront_profile_ready = bool(
        user.logo_url
        and (user.storefront_description or "").strip()
        and user.storefront_state
        and (listable_product_count or 0) > 0
    )

    core_milestones = (
        business_profile_ready,
        bank_details_ready,
        product_count > 0,
        online_payments_enabled,
        invoice_count > 0,
        paid_invoice_count > 0,
    )
    progress_percent = sum(core_milestones) * 100 // len(core_milestones)

    return ActivationStateOut(
        business_profile_ready=business_profile_ready,
        bank_details_ready=bank_details_ready,
        storefront_enabled=bool(user.storefront_enabled),
        storefront_profile_ready=storefront_profile_ready,
        product_count=product_count,
        online_payments_enabled=online_payments_enabled,
        invoice_count=invoice_count,
        paid_invoice_count=paid_invoice_count,
        progress_percent=progress_percent,
        onboarding_completed_at=_iso(user.onboarding_completed_at),
        **_milestone_times(db, data_owner_id),
    )


def _milestone_times(db: Session, owner_id: int) -> dict[str, str | None]:
    """First invoice / store order / payment times for the business (three cheap MIN queries)."""
    from sqlalchemy import or_

    from app.models.models import Invoice

    revenue = (Invoice.issuer_id == owner_id, Invoice.invoice_type == "revenue")
    first_invoice, first_store_invoice = db.query(
        func.min(Invoice.created_at),
        func.min(case((Invoice.channel == "storefront", Invoice.created_at))),
    ).filter(*revenue).one()
    first_request = (
        db.query(func.min(models.StorefrontRequest.created_at))
        .filter(models.StorefrontRequest.user_id == owner_id, models.StorefrontRequest.source == "store")
        .scalar()
    )
    first_paid = (
        db.query(func.min(func.coalesce(Invoice.paid_at, Invoice.status_updated_at)))
        .filter(
            *revenue,
            Invoice.status == "paid",
            or_(Invoice.payment_review_status.is_(None), Invoice.payment_review_status == "approved"),
        )
        .scalar()
    )
    store = [_aware(at) for at in (first_store_invoice, first_request) if at is not None]
    return {
        "first_invoice_at": _iso(first_invoice),
        "first_store_order_at": _iso(min(store)) if store else None,
        "first_paid_at": _iso(first_paid),
    }


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):  # SQLite returns MIN() over datetimes as text
        value = datetime.fromisoformat(value)
    return _aware(value).isoformat()


class OnboardingCompleteOut(BaseModel):
    onboarding_completed_at: str


@router.post("/me/onboarding/complete", response_model=OnboardingCompleteOut)
def complete_onboarding(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> OnboardingCompleteOut:
    """Record that onboarding is finished. Idempotent: the first completion time is kept."""
    user = db.query(models.User).filter(models.User.id == current_user_id).with_for_update().one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.onboarding_completed_at is None:
        user.onboarding_completed_at = datetime.now(timezone.utc)
        db.commit()
    return OnboardingCompleteOut(onboarding_completed_at=_iso(user.onboarding_completed_at))


@router.get("/me", response_model=schemas.UserOut)
def get_profile(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """Return the current user's core profile and legacy billing fields."""
    from app.utils.feature_gate import FeatureGate

    gate = FeatureGate(db, current_user_id)
    user = gate.user

    # If pilot encryption stored encrypted email, attempt decrypt
    email_plain = decrypt_value(user.email) if user.email else None

    # Safely get legacy invoice count (kept for backward compat; frontend uses wallet)
    invoice_balance = getattr(user, "invoice_balance", 0) or 0

    # Generate fresh presigned URLs for stored branding assets.
    def _fresh_branding_url(stored_url: str | None) -> str | None:
        if not stored_url:
            return None
        from app.storage.s3_client import s3_client

        key = s3_client.extract_key_from_url(stored_url)
        fresh_url = s3_client.get_presigned_url(key, expires_in=3600) if key else None
        return fresh_url or stored_url

    fresh_logo_url = _fresh_branding_url(user.logo_url)
    fresh_cover_url = _fresh_branding_url(user.storefront_cover_url)

    # Has the user ever created a revenue invoice? Drives the dashboard's
    # first-invoice activation prompt (invoices_this_month is deprecated/0, so
    # the prompt used to never clear — e.g. after invoicing via WhatsApp).
    from app.models.models import Invoice

    has_invoiced = (
        db.query(Invoice.id).filter(Invoice.issuer_id == user.id, Invoice.invoice_type == "revenue").first() is not None
    )

    return schemas.UserOut(
        usdt_invoice_enabled=False,
        id=user.id,
        # A number still waiting to be proven shows as the (unverified) phone so the
        # dashboard asks the user to verify it.
        phone=user.phone or user.pending_phone,
        phone_verified=bool(user.phone and user.phone_verified),
        pending_phone=user.pending_phone,
        email=email_plain,
        name=user.name,
        business_name=user.business_name,
        bank_name=user.bank_name,
        account_number=user.account_number,
        plan=user.effective_plan.value,  # Uses effective_plan to respect pro_override
        invoice_balance=invoice_balance,  # Legacy count (kept for backward compat)
        wallet_balance_kobo=getattr(user, "wallet_balance_kobo", 0) or 0,
        invoices_this_month=0,  # Deprecated, kept for backward compat
        logo_url=fresh_logo_url,
        storefront_cover_url=fresh_cover_url,
        subscription_expires_at=user.subscription_expires_at,
        subscription_started_at=user.usage_reset_at,  # When current billing cycle started
        is_influencer=_check_is_influencer(db, user.id),
        online_payments_enabled=user.online_payments_active,
        storefront_enabled=bool(getattr(user, "storefront_enabled", False)),
        has_invoiced=has_invoiced,
        business_niche=user.business_niche,
        business_niche_confirmed=user.business_niche_confirmed_at is not None,
    )


class BusinessNicheOut(BaseModel):
    business_niche: str | None = Field(description="The saved niche (null until chosen).")
    business_niche_confirmed: bool = Field(description="The owner chose or confirmed the niche.")
    business_niche_confirmed_at: str | None = None
    suggested_niche: str | None = Field(description="The saved niche, else a keyword guess from the latest items.")
    niches: list[str] = Field(description="Every allowed niche.")


class BusinessNicheIn(BaseModel):
    niche: Literal[
        "beauty", "food", "fashion", "photo_events", "stays", "hotel", "events",
        "home_services", "laundry", "logistics", "retail", "other",
        "auto_repair", "device_repair", "shoes_leather",
    ]


MenuTool = Literal["stays", "job_cards", "quotes", "board", "deliveries"]


class MenuToolsIn(BaseModel):
    menu_tools: dict[MenuTool, bool] = Field(
        description="Only the tools the owner changed; tools left out follow the business niche.",
    )


class MenuToolsOut(BaseModel):
    menu_tools: dict[str, bool] = Field(description="The owner's saved menu choices.")


@router.get("/me/niche", response_model=BusinessNicheOut)
def get_business_niche(data_owner_id: DataOwnerDep, db: Annotated[Session, Depends(get_db)]) -> BusinessNicheOut:
    """The business's niche and a best guess for businesses that haven't chosen one (team members see the owner's)."""
    from app.services import business_niche

    owner = db.get(models.User, data_owner_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="User not found")
    return BusinessNicheOut(**business_niche.niche_out(db, owner))


@router.put("/me/niche", response_model=BusinessNicheOut, dependencies=[Depends(require_admin_role)])
@limiter.limit("20/minute")
def set_business_niche(
    request: Request, body: BusinessNicheIn, data_owner_id: DataOwnerDep, db: Annotated[Session, Depends(get_db)],
) -> BusinessNicheOut:
    """Choose or confirm the business niche (owner only)."""
    from app.services import business_niche

    owner = db.get(models.User, data_owner_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="User not found")
    business_niche.set_niche(owner, body.niche)
    db.commit()
    return BusinessNicheOut(**business_niche.niche_out(db, owner))


@router.put("/me/menu-tools", response_model=MenuToolsOut, dependencies=[Depends(require_admin_role)])
@limiter.limit("30/minute")
def set_menu_tools(
    request: Request, body: MenuToolsIn, data_owner_id: DataOwnerDep, db: Annotated[Session, Depends(get_db)],
) -> MenuToolsOut:
    """Replace the business's own menu choices for optional tools (owner/admin only)."""
    owner = db.get(models.User, data_owner_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="User not found")
    owner.menu_tools = dict(body.menu_tools) or None
    db.commit()
    return MenuToolsOut(menu_tools=owner.menu_tools or {})


@router.get("/me/features", response_model=FeatureAccessOut)
async def get_feature_access(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """
    Get commission-model feature access and wallet availability.

    Every feature is included. Manual invoice creation depends only on whether
    the prepaid wallet can cover the applicable commission.
    """
    from app.utils.feature_gate import FeatureGate

    async def _produce():
        gate = FeatureGate(db, current_user_id)
        user = gate.user
        can_create, limit_message = gate.can_create_invoice()
        monthly_count = gate.get_monthly_invoice_count()
        return {
            "user_id": user.id,
            "current_plan": "commission",
            "plan_price": None,
            "is_free_tier": False,
            "features": models.SubscriptionPlan.FREE.features,
            "invoice_usage": {
                "used_this_month": monthly_count,
                "limit": None,
                "remaining": None,
                "can_create_more": can_create,
                "limit_message": limit_message,
            },
            "upgrade_available": False,
            "upgrade_url": None,
        }

    # Cache per-user feature access for 20s to reduce DB pressure during polling
    return await cached(f"user:{current_user_id}:features", 20, _produce)


class UpdateProfileRequest(BaseModel):
    """Request to update user profile."""

    name: str = Field(..., min_length=1, max_length=120, description="User's full name")


class UpdateProfileResponse(BaseModel):
    """Response after profile update."""

    success: bool
    message: str
    name: str


@router.patch("/me", response_model=UpdateProfileResponse)
@limiter.limit("10/minute")
def update_profile(
    request: Request,
    body: UpdateProfileRequest,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """
    Update the current user's profile information.

    Currently supports:
    - Name updates

    Returns updated profile data.
    """
    user = db.query(models.User).filter(models.User.id == current_user_id).one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Update name
    user.name = body.name.strip()

    try:
        db.commit()
        db.refresh(user)

        return UpdateProfileResponse(success=True, message="Profile updated successfully", name=user.name)
    except Exception as e:
        logger.error("Profile update failed for user %s: %s", current_user_id, e, exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to update profile. Please try again.")


class DeleteAccountRequest(BaseModel):
    """Request to delete user account."""

    confirmation: str  # Must be "DELETE MY ACCOUNT" to confirm


class DeleteAccountResponse(BaseModel):
    """Response after account deletion."""

    success: bool
    message: str
    deleted_items: dict | None = None


@router.delete("/me", response_model=DeleteAccountResponse)
@limiter.limit("3/hour")
def delete_own_account(
    request: Request,
    request_body: DeleteAccountRequest,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """
    Delete the current user's account and all associated data.

    This action is IRREVERSIBLE. All data including invoices, customers,
    inventory, and settings will be permanently deleted.

    Requires confirmation text "DELETE MY ACCOUNT" to proceed.
    """
    # Require explicit confirmation
    if request_body.confirmation != "DELETE MY ACCOUNT":
        raise HTTPException(
            status_code=400, detail="Invalid confirmation. Type 'DELETE MY ACCOUNT' to confirm deletion."
        )

    try:
        service = AccountDeletionService(db)
        result = service.delete_account(user_id=current_user_id, deleted_by_user_id=current_user_id)

        return DeleteAccountResponse(
            success=True,
            message="Your account has been permanently deleted.",
            deleted_items=result.get("deleted_items"),
        )
    except AccountDeletionBlockedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error("Account deletion failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete account. Please contact support.")


@router.delete("/admin/{user_id}", response_model=DeleteAccountResponse)
def admin_delete_account(
    user_id: int,
    request: DeleteAccountRequest,
    admin_user=Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """
    Admin endpoint to delete any user account.

    Requires admin role and confirmation text "DELETE MY ACCOUNT".
    Note: get_current_admin already verifies admin privileges.
    """
    # Require explicit confirmation
    if request.confirmation != "DELETE MY ACCOUNT":
        raise HTTPException(
            status_code=400, detail="Invalid confirmation. Type 'DELETE MY ACCOUNT' to confirm deletion."
        )

    # Verify target user exists
    target_user = db.query(models.User).filter(models.User.id == user_id).one_or_none()
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    service = AccountDeletionService(db)

    try:
        result = service.delete_account(
            user_id=user_id,
            deleted_by_user_id=None,  # Admin deletion, not self-deletion
        )

        logger.info("Admin %s deleted user %s", admin_user.email, user_id)

        return DeleteAccountResponse(
            success=True,
            message=f"Account {user_id} has been permanently deleted.",
            deleted_items=result.get("deleted_items"),
        )
    except AccountDeletionBlockedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error("Admin account deletion failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete account. Please check logs.")


"""Logo, phone, and bank endpoints moved to dedicated modules.

Remaining responsibilities:
- Profile retrieval
- Feature access introspection
"""
