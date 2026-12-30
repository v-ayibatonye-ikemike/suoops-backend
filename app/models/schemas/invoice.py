"""Invoice-related schemas."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from .utils import format_amount

T = TypeVar("T")


class InvoiceLineIn(BaseModel):
    description: str
    quantity: int = Field(default=1, ge=1, description="Quantity must be at least 1")
    unit_price: Decimal = Field(..., gt=0, description="Unit price must be greater than 0")
    product_id: int | None = None  # Link to inventory product for automatic stock tracking


class InvoiceCreate(BaseModel):
    # Common fields for both revenue and expense invoices
    amount: Decimal = Field(..., gt=0, description="Amount must be greater than 0")
    currency: Literal["NGN", "USD"] = "NGN"
    due_date: dt.datetime | None = None
    lines: list[InvoiceLineIn] | None = None
    discount_amount: Decimal | None = Field(default=None, ge=0)

    # Invoice type
    invoice_type: Literal["revenue", "expense"] = "revenue"
    storefront_request_id: int | None = Field(default=None, gt=0)
    # With storefront_request_id: ask for a deposit first, or invoice the remaining balance.
    deposit_amount: Decimal | None = Field(default=None, gt=0)
    request_balance: bool = False

    # Revenue invoice fields (when invoice_type="revenue")
    customer_name: str | None = None
    customer_phone: str | None = None
    customer_email: str | None = None

    # Expense invoice fields (when invoice_type="expense")
    vendor_name: str | None = None
    category: str | None = None  # rent, utilities, supplies, etc.
    merchant: str | None = None
    description: str | None = None
    notes: str | None = None

    @field_validator("customer_phone")
    @classmethod
    def _normalize_customer_phone(cls, phone: str | None) -> str | None:
        if phone is None or not phone.strip():
            return None
        from app.bot.whatsapp_client import WhatsAppClient

        normalized = WhatsAppClient._clean_recipient(phone)
        if normalized is None:
            raise ValueError("Enter a valid WhatsApp phone number, including its country code.")
        return f"+{normalized}"

    @model_validator(mode="after")
    def _validate_amounts(self) -> InvoiceCreate:
        # Storefront request invoices are sent to the contact on the request, filled in by the server.
        if self.storefront_request_id is not None and self.invoice_type != "revenue":
            raise ValueError("An invoice request requires a sales invoice.")
        if (self.deposit_amount is not None or self.request_balance) and self.storefront_request_id is None:
            raise ValueError("Deposits and balance invoices apply to storefront order requests.")
        if self.deposit_amount is not None and self.request_balance:
            raise ValueError("Send either a deposit invoice or a balance invoice.")
        if self.invoice_type == "revenue" and self.currency != "NGN":
            raise ValueError("Enter invoice prices in naira. Customers choose how to pay at checkout.")
        # A discount can never exceed the amount (that would make the payable
        # total negative). amount>0 and discount>=0 are enforced by Field above.
        if self.discount_amount is not None and self.discount_amount > self.amount:
            raise ValueError("Discount cannot exceed the invoice amount")
        return self


class QuickSaleLine(InvoiceLineIn):
    description: str = Field(min_length=1, max_length=200)
    unit_price: Decimal = Field(gt=0, decimal_places=2, max_digits=15)
    product_id: int | None = Field(default=None, gt=0)


class QuickSaleCreate(BaseModel):
    """A walk-in / in-person sale: no customer required, paid immediately.

    Captures the in-person-equivalent of a POS transaction — amount, what was
    sold, and how it was collected (cash/transfer/card) — without the
    customer-billing fields a normal invoice needs. The sale is recorded and
    marked paid in a single call.
    """

    amount: Decimal = Field(..., gt=0, decimal_places=2, max_digits=15)
    operation_id: UUID | None = None
    lines: list[QuickSaleLine] | None = Field(default=None, min_length=1, max_length=100)
    currency: Literal["NGN", "USD"] = "NGN"
    description: str | None = Field(default=None, max_length=200)
    payment_method: Literal["cash", "transfer", "card", "other"] = "cash"
    # Optional — most walk-in sales have no named customer. When provided, the
    # sale is still recorded and marked paid immediately; this only helps the
    # business recognise the entry later (e.g. a regular customer paying cash).
    customer_name: str | None = None

    @model_validator(mode="after")
    def _validate_line_total(self) -> QuickSaleCreate:
        if self.lines is not None:
            total = sum((line.unit_price * line.quantity for line in self.lines), Decimal(0))
            if total != self.amount:
                raise ValueError("Sale amount must equal the total of its items")
        return self


class CustomerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    phone: str | None = None
    email: str | None = None


class InvoiceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    online_fee_kobo: int | None = None
    # "online" = customer pays via checkout (fee charged on payment or cancel);
    # "manual" = bank transfer/cash, fee charged at issue. Derived from online_fee_kobo.
    payment_mode: Literal["online", "manual"] = "manual"
    display_number: str | None = None
    payment_reference: str | None = None
    amount_paid: Decimal | None = None
    balance_due: Decimal | None = None

    invoice_id: str
    amount: Decimal
    currency: str = "NGN"
    status: str
    payment_review_status: Literal["pending", "approved", "rejected"] | None = None
    payment_review_reason: str | None = None
    payment_review_note: str | None = None
    payment_reviewed_at: dt.datetime | None = None
    delivery_status: (
        dict[str, Literal["accepted", "failed", "not_requested", "awaiting_reply", "queued", "not_confirmed"]] | None
    ) = None
    pdf_url: str | None
    receipt_pdf_url: str | None = None
    paid_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    due_date: dt.datetime | None = None

    # Unified invoice/expense fields
    invoice_type: str = "revenue"
    category: str | None = None
    vendor_name: str | None = None
    merchant: str | None = None
    verified: bool | None = None
    notes: str | None = None
    # Origin channel (storefront, whatsapp, dashboard…) so the UI can adapt —
    # e.g. a storefront order hides the due date and payment-link fields.
    channel: str | None = None
    # How the sale was collected (cash/transfer/card/other) — set for
    # quick-sale (walk-in) invoices.
    payment_method: str | None = None

    # Creator tracking for team scenarios
    created_by_user_id: int | None = None
    created_by_name: str | None = None

    # Customer info for display/search
    customer_name: str | None = None

    # Status updater tracking (who marked as paid/cancelled)
    status_updated_by_user_id: int | None = None
    status_updated_by_name: str | None = None
    status_updated_at: dt.datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def populate_user_names(cls, data: Any) -> Any:
        """Extract user names/customer info and refresh short-lived S3 URLs."""
        from app.storage.s3_client import s3_client

        if not hasattr(data, "created_by"):
            # Already a mapping (e.g. a Redis-cached dict) — the stored presigned
            # pdf/receipt URLs may be expired, so re-sign them in place.
            if isinstance(data, dict):
                for _f in ("pdf_url", "receipt_pdf_url"):
                    if data.get(_f):
                        data[_f] = s3_client.refresh_presigned_url(data[_f])
            return data

        result = {
            k: getattr(data, k, None)
            for k in cls.model_fields.keys()
            if k not in {
                "created_by_name", "status_updated_by_name", "customer_name", "checkout_closed", "pdf_share_available",
                "payment_mode", "cancel_block_reason",
            }
        }

        # Populate created_by_name
        if hasattr(data, "created_by") and data.created_by is not None:
            result["created_by_name"] = data.created_by.name

        # Populate status_updated_by_name
        if hasattr(data, "status_updated_by") and data.status_updated_by is not None:
            result["status_updated_by_name"] = data.status_updated_by.name

        # Populate customer_name from relationship
        if hasattr(data, "customer") and data.customer is not None:
            result["customer_name"] = data.customer.name

        # Stored presigned S3 URLs expire (~1h). Re-sign from the object key so
        # the dashboard's invoice PDF / receipt links don't 'AccessDenied /
        # Request has expired' for invoices older than the presign TTL.
        for _f in ("pdf_url", "receipt_pdf_url"):
            if result.get(_f):
                result[_f] = s3_client.refresh_presigned_url(result[_f])

        return result

    @model_validator(mode="after")
    def derive_payment_mode(self):
        self.payment_mode = "online" if self.online_fee_kobo is not None else "manual"
        return self


class InvoiceLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    description: str
    quantity: int
    unit_price: Decimal


class InvoiceOutDetailed(InvoiceOut):
    storefront_delivery_address: str | None = None
    storefront_photo: str | None = None
    model_config = ConfigDict(from_attributes=True)
    checkout_closed: bool = False
    pdf_share_available: bool = False
    # Why the merchant can't cancel right now (None = cancellable or not applicable):
    # "payment_detected" | "held_for_review" | "checkout_in_progress" | "crypto_checkout".
    cancel_block_reason: str | None = None

    discount_amount: Decimal | None = None
    customer: CustomerOut | None = None
    lines: list[InvoiceLineOut] = Field(default_factory=list)


class InvoiceStatusUpdate(BaseModel):
    # Added "refunded" to support post-payment refund handling
    status: Literal["pending", "awaiting_confirmation", "paid", "cancelled", "refunded"]


class InvoiceLinePublicOut(BaseModel):
    """Minimal line-item data for the public payment page."""

    model_config = ConfigDict(from_attributes=True)
    description: str
    quantity: int
    unit_price: Decimal

    @field_serializer("unit_price")
    def _serialize_unit_price(self, value: Decimal) -> str:
        return format_amount(value) or "0"


class InvoicePublicOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    display_number: str | None = None
    payment_reference: str | None = None
    amount_paid: Decimal | None = None
    balance_due: Decimal | None = None
    cards_available: bool = False

    invoice_id: str
    amount: Decimal
    currency: str = "NGN"
    status: str
    due_date: dt.datetime | None = None
    created_at: dt.datetime | None = None
    customer_name: str | None = None
    business_name: str | None = None
    business_logo_url: str | None = None
    bank_name: str | None = None
    account_number: str | None = None
    account_name: str | None = None
    paid_at: dt.datetime | None = None
    # suoops | business | under_review; None until paid. See services/payment_provenance.
    payment_confirmation: str | None = None
    # Buyer's order status link when the invoice came from a storefront request.
    tracking_url: str | None = None
    has_tickets: bool = False
    # True when the issuer has an active Paystack subaccount (can be paid online).
    online_payments_enabled: bool = False
    usdt_checkout_available: bool = False
    crypto_assets: list[str] = Field(default_factory=list)
    crypto_reserved_asset: str | None = None
    usd_estimate: str | None = None
    usdt_checkout_reserved: bool = False
    international_cards_available: bool = False
    usd_ngn_checkout_available: bool = False
    merchant_verified: bool = False
    merchant_tier: Literal["basic", "identity", "business"] = "basic"
    # True for storefront orders that must be paid online (bank transfer hidden).
    online_only: bool = False
    # Present only once the invoice is paid, so customers can download it.
    pdf_url: str | None = None
    receipt_pdf_url: str | None = None
    lines: list[InvoiceLinePublicOut] = []

    # NOTE: account_number is intentionally NOT masked here — this is the payee's
    # receiving account shown to the customer as bank-transfer instructions; they
    # need the FULL number to pay. (Masking it broke transfers: customers copied
    # "810****548".)

    @field_serializer("amount")
    def _serialize_amount(self, value: Decimal) -> str:
        return format_amount(value) or "0"

    @field_serializer("amount_paid", "balance_due")
    def _serialize_paid(self, value: Decimal | None) -> str | None:
        return None if value is None else format_amount(value) or "0"


class InvoiceVerificationItem(BaseModel):
    """A single line on a verified invoice (what was bought)."""

    description: str
    quantity: int = 1


class InvoiceVerificationOut(BaseModel):
    """Public invoice verification response (for QR code scanning)."""

    invoice_id: str
    status: str
    amount: Decimal
    customer_name: str  # Masked for privacy
    business_name: str
    verification_code: str = ""  # Unique, non-guessable authenticity stamp
    items: list[InvoiceVerificationItem] = []
    # Fulfilment (storefront orders only): whether the seller has rendered the
    # service / delivered the goods, and where it is in buyer protection.
    fulfilment_status: str | None = None  # e.g. delivered | rendered | confirmed | released
    fulfilment_label: str | None = None  # human-readable
    created_at: dt.datetime
    verified_at: dt.datetime
    # The document is genuine; payment_confirmation says who confirmed payment.
    authentic: bool = True
    payment_confirmation: str | None = None
    payment_confirmation_label: str | None = None

    @field_serializer("amount")
    def _serialize_amount(self, value: Decimal) -> str:
        return format_amount(value) or "0"


class InvoiceQuotaOut(BaseModel):
    """Invoice quota information for the authenticated user.

    The owner wallet covers transaction fees. Legacy counts are approximate.
    """

    wallet_balance_kobo: int | None = None
    online_invoice_billing: bool = False
    paid_this_month: int = Field(default=0, ge=0)
    invoice_balance: int = Field(description="Legacy estimate at the minimum fee")
    total_invoices: int = Field(
        default=0, description="Total revenue invoices the user has created (drives onboarding activation)"
    )
    current_plan: str = Field(description="Current subscription plan code")
    can_create: bool = Field(description="Whether user has invoice balance to create invoices")
    pack_price: int = Field(default=2500, description="Price for an invoice pack in Naira")
    pack_size: int = Field(default=100, description="Number of invoices per pack")
    purchase_url: str | None = Field(default=None, description="URL to purchase more invoice packs")


class ReceiptUploadOut(BaseModel):
    """Response after successfully uploading an expense receipt."""

    receipt_url: str = Field(description="S3 URL of the uploaded receipt")
    filename: str = Field(description="Original filename of the uploaded receipt")


class InvoicePackPurchaseInitOut(BaseModel):
    """Response after initializing invoice pack purchase payment."""

    authorization_url: str = Field(description="Paystack checkout URL for payment")
    reference: str = Field(description="Payment reference for tracking")
    amount: int = Field(description="Total amount in Naira")
    invoices_to_add: int = Field(default=0, description="Legacy: invoices added (0 under wallet model)")
    wallet_credit_naira: int = Field(default=0, description="Amount credited to the prepaid wallet")


class PaginatedResponse(BaseModel, Generic[T]):
    """Generic paginated API response."""

    items: list[T]
    total: int = Field(description="Total number of matching records")
    skip: int = Field(description="Number of records skipped")
    limit: int = Field(description="Maximum records returned per page")
    has_more: bool = Field(description="Whether more records exist beyond this page")
    # Optional per-status counts (used by the invoice list filter chips). None on
    # endpoints that don't compute them.
    status_counts: dict[str, int] | None = Field(
        default=None, description="Counts per status across all matching records"
    )
