from __future__ import annotations

import datetime as dt
import enum
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    BigInteger,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    and_,
    or_,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func, text
from sqlalchemy.sql.elements import ColumnElement

from app.db.base_class import Base

if TYPE_CHECKING:
    from app.models.inventory_models import (
        Product,
        ProductCategory,
        PurchaseOrder,
        StockMovement,
        Supplier,
    )
    from app.models.oauth_models import OAuthToken
    from app.models.payment_models import PaymentTransaction
    from app.models.referral_models import ReferralCode, ReferralReward
    from app.models.tax_models import FiscalInvoice, TaxProfile, VATReturn
else:
    # Import at runtime for SQLAlchemy relationship resolution
    from app.models import (
        admin_models,  # noqa: F401
        inventory_models,  # noqa: F401
        oauth_models,  # noqa: F401
        payment_models,  # noqa: F401
        referral_models,  # noqa: F401
        retention_models,  # noqa: F401
        tax_models,  # noqa: F401
        whatsapp_models,  # noqa: F401
    )

    FiscalInvoice = "FiscalInvoice"
    TaxProfile = "TaxProfile"
    VATReturn = "VATReturn"
    OAuthToken = "OAuthToken"
    Product = "Product"
    ProductCategory = "ProductCategory"
    StockMovement = "StockMovement"
    Supplier = "Supplier"
    PurchaseOrder = "PurchaseOrder"
    ReferralCode = "ReferralCode"
    ReferralReward = "ReferralReward"


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class SubscriptionPlan(str, enum.Enum):
    """Legacy plan values retained for historical billing records."""

    FREE = "free"
    PRO = "pro"
    # STARTER removed - no need for plan toggle, users just buy invoice packs
    # BUSINESS removed - all users migrated to PRO

    @property
    def monthly_price(self) -> int:
        """Pro features price in Naira (prepaid, not recurring).

        FREE has no fee - users just buy invoice packs.
        Pro is prepaid: ₦2,000 Pro Pack (20 invoices + 30 days of premium
        features) or ₦1,500 Pro Features pass (30 days, features only).
        """
        prices = {
            SubscriptionPlan.FREE: 0,
            SubscriptionPlan.PRO: 2000,  # Pro Pack: 20 invoices + 30 days Pro features
        }
        return prices.get(self, 0)

    @property
    def price(self) -> int:
        """Alias for monthly_price for backward compatibility."""
        return self.monthly_price

    @property
    def invoices_included(self) -> int:
        """Number of invoices included with monthly subscription.

        Pro plan includes 50 invoices per month.
        Free users get 2 free invoices to start, then buy packs.
        """
        if self == SubscriptionPlan.PRO:
            return 50
        return 0

    @property
    def has_monthly_subscription(self) -> bool:
        """Check if plan requires monthly subscription payment."""
        return self == SubscriptionPlan.PRO

    @property
    def has_premium_features(self) -> bool:
        """All features are free under the commission model (Pro removed)."""
        return True

    @property
    def features(self) -> dict:
        """Return commission-model access; every product feature is included."""
        return {
            "invoice_pack_price": 1250,  # ₦1,250 per 50 invoices
            "invoice_pack_size": 50,  # 50 invoices per pack
            "whatsapp_bot": True,  # Available to all
            "email_notifications": True,  # Available to all
            "pdf_generation": True,  # Available to all
            "qr_verification": True,  # Available to all
            # Commission model (Pro removed): every feature is free for all users.
            "tax_automation": True,
            "tax_reports": True,
            "custom_branding": True,
            "inventory": True,
            "team_management": True,
            "priority_support": True,
            "voice_invoice": True,
            "voice_quota": 15,
            "cash_dashboard": True,
            "customer_insights": True,
            "professionalism_score": True,
            "margin_insights": True,
            "daily_summary": True,
        }


class Customer(Base):
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[str | None]
    email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    extra: Mapped[dict] = mapped_column(JSON, default=dict)
    # WhatsApp opt-in: True if customer has replied to our bot (can receive messages)
    whatsapp_opted_in: Mapped[bool] = mapped_column(default=False)
    invoices: Mapped[list[Invoice]] = relationship("Invoice", back_populates="customer")  # type: ignore


class Invoice(Base):
    @classmethod
    def reporting_amount(cls):
        """Only verified naira proceeds may enter fiat totals for USDT invoices."""
        from sqlalchemy import case, select

        proceeds = (
            select(BitnobLiveCheckout.amount_kobo)
            .where(BitnobLiveCheckout.invoice_id == cls.id)
            .correlate(cls)
            .scalar_subquery()
        )
        return case(
            (cls.status == "expense_draft", 0),
            ((cls.currency == "USDT") & (cls.status == "paid"), proceeds / 100),
            (cls.currency == "USDT", 0),
            else_=cls.amount,
        )

    __table_args__ = (
        Index("ix_invoice_issuer_wa_pending", "issuer_id", "whatsapp_delivery_pending"),
        Index("ix_invoice_customer_status", "customer_id", "status"),
        Index("ix_invoice_payment_review_queue", "payment_review_status", "paid_at", "id"),
        UniqueConstraint("issuer_id", "source_message_key", name="uq_invoice_issuer_source_message"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[str] = mapped_column(String(40), unique=True, index=True)

    @property
    def display_number(self) -> str:
        """Presentation only. Links and provider references still require invoice_id."""
        return f"INV-{self.id:06d}" if self.id is not None else self.invoice_id

    @property
    def balance_due(self) -> Decimal:
        """What the buyer still owes; zero once the invoice is paid or cancelled."""
        if self.status in ("paid", "cancelled"):
            return Decimal("0")
        return max(Decimal(self.amount or 0) - Decimal(self.amount_paid or 0), Decimal("0"))

    @property
    def payment_reference(self) -> str | None:
        """Short code buyers add to a bank transfer description so the seller can match it."""
        from app.utils.payment_reference import encode

        return encode(self.id) if self.id is not None else None

    source_message_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    issuer_id: Mapped[int] = mapped_column(ForeignKey("user.id"))  # type: ignore
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)  # type: ignore
    amount: Mapped[Decimal] = mapped_column(Numeric(scale=2))
    currency: Mapped[str] = mapped_column(String(4), default="NGN", server_default="NGN")
    # WhatsApp delivery pending: True if waiting for customer to opt-in before sending
    whatsapp_delivery_pending: Mapped[bool] = mapped_column(default=False, index=True)
    discount_amount: Mapped[Decimal | None] = mapped_column(Numeric(scale=2), nullable=True)
    # Sum of recorded part payments; the invoice stays unpaid until the balance is cleared.
    amount_paid: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0"), server_default="0")
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    bitnob_checkout_reference: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    payment_review_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    payment_review_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payment_review_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    payment_reviewed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_reviewed_by_admin_id: Mapped[int | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    due_date: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
    )
    pdf_url: Mapped[str | None]
    # When customer payment is confirmed and invoice marked paid
    paid_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the buyer last started paying; event seats stay held for tickets.SEAT_HOLD after it.
    seats_held_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Refundable caution (security) deposit collected on this invoice for a stay. It is a
    # liability owed back to the guest, so revenue and VAT reports exclude it; amounts the
    # host keeps are moved out of it when the caution fee is settled.
    caution_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    # Separate receipt PDF (with PAID watermark)
    receipt_pdf_url: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # VAT and fiscalization fields (NRS 2026 compliance)
    vat_rate: Mapped[float | None] = mapped_column(default=7.5)
    vat_amount: Mapped[Decimal | None] = mapped_column(Numeric(scale=2), default=0)
    vat_category: Mapped[str | None] = mapped_column(String(20), default="standard")
    is_fiscalized: Mapped[bool] = mapped_column(default=False)
    fiscal_code: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True, index=True)

    # Unified Invoice/Expense fields (revenue or expense tracking)
    invoice_type: Mapped[str] = mapped_column(
        String(20),
        default="revenue",
        index=True,
    )  # "revenue" or "expense"
    # For expenses: rent, utilities, etc.
    category: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    vendor_name: Mapped[str | None] = mapped_column(String(200), nullable=True)  # For expenses: supplier name
    merchant: Mapped[str | None] = mapped_column(String(200), nullable=True)  # Merchant/vendor alternative field
    receipt_url: Mapped[str | None] = mapped_column(String(500), nullable=True)  # Receipt image/PDF URL
    receipt_text: Mapped[str | None] = mapped_column(Text, nullable=True)  # OCR extracted text
    input_method: Mapped[str | None] = mapped_column(String(20), nullable=True)  # voice, text, photo, manual
    channel: Mapped[str | None] = mapped_column(String(20), nullable=True)  # whatsapp, email, dashboard, quick_sale
    # How the sale was actually collected: cash, transfer, card, other. Populated
    # for quick-sale (walk-in/in-person) invoices so the business's collection
    # method is captured alongside the amount — the in-person equivalent of a
    # POS transaction record.
    payment_method: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Fee ledger: the SuoOps commission (kobo) actually locked in for THIS invoice
    # at creation — manual invoices at the manual rate (charged from the wallet),
    # storefront/online at the storefront rate (collected by Paystack on payment).
    # Audited wallet refunds reduce this to the net fee; the original is retained in the audit log.
    # Persisted so commission reports read the fee that was really charged instead
    # of recomputing at the current rate (which would rewrite history when rates
    # change). NULL only for legacy rows created before this column / for expenses.
    platform_fee_kobo: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # NULL preserves legacy billing. Even a rounded zero locks an invoice to online checkout.
    online_fee_kobo: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pricing_paid_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    storefront_delivery_address: Mapped[str | None] = mapped_column(String(200))
    storefront_photo: Mapped[str | None] = mapped_column(Text, deferred=True)
    legacy_bank_hidden: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    verified: Mapped[bool | None] = mapped_column(default=False, nullable=True)  # For expense verification
    expense_flag_reason: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    expense_verification_status: Mapped[str | None] = mapped_column(String(24))
    expense_evidence_digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    expense_reference_digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    expense_supplier_email: Mapped[str | None] = mapped_column(String(255))
    expense_confirmation_digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    expense_confirmation_expires: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)  # Additional notes
    # Expense only: the sale/order (revenue invoice) this cost was spent on, for profit per order.
    cost_for_invoice_id: Mapped[int | None] = mapped_column(
        ForeignKey("invoice.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # Track which user actually created the invoice (for team scenarios - allows confirmation only by creator)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"), nullable=True, index=True)

    # Track which user last updated the invoice status (paid/cancelled)
    status_updated_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"), nullable=True, index=True)
    status_updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    customer: Mapped[Customer] = relationship("Customer", back_populates="invoices")  # type: ignore
    issuer: Mapped[User] = relationship("User", back_populates="issued_invoices", foreign_keys=[issuer_id])  # type: ignore
    created_by: Mapped[User | None] = relationship("User", foreign_keys=[created_by_user_id])  # type: ignore
    status_updated_by: Mapped[User | None] = relationship("User", foreign_keys=[status_updated_by_user_id])  # type: ignore
    lines: Mapped[list[InvoiceLine]] = relationship(
        "InvoiceLine",
        back_populates="invoice",
        cascade="all, delete-orphan",
    )  # type: ignore
    fiscal_data: Mapped[FiscalInvoice | None] = relationship(
        "FiscalInvoice",
        back_populates="invoice",
        uselist=False,
    )  # type: ignore
    cost_for_invoice: Mapped[Invoice | None] = relationship(
        "Invoice", remote_side=[id], foreign_keys=[cost_for_invoice_id], passive_deletes=True
    )  # type: ignore


class InvoiceLine(Base):
    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoice.id"), index=True)  # type: ignore
    description: Mapped[str]
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(scale=2))
    # Link to inventory product for automatic stock tracking
    product_id: Mapped[int | None] = mapped_column(ForeignKey("product.id"), nullable=True, index=True)
    invoice: Mapped[Invoice] = relationship("Invoice", back_populates="lines")  # type: ignore
    product: Mapped[Product | None] = relationship("Product", foreign_keys=[product_id])  # type: ignore


class User(Base):
    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True, index=True)
    email: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True, index=True)
    # Encrypted email (Fernet) stored separately; plaintext email remains in `email` for now.
    # Future policy may remove plaintext after full migration & token flows updated.
    email_enc: Mapped[str | None] = mapped_column(String(512), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    phone_verified: Mapped[bool] = mapped_column(default=False, server_default="false")
    # A number this account asked for but hasn't proven yet (see services.phone_claims).
    # Not unique: several accounts may claim one number; whoever proves it gets ``phone``.
    pending_phone: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    pending_phone_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # OTP for phone verification (temporary, cleared after verification)
    phone_otp: Mapped[str | None] = mapped_column(String(6), nullable=True)
    last_login: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
        index=True,
    )
    # Subscription plan with default FREE tier
    plan: Mapped[SubscriptionPlan] = mapped_column(
        Enum(SubscriptionPlan),
        default=SubscriptionPlan.FREE,
        server_default="free",
        nullable=False,
        index=True,
    )
    # When the current paid subscription expires (NULL for free tier)
    subscription_expires_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    # When the current paid subscription started (for billing cycle calculations)
    subscription_started_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    # Invoice balance: purchased invoices available to use (100 invoices = ₦2,500 pack)
    # Decremented when creating revenue invoices. Users buy packs to replenish.
    invoice_balance: Mapped[int] = mapped_column(Integer, default=2, server_default="2")
    # Prepaid wallet balance in KOBO. Manual invoices deduct 0.2%, minimum ₦50,
    # maximum ₦200, at creation; this is the active billing field. New signups start with
    # a ₦100 starter wallet.
    # invoice_balance above is legacy (migrated into this wallet at ₦30/credit).
    wallet_balance_kobo: Mapped[int] = mapped_column(Integer, default=10000, server_default="10000")
    # Non-cash credit (signup grant, referral/concierge/admin credits) inside wallet_balance_kobo.
    # Spent first on invoice fees; real money = wallet_balance_kobo - wallet_promo_kobo.
    wallet_promo_kobo: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Legacy field - kept for backward compatibility, will be deprecated
    # Track monthly invoice usage (resets based on subscription start, not calendar month)
    invoices_this_month: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Track when usage was last reset (for billing cycle)
    usage_reset_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
    )
    # Business bank account details (shown on invoices for customer payments)
    business_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # What kind of business this is (app.services.business_niche.NICHES); picks storefront
    # wording and defaults. ``business_niche_confirmed_at`` is set when the owner chooses it.
    business_niche: Mapped[str | None] = mapped_column(String(20), nullable=True)
    business_niche_confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Owner's own menu choices for optional tools ({"quotes": true, "board": false}); only explicit
    # changes are stored so the niche keeps supplying the defaults.
    menu_tools: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Evening recap (and the Monday catch-up for weeks without one). Only sent when something
    # happened or needs the owner; the last-sent stamps keep reruns idempotent.
    daily_summary_email_enabled: Mapped[bool] = mapped_column(default=True, server_default="true", nullable=False)
    recap_last_daily_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    recap_last_weekly_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    bank_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    account_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    account_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Referral payout bank account (separate from business bank for commission payouts)
    payout_bank_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    payout_account_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    payout_account_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Paystack subscription tracking (for auto-recurring billing)
    paystack_subscription_code: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    paystack_customer_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Paystack Transfer Recipient (RCP_...) for escrow payouts — created from the
    # business's payout/bank details; reused for every storefront-order release.
    paystack_recipient_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Escrow payouts are frozen until this time after a payout/bank-details change
    # (anti-account-takeover). NULL = not frozen.
    payout_frozen_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # When the business accepted the Terms & Conditions (incl. buyer-protection /
    # escrow policy) at signup. NULL = legacy account created before T&C gating.
    terms_accepted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Paystack subaccount for online payments / marketplace splits. Created from
    # the business's bank details; each sale settles to their bank minus the
    # platform commission. `active` is True once the subaccount is verified.
    paystack_subaccount_code: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    paystack_subaccount_active: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    flutterwave_subaccount_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    flutterwave_subaccount_bank_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    flutterwave_subaccount_active: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    online_payments_opt_in: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    online_terms_v1_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Public storefront: a shareable catalog of the business's inventory.
    storefront_enabled: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    storefront_slug: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True, unique=True)
    # Short public description of what the shop sells (shown in the directory).
    storefront_description: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # Location — shown on the store page + powers "get directions".
    storefront_address: Mapped[str | None] = mapped_column(String(200), nullable=True)
    storefront_city: Mapped[str | None] = mapped_column(String(80), nullable=True)
    storefront_state: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # Weekly opening hours: {"0": {"open": "09:00", "close": "18:00"}, ...} (0=Mon).
    storefront_hours: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # How many bookings the business can serve at the same time (chairs, staff, rooms).
    booking_capacity: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    # Appointment (time-slot booking) policy: reminders, self-service reschedule window and
    # the cancellation terms shown to customers before they book.
    appt_reminders_enabled: Mapped[bool] = mapped_column(default=True, server_default="true", nullable=False)
    reschedule_cutoff_hours: Mapped[int] = mapped_column(Integer, default=24, server_default="24", nullable=False)
    max_reschedules: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    cancellation_policy: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cancel_keeps_deposit: Mapped[bool] = mapped_column(default=True, server_default="true", nullable=False)
    # Single editable promo/announcement banner shown atop the store.
    storefront_announcement: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Link-in-bio social/contact links, validated by app.services.storefront_links.
    storefront_links: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Discovery analytics — incremented on each public store view.
    storefront_views: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Opt-in: let SuoOps feature this store's products on SuoOps's own social
    # media (Facebook/Instagram) via the automated curated posting job. Off by
    # default — this is public re-publishing of the business's photos/name on
    # a third-party (SuoOps) brand channel, so it's opt-in, not automatic.
    social_promotion_opt_in: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)

    # Precise business location (GPS-captured at storefront setup). Powers the
    # escrow same/different-state window and future delivery pickup point.
    storefront_lat: Mapped[float | None] = mapped_column(nullable=True)
    storefront_lng: Mapped[float | None] = mapped_column(nullable=True)

    # ── Storefront moderation (Trust & Safety) ──
    # Lifecycle of the public store as seen by admins/customers:
    #   active     — normal; store is discoverable & reachable.
    #   suspended  — temporarily hidden (policy warning / under review). Reversible.
    #   delisted   — removed from the marketplace for failing our criteria. Reversible
    #                by an admin but treated as a hard takedown for the customer.
    # Enforced on the public storefront + directory routes.
    store_status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False, index=True
    )
    store_status_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    store_status_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # AdminUser.id that last changed the store status (nullable; no hard FK to keep
    # the admin schema decoupled from the core user table).
    store_status_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # ── Anti-fraud / duplicate-account signals (captured at signup) ──
    signup_ip: Mapped[str | None] = mapped_column(String(45), nullable=True, index=True)
    # Client-supplied device fingerprint (hashed on the client). Used to link
    # multiple accounts created from the same browser/device.
    signup_device_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    signup_user_agent: Mapped[str | None] = mapped_column(String(400), nullable=True)
    # Heuristic 0-100 risk score computed at signup (higher = riskier).
    risk_score: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # List of triggered risk signal codes, e.g. ["ip_velocity", "device_reuse"].
    risk_signals: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # True when the account needs manual Trust & Safety review.
    flagged_for_review: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False, index=True)
    # Count of storefront-messaging attempts to move a deal off-platform (share
    # contact/account or push a direct transfer). Enough of them flags the seller.
    circumvention_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    # Business branding
    logo_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    storefront_cover_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Role-based access control (RBAC) role; defaults to 'user'.
    # Values: 'user', 'staff', 'admin'. Additional roles can be added via migration.
    role: Mapped[str] = mapped_column(String(20), default="user", server_default="user", index=True)

    # Admin-granted PRO feature access (without subscription or invoice packs).
    # When True, user.effective_plan returns PRO for feature gating purposes,
    # but the actual `plan` field and `invoice_balance` are unchanged.
    pro_override: Mapped[bool] = mapped_column(default=False, server_default="false")

    # Currency preference for WhatsApp bot + dashboard display: "NGN" or "USD"
    preferred_currency: Mapped[str] = mapped_column(String(3), default="NGN", server_default="NGN")

    # Attribution: where the user came from (google_ads, instagram, whatsapp_ad,
    # social_media, referral, google_oauth, organic, etc.)
    signup_source: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    # Campaign tags from the signup link (?utm_source=...), cleaned and shortened.
    utm_source: Mapped[str | None] = mapped_column(String(50), nullable=True)
    utm_medium: Mapped[str | None] = mapped_column(String(50), nullable=True)
    utm_campaign: Mapped[str | None] = mapped_column(String(100), nullable=True)
    utm_content: Mapped[str | None] = mapped_column(String(100), nullable=True)
    utm_term: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # Set once the owner finishes the dashboard onboarding steps (synced across devices).
    onboarding_completed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def effective_plan(self) -> SubscriptionPlan:
        """Return the plan used for feature gating.

        If pro_override is True, treat user as PRO regardless of actual plan.
        This does NOT affect invoice_balance or subscription billing.
        """
        if self.pro_override:
            return SubscriptionPlan.PRO
        return self.plan

    @hybrid_property
    def account_verified(self) -> bool:
        """True when the user proved ownership of their email (signup OTP) or WhatsApp number.

        WhatsApp is an encouraged extra channel, not a requirement — use
        ``phone_verified`` when you specifically need a reachable WhatsApp number.
        """
        return bool(self.email) or bool(self.phone_verified)

    @account_verified.inplace.expression
    @classmethod
    def _account_verified_expression(cls) -> ColumnElement[bool]:
        return or_(and_(cls.email.isnot(None), cls.email != ""), cls.phone_verified.is_(True))

    @hybrid_property
    def online_payments_active(self) -> bool:
        """True when the business has opted into online merchant payments.

        New naira invoices use this state at creation, not at settlement.
        """
        return self.online_terms_v1_at is not None and bool(
            (self.paystack_subaccount_active and self.paystack_subaccount_code)
            or (self.flutterwave_subaccount_active and self.flutterwave_subaccount_code)
            or (self.online_payments_opt_in and self.bank_name and self.account_number and self.account_name)
        )

    @online_payments_active.inplace.expression
    @classmethod
    def _online_payments_active_expression(cls) -> ColumnElement[bool]:
        return cls.online_terms_v1_at.isnot(None) & or_(
            and_(cls.paystack_subaccount_active.is_(True), cls.paystack_subaccount_code.isnot(None)),
            and_(cls.flutterwave_subaccount_active.is_(True), cls.flutterwave_subaccount_code.isnot(None)),
            and_(
                cls.online_payments_opt_in.is_(True),
                cls.bank_name.isnot(None), cls.bank_name != "",
                cls.account_number.isnot(None), cls.account_number != "",
                cls.account_name.isnot(None), cls.account_name != "",
            ),
        )

    @property
    def storefront_visible(self) -> bool:
        """True when the public storefront should be discoverable & reachable.

        A store must be opted-in AND not suspended/delisted by Trust & Safety.
        """
        return bool(self.storefront_enabled and self.store_status == "active")

    # Tax and compliance relationships
    merchant_verifications: Mapped[list[MerchantVerification]] = relationship(
        "MerchantVerification",
        back_populates="user",
        order_by="MerchantVerification.id.desc()",
        cascade="all, delete-orphan",
    )
    tax_profile: Mapped[TaxProfile | None] = relationship(
        "TaxProfile",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )  # type: ignore
    vat_returns: Mapped[list[VATReturn]] = relationship(
        "VATReturn",
        back_populates="user",
        cascade="all, delete-orphan",
    )  # type: ignore
    # Invoices issued by this user (as business)
    issued_invoices: Mapped[list[Invoice]] = relationship(
        "Invoice",
        back_populates="issuer",
        foreign_keys="Invoice.issuer_id",
        cascade="all, delete-orphan",
    )  # type: ignore
    # Note: Expenses are now tracked as invoices with invoice_type='expense'
    # The separate Expense table is deprecated but kept for backward compatibility

    # Payment transactions for subscription billing
    payment_transactions: Mapped[list[PaymentTransaction]] = relationship(
        "PaymentTransaction",
        back_populates="user",
        foreign_keys="[PaymentTransaction.user_id]",
        cascade="all, delete-orphan",
    )  # type: ignore

    # OAuth tokens for SSO authentication
    oauth_tokens: Mapped[list[OAuthToken]] = relationship(
        "OAuthToken",
        back_populates="user",
        cascade="all, delete-orphan",
    )  # type: ignore

    # Inventory management relationships
    products: Mapped[list[Product]] = relationship(
        "Product",
        back_populates="user",
        cascade="all, delete-orphan",
    )  # type: ignore

    product_categories: Mapped[list[ProductCategory]] = relationship(
        "ProductCategory",
        back_populates="user",
        cascade="all, delete-orphan",
    )  # type: ignore

    stock_movements: Mapped[list[StockMovement]] = relationship(
        "StockMovement",
        back_populates="user",
        cascade="all, delete-orphan",
    )  # type: ignore

    suppliers: Mapped[list[Supplier]] = relationship(
        "Supplier",
        back_populates="user",
        cascade="all, delete-orphan",
    )  # type: ignore

    purchase_orders: Mapped[list[PurchaseOrder]] = relationship(
        "PurchaseOrder",
        back_populates="user",
        cascade="all, delete-orphan",
    )  # type: ignore

    # Referral system relationships
    referral_code: Mapped[ReferralCode | None] = relationship(
        "ReferralCode",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )  # type: ignore

    referral_rewards: Mapped[list[ReferralReward]] = relationship(
        "ReferralReward",
        back_populates="user",
        cascade="all, delete-orphan",
        foreign_keys="ReferralReward.user_id",
    )  # type: ignore


class MerchantVerification(Base):
    __tablename__ = "merchant_verifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    reference: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(24), default="initializing")
    provider_id: Mapped[str | None] = mapped_column(String(100), unique=True)
    flow_id: Mapped[str] = mapped_column(String(100))
    encrypted_name: Mapped[str] = mapped_column(Text)
    encrypted_url: Mapped[str | None] = mapped_column(Text)
    business_rc: Mapped[str] = mapped_column(String(20))
    business_name: Mapped[str] = mapped_column(String(200))
    payout_fingerprint: Mapped[str] = mapped_column(String(64))
    consent_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    fee_reserved_kobo: Mapped[int] = mapped_column(default=0)
    fee_charged_kobo: Mapped[int] = mapped_column(default=0)
    provider_status: Mapped[str | None] = mapped_column(String(24))
    provider_outcome: Mapped[str | None] = mapped_column(String(32))
    provider_updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    identity_verified_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id"))
    review_reference: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    user: Mapped[User] = relationship("User", back_populates="merchant_verifications")


class WebhookEvent(Base):
    __table_args__ = (UniqueConstraint("provider", "external_id", name="uq_webhookevent_provider_external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(40), index=True)
    external_id: Mapped[str] = mapped_column(String(120))
    signature: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
    )


class UserEmailLog(Base):
    """Tracks lifecycle/drip emails sent to users to prevent duplicates."""

    __tablename__ = "user_email_log"
    __table_args__ = (UniqueConstraint("user_id", "email_type", name="uq_user_email_log_user_type"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    email_type: Mapped[str] = mapped_column(String(60), index=True)
    sent_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
    )


class EmailSuppression(Base):
    """Email addresses suppressed due to a hard bounce or spam complaint.

    Populated from SES/SNS bounce + complaint notifications. The send path
    checks this table and skips suppressed addresses to protect domain
    sending reputation. Keyed by lowercased email (covers both platform
    users and invoice-recipient customers).
    """

    __tablename__ = "email_suppression"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    reason: Mapped[str] = mapped_column(String(40))  # 'bounce' | 'complaint'
    detail: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source: Mapped[str] = mapped_column(String(20), server_default="ses")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
    )


class InvoiceReminderLog(Base):
    """Tracks payment reminders sent per invoice to prevent duplicates.

    Each (invoice_id, reminder_type, channel) combination is unique so
    we never spam the same reminder twice.

    reminder_type values:
      - customer_pre_due      (3 days before due)
      - customer_due_today    (due date)
      - customer_overdue_1d   (1 day past due)
      - customer_overdue_7d   (7 days past due)
      - customer_overdue_14d  (14+ days past due)
      - owner_light           (1-3 days overdue — nudge)
      - owner_action          (4-7 days overdue — action required)
      - owner_urgent          (8-14 days overdue — escalation)
      - owner_critical        (14+ days overdue — final warning)
    """

    __tablename__ = "invoice_reminder_log"
    __table_args__ = (
        UniqueConstraint(
            "invoice_id",
            "reminder_type",
            "channel",
            name="uq_invoice_reminder_type_channel",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(
        ForeignKey("invoice.id", ondelete="CASCADE"),
        index=True,
    )
    reminder_type: Mapped[str] = mapped_column(String(30))
    channel: Mapped[str] = mapped_column(String(20))  # whatsapp, email
    recipient: Mapped[str] = mapped_column(String(255))
    sent_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
    )


class Testimonial(Base):
    """User-submitted testimonial/feedback for the landing page.

    Workflow:
    1. Authenticated user submits via POST /testimonials
    2. Admin approves via PATCH /admin/testimonials/{id}
    3. Approved testimonials shown on public landing page via GET /public/testimonials
    """

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    rating: Mapped[int] = mapped_column(Integer, default=5)  # 1-5 stars
    approved: Mapped[bool] = mapped_column(default=False, index=True)
    featured: Mapped[bool] = mapped_column(default=False, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
    )

    user: Mapped[User] = relationship("User")


class StorefrontRequest(Base):
    """A buyer's order request: pending review, invoiced (then fulfilled) or declined.

    ``tracking_token`` is the buyer's private status link. Fulfilment progress is
    set by the business; payment state comes from the linked invoice.
    """

    __tablename__ = "storefront_request"
    __table_args__ = (
        Index("ix_storefront_request_owner_id", "user_id", "id"),
        Index("ix_storefront_request_owner_status", "user_id", "status"),
        Index(
            "ix_storefront_request_bookings", "user_id", "needed_by",
            postgresql_where=text("duration_minutes IS NOT NULL"),
        ),
        UniqueConstraint("repeat_order_id", "repeat_run_on", name="uq_storefront_request_repeat_run"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    customer_name: Mapped[str] = mapped_column(String(100))
    customer_phone: Mapped[str | None] = mapped_column(String(20))
    customer_email: Mapped[str | None] = mapped_column(String(255))
    delivery_address: Mapped[str | None] = mapped_column(String(200))
    reference_photo: Mapped[str | None] = mapped_column(Text, deferred=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    lines: Mapped[list[dict]] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoice.id", ondelete="SET NULL"))
    fulfilment_method: Mapped[str | None] = mapped_column(String(10))
    needed_by: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Set for slot bookings: how long the booking holds the business's time.
    duration_minutes: Mapped[int | None] = mapped_column(Integer)
    fulfilment_status: Mapped[str | None] = mapped_column(String(20))
    fulfilment_updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    tracking_token: Mapped[str | None] = mapped_column(String(64), unique=True)
    # Deposit orders: ``invoice`` asks for the deposit and ``balance_invoice`` for the rest.
    order_total: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    deposit_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    balance_invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoice.id", ondelete="SET NULL"))
    # One-off reminders: buyer before the needed-by time, buyer about an unpaid
    # invoice, and the seller about a request still waiting for review.
    reminder_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    followup_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    merchant_reminded_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # WhatsApp chat the buyer linked by messaging their tracking code; updates use the free 24-hour window.
    whatsapp_updates_to: Mapped[str | None] = mapped_column(String(20))
    # The invoice the seller reviews and issues: {"amount", "lines"}. A draft costs nothing; the fee is
    # charged when it's issued. Cleared when the request is invoiced, declined or expires.
    draft_invoice: Mapped[dict | None] = mapped_column(JSON)
    # "store": the buyer asked through the storefront; "seller": logged by the business from a DM or call.
    source: Mapped[str] = mapped_column(String(10), default="store", server_default="store")
    notes: Mapped[str | None] = mapped_column(String(500))
    # Delivery jobs collect from ``pickup_address`` and drop off at ``delivery_address``.
    pickup_address: Mapped[str | None] = mapped_column(String(200))
    rider_name: Mapped[str | None] = mapped_column(String(100))
    rider_phone: Mapped[str | None] = mapped_column(String(20), index=True)
    # Capability link for the rider; revocable. Only the latest position is kept.
    rider_token: Mapped[str | None] = mapped_column(String(64), unique=True)
    rider_lat: Mapped[float | None] = mapped_column(Float)
    rider_lng: Mapped[float | None] = mapped_column(Float)
    rider_located_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Appointment reminders for slot bookings; each sent-at is claimed atomically before sending.
    appt_day_before_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    appt_soon_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    appt_seller_alerted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    appt_confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    appt_cancelled_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Seller marked the customer as not turning up; the deposit follows the cancellation policy.
    appt_no_show_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    appt_reschedule_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    rebook_nudge_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    rebook_opt_out: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)

    # Set when a repeat order created this request; one request per repeat per run date.
    repeat_order_id: Mapped[int | None] = mapped_column(
        ForeignKey("repeat_order.id", ondelete="SET NULL"), index=True,
    )
    repeat_run_on: Mapped[dt.date | None] = mapped_column(Date)

    invoice: Mapped[Invoice | None] = relationship("Invoice", foreign_keys=[invoice_id])
    balance_invoice: Mapped[Invoice | None] = relationship("Invoice", foreign_keys=[balance_invoice_id])


class InvoicePayment(Base):
    """A payment the business recorded against a manual invoice, e.g. part of a transfer.

    ``source_hash`` fingerprints a matched bank line so the same transfer cannot be
    recorded twice by one business.
    """

    __tablename__ = "invoice_payment"
    __table_args__ = (
        UniqueConstraint("issuer_id", "source_hash", name="uq_invoice_payment_source"),
        Index("ix_invoice_payment_invoice", "invoice_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoice.id", ondelete="CASCADE"))
    issuer_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    note: Mapped[str | None] = mapped_column(String(200))
    source_hash: Mapped[str | None] = mapped_column(String(64))
    recorded_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CustomerMeasurement(Base):
    """A business's private notes for one buyer, e.g. a tailor's measurements.

    Keyed by the buyer's normalised phone (or email) because ``Customer`` rows
    are shared across businesses.
    """

    __tablename__ = "customer_measurement"
    __table_args__ = (UniqueConstraint("user_id", "contact_key", name="uq_customer_measurement_contact"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    contact_key: Mapped[str] = mapped_column(String(255))
    entries: Mapped[list[dict]] = mapped_column(JSON, default=list)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class StorefrontStockNotification(Base):
    """A "notify me when back in stock" request from a storefront visitor."""

    __tablename__ = "storefront_stock_notification"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)  # store owner
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id"), index=True)
    phone: Mapped[str] = mapped_column(String(20))
    notified: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
    )


class StorefrontReview(Base):
    """A customer review of a storefront, gated to buyers who actually paid."""

    __tablename__ = "storefront_review"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)  # store owner
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customer.id"), nullable=True)
    rating: Mapped[int] = mapped_column(Integer)  # 1-5 stars
    text: Mapped[str | None] = mapped_column(String(500), nullable=True)
    reviewer_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    approved: Mapped[bool] = mapped_column(default=True, server_default="true", nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=func.now(),
    )


class BitnobLiveCheckout(Base):
    __tablename__ = "bitnob_live_checkout"

    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoice.id"), primary_key=True)
    reference: Mapped[str] = mapped_column(String(64), unique=True)
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    estimated_units: Mapped[int | None] = mapped_column(BigInteger)
    conversion: Mapped[dict | None] = mapped_column(JSON)
    bank_transfer: Mapped[dict | None] = mapped_column(JSON)
    surplus_refund: Mapped[dict | None] = mapped_column(JSON)
    address: Mapped[str | None] = mapped_column(String(90), unique=True)
    state: Mapped[str] = mapped_column(String(32))


class BitnobLiveDeposit(Base):
    __tablename__ = "bitnob_live_deposit"

    transaction_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(36), unique=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("bitnob_live_checkout.invoice_id"), index=True)
    tx_hash: Mapped[str] = mapped_column(String(66))
    units: Mapped[int] = mapped_column(BigInteger)


class StorefrontOrderEscrow(Base):
    """Buyer-protection hold for a storefront order (channel='storefront').

    The customer's payment is collected to the SuoOps Paystack balance and HELD.
    The seller is paid out (via Paystack Transfer, minus commission) only when
    the buyer confirms receipt OR the dispute window elapses with no report.
    On a valid non-delivery dispute the buyer is refunded and the seller is not
    paid. One row per storefront order (invoice).

    Window: 12h when customer & business are in the same state, else 3 days.
    """

    __tablename__ = "storefront_order_escrow"
    __table_args__ = (
        # Trust & Safety queue: filter by status, order by id desc (paginated).
        Index("ix_escrow_status_id", "status", "id"),
        # Auto-release worker: scan held orders due for settlement.
        Index("ix_escrow_status_release", "status", "release_due_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # The storefront order this hold belongs to (one-to-one with the invoice).
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoice.id", ondelete="CASCADE"), unique=True, index=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)  # the business

    # pending | held | released | refunded | refund_pending | disputed | canceled
    status: Mapped[str] = mapped_column(String(20), default="held", server_default="held", nullable=False, index=True)

    # ── Release window ──
    same_state: Mapped[bool | None] = mapped_column(nullable=True)
    # When the seller becomes eligible for auto-payout (paid_at + 12h/3d).
    release_due_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    # Earliest time the payout may actually execute (T+1 settlement cadence) — the
    # daily settlement run after this pays the seller. Buyer protection ending or
    # an early confirmation clears the order, but the money still settles next day
    # from settled collections, never same-day float.
    settle_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)

    # ── Amounts (kobo) ──
    gross_kobo: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    fee_kobo: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)  # SuoOps 3%
    payout_kobo: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)  # to seller

    # ── Location snapshots (drive the window + audit; server-derived state) ──
    business_state: Mapped[str | None] = mapped_column(String(80), nullable=True)
    customer_state: Mapped[str | None] = mapped_column(String(80), nullable=True)
    customer_lat: Mapped[float | None] = mapped_column(nullable=True)
    customer_lng: Mapped[float | None] = mapped_column(nullable=True)
    # Stable per-card fingerprint of the funding card (provider signature/token) —
    # used to spot one card funding many orders and to enforce a card blocklist.
    card_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    # ── Lifecycle timestamps ──
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # buyer "received"
    release_approved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refunded_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    disputed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dispute_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # ── Paystack payout / refund tracking ──
    transfer_recipient_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    transfer_reference: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    transfer_not_submitted: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    # Which payout rail the transfer_reference was sent on. A reference is only
    # valid on its own provider. Reconcile there even if the collecting rail
    # changes; only a confirmed failure permits a fresh transfer.
    transfer_provider: Mapped[str | None] = mapped_column(String(20), nullable=True)
    refund_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # The original Paystack charge reference (INVPAY-…) — needed to refund the buyer.
    charge_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Delivery confirmation code shown ONLY to the buyer (never the seller) — an
    # early release requires it, so a hijacked store can't self-confirm delivery.
    confirmation_code: Mapped[str | None] = mapped_column(String(12), nullable=True, index=True)
    # Anti-fraud hold: collusion/anomaly-flagged orders never auto-release; they
    # wait for an admin decision in the disputes queue.
    held_for_review: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    review_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)

    # ── Seller-side delivery proof (defends against false "not delivered" claims) ──
    seller_marked_delivered_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_proof_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    delivery_proof_url: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # ── Seller-side DISPATCH proof (recorded at send-out, before delivery) ──
    # Symmetric to buyer protection: the seller logs when they sent the package,
    # the courier/waybill tracking code, and a photo of the packaged item. This
    # is an auditable handoff step (dispatch → delivery → release) and lets the
    # buyer see their order is on the way.
    seller_dispatched_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dispatch_tracking: Mapped[str | None] = mapped_column(String(120), nullable=True)
    dispatch_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    dispatch_proof_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Courier/company name (e.g. "GIG Logistics") and the seller's expected
    # delivery date, both shown to the buyer so they know who's bringing the
    # order and roughly when to expect it.
    dispatch_carrier: Mapped[str | None] = mapped_column(String(80), nullable=True)
    dispatch_eta: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    # ── Shipbubble courier booking (buyer-pays-delivery, feature-flagged) ──
    # Delivery fee the buyer paid (kobo) — retained by SuoOps to fund the courier;
    # NOT part of gross/payout (the seller is never paid the shipping fee). The
    # request_token + courier + service_code are captured at checkout so the
    # shipment can be booked when packed; the order id + tracking url come back
    # from the booking (and correlate incoming courier webhooks).
    delivery_fee_kobo: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    delivery_courier: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # "pickup" (rider collects from the seller) or "dropoff" (seller takes it to a
    # station) + the station details when it's a dropoff, shown to the seller.
    delivery_service_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    delivery_dropoff_station: Mapped[str | None] = mapped_column(String(300), nullable=True)
    delivery_request_token: Mapped[str | None] = mapped_column(String(200), nullable=True)
    delivery_courier_id: Mapped[str | None] = mapped_column(String(60), nullable=True)
    delivery_service_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    shipbubble_order_id: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)
    shipbubble_tracking_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # When the courier shipment was booked, and when the courier reported the
    # parcel DELIVERED (from the Shipbubble webhook). For courier orders, payout
    # is gated on delivery + a post-delivery inspection window, not on the flat
    # payment-time window.
    delivery_booked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    courier_delivered_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Latest normalized courier status from the Shipbubble webhook, shown to the
    # buyer ("booked" → "pickup_enroute" → "picked_up" → "in_transit" →
    # "out_for_delivery" → "delivered", plus "cancelled"/"returned").
    delivery_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    delivery_status_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Whether this order ships. False for service/digital orders (no delivery
    # address, no courier, no dispatch/delivery proof) — buyer protection is by
    # confirmation + the fast auto-release window instead of a delivery cycle.
    requires_delivery: Mapped[bool] = mapped_column(default=True, server_default="true", nullable=False)

    @property
    def effective_delivery_status(self) -> str | None:
        if self.delivery_status:
            return self.delivery_status
        if self.shipbubble_order_id:
            return "booked"
        # Older dispatch requests set a timestamp even when booking was unconfirmed.
        if (self.delivery_courier_id or self.delivery_courier) and self.seller_dispatched_at:
            return "booking_unknown"
        return None

    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), onupdate=utcnow, nullable=True)


class BuyerReputation(Base):
    """Global (cross-business) reputation for a storefront buyer, keyed by phone.

    Deters buyers who receive goods then falsely claim non-delivery: every
    dispute is counted, and disputes an admin rules against the buyer (releases
    to the seller) are counted as ``false_disputes``. A buyer over the abuse
    threshold is flagged so their future reports get extra scrutiny.
    """

    __tablename__ = "buyer_reputation"

    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    disputes: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    false_disputes: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # When the most recent false dispute was recorded — drives flag decay so an
    # honest buyer isn't punished forever for old losses.
    last_false_dispute_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    flagged: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), onupdate=utcnow, nullable=True)


class BlockedCard(Base):
    """A funding card blocked from placing storefront orders for a period.

    Keyed by a stable per-card fingerprint (provider signature/token). Orders
    paid with a blocked card are held for admin review instead of auto-releasing
    — mitigates card-fraud laundering (pay with a stolen card, then charge back).
    """

    __tablename__ = "blocked_card"

    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    provider: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    blocked_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())


class OrderMessage(Base):
    """An order-scoped message between a storefront buyer and seller.

    Exists only for a real order (tied to its escrow) and only while the order is
    live (held). Every message is scanned before delivery: leak vectors
    (phone/account/email/links + the buyer-only delivery code) are masked into
    ``body_redacted`` (what the other party sees), the exact text is kept in
    ``body_raw`` for dispute evidence (admin-only), and clear off-platform pushes
    are ``blocked`` (stored, never delivered). ``flag_reasons`` feeds seller trust.
    """

    __tablename__ = "order_message"

    id: Mapped[int] = mapped_column(primary_key=True)
    escrow_id: Mapped[int] = mapped_column(
        ForeignKey("storefront_order_escrow.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # "buyer" | "seller" | "system".
    sender_role: Mapped[str] = mapped_column(String(10), nullable=False)
    # The seller's user id when sender_role == "seller"; None for buyer/system.
    sender_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"), nullable=True, index=True)
    body_raw: Mapped[str] = mapped_column(Text, nullable=False)  # admin-only
    body_redacted: Mapped[str] = mapped_column(Text, nullable=False)  # delivered
    flagged: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False, index=True)
    flag_reasons: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Blocked messages are stored for audit but NEVER delivered to the recipient.
    blocked: Mapped[bool] = mapped_column(default=False, server_default="false", nullable=False)
    read_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), index=True
    )


class AuditLog(Base):
    """Durable, queryable audit trail.

    Persisted to Postgres so security/compliance events survive redeploys — the
    file log (``storage/audit.log``) lives on ephemeral disk and is wiped on each
    deploy. Each row also stores ``entry_hash = sha256(prev_hash + event)`` so
    deleting or editing any row breaks the chain: cheap tamper-evidence with no
    extra infrastructure. ``user_id`` is a plain int (not a FK) so the trail
    persists even if the user is later deleted.
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), index=True
    )
    action: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="success", server_default="success", nullable=False)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entry_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)


class SocialPost(Base):
    """A single auto-generated social media post promoting one storefront
    product on one platform (facebook/instagram) — created by the daily
    social-marketing Celery job. One row per (product, platform) attempt, so
    one platform failing doesn't block or hide the other's result, and each
    platform's click-through is tracked independently via its own UTM link.
    """

    __tablename__ = "social_posts"
    __table_args__ = (
        # Rotation/fairness queries: "when did this seller last get featured".
        Index("ix_social_posts_user_created", "user_id", "created_at"),
        # "Don't re-feature this exact product too soon" queries.
        Index("ix_social_posts_product_created", "product_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)  # the seller
    platform: Mapped[str] = mapped_column(String(20), index=True)  # "facebook" | "instagram"
    status: Mapped[str] = mapped_column(String(20), default="posted", server_default="posted")  # posted | failed
    caption: Mapped[str] = mapped_column(Text)
    image_url: Mapped[str] = mapped_column(String(500))
    # The UTM-tagged storefront link included in the caption, for attribution.
    utm_link: Mapped[str] = mapped_column(String(600))
    # Platform's own id for the published post/media — needed to later pull
    # engagement metrics (likes/reach) via the Graph API, if that's added.
    external_post_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), index=True
    )

    product: Mapped[Product] = relationship("Product")  # type: ignore
    user: Mapped[User] = relationship("User")  # type: ignore


# Registers the wallet ledger, integrity alerts and their flush listener with every model import.
from app.models import (  # noqa: E402,F401
    group_order_models,
    integrity_models,
    job_models,
    ops_models,
    repeat_models,
    stay_models,
    ticket_models,
)
