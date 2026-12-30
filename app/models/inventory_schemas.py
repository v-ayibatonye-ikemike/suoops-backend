"""
Pydantic schemas for Inventory API.

Following the same patterns as schemas.py for consistency.
"""

from __future__ import annotations

import datetime as dt
import secrets
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

# ============================================================================
# Product Category Schemas
# ============================================================================


class ProductCategoryCreate(BaseModel):
    """Schema for creating a product category."""

    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = None
    color: str | None = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")  # Hex color
    # Optional packaging fee (₦) added once to a storefront order containing any
    # product in this category. None/0 = no packaging.
    pack_price: Decimal | None = Field(None, ge=0)


class ProductCategoryUpdate(BaseModel):
    """Schema for updating a product category."""

    name: str | None = Field(None, min_length=1, max_length=100)
    description: str | None = None
    color: str | None = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    is_active: bool | None = None
    pack_price: Decimal | None = Field(None, ge=0)


class ProductCategoryOut(BaseModel):
    """Schema for category API response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: str | None = None
    color: str | None = None
    is_active: bool = True
    pack_price: Decimal | None = None
    product_count: int = 0  # Computed field


# ============================================================================
# Product Schemas
# ============================================================================

_HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"
STAY_FIELDS = (
    "units_available", "weekend_price", "min_nights", "max_nights", "max_guests", "check_in_time",
    "check_out_time", "caution_fee", "cleaning_fee", "house_rules", "stay_address", "stay_directions",
)


class StayFieldsIn(BaseModel):
    """Fields for a rentable unit (``fulfilment_type="stay"``); ignored for other products.

    ``selling_price`` is the nightly rate; ``weekend_price`` replaces it on Friday and
    Saturday nights. ``stay_address`` and ``stay_directions`` are private: they are only
    sent to a guest once the booking is paid.
    """

    units_available: int | None = Field(None, ge=1, le=500)
    weekend_price: Decimal | None = Field(None, gt=0)
    min_nights: int | None = Field(None, ge=1, le=365)
    max_nights: int | None = Field(None, ge=1, le=365)
    max_guests: int | None = Field(None, ge=1, le=100)
    check_in_time: str | None = Field(None, pattern=_HHMM)
    check_out_time: str | None = Field(None, pattern=_HHMM)
    caution_fee: Decimal | None = Field(None, ge=0)
    cleaning_fee: Decimal | None = Field(None, ge=0)
    house_rules: str | None = Field(None, max_length=4000)
    stay_address: str | None = Field(None, max_length=300)
    stay_directions: str | None = Field(None, max_length=4000)

    @model_validator(mode="after")
    def _nights_range(self):
        if self.min_nights and self.max_nights and self.max_nights < self.min_nights:
            raise ValueError("Maximum nights can't be less than minimum nights.")
        return self


# ============================================================================
# Item options and checkout questions
# ============================================================================

_OPTION_ID = r"^[A-Za-z0-9_-]{1,16}$"
OPTION_FIELDS = ("option_groups", "checkout_questions", "deposit_percent", "allow_repeat")


def _new_option_id() -> str:
    return secrets.token_hex(4)


class OptionChoiceIn(BaseModel):
    """One choice in an option group, e.g. "8 inch" adding ₦5,000."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(None, pattern=_OPTION_ID)
    name: str = Field(..., min_length=1, max_length=60)
    price: Decimal = Field(Decimal("0"), ge=0, le=10_000_000, decimal_places=2)

    @field_serializer("price")
    def _price_str(self, value: Decimal) -> str:
        return str(value)


class OptionGroupIn(BaseModel):
    """A set of choices like Size or Flavour. ``single`` = pick one, ``multi`` = pick several."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(None, pattern=_OPTION_ID)
    name: str = Field(..., min_length=1, max_length=40)
    type: Literal["single", "multi"] = "single"
    required: bool = False
    min: int | None = Field(None, ge=0, le=30)
    max: int | None = Field(None, ge=1, le=30)
    choices: list[OptionChoiceIn] = Field(..., min_length=1, max_length=30)

    @model_validator(mode="after")
    def _check(self):
        if self.type == "single":
            self.min = self.max = None
        else:
            if self.max is not None and self.max > len(self.choices):
                self.max = len(self.choices)
            if self.min is not None and self.max is not None and self.min > self.max:
                raise ValueError(f"{self.name}: minimum picks can't be more than maximum picks.")
            if self.min is not None and self.min > len(self.choices):
                raise ValueError(f"{self.name}: minimum picks can't be more than the number of choices.")
        names = [c.name.strip().lower() for c in self.choices]
        if len(set(names)) != len(names):
            raise ValueError(f"{self.name}: each choice needs a different name.")
        seen: set[str] = set()
        for choice in self.choices:
            while not choice.id or choice.id in seen:
                choice.id = _new_option_id()
            seen.add(choice.id)
        return self


class CheckoutQuestionIn(BaseModel):
    """Something the buyer fills in at checkout, e.g. "Inscription on cake"."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(None, pattern=_OPTION_ID)
    label: str = Field(..., min_length=1, max_length=80)
    type: Literal["text", "date", "choice", "photo"] = "text"
    required: bool = False
    # Answers for ``choice`` questions, e.g. ["Pickup", "Delivery"]; ignored for other types.
    choices: list[str] | None = Field(None, max_length=20)

    @model_validator(mode="after")
    def _check_choices(self):
        if self.type != "choice":
            self.choices = None
            return self
        cleaned = [" ".join(c.split())[:60] for c in self.choices or [] if c and c.strip()]
        if len(cleaned) < 2:
            raise ValueError(f"{self.label}: add at least 2 answers to choose from.")
        if len({c.lower() for c in cleaned}) != len(cleaned):
            raise ValueError(f"{self.label}: each answer needs to be different.")
        self.choices = cleaned
        return self


class ItemOptionsIn(BaseModel):
    """Options, questions, deposit suggestion and repeat setting for an item; all optional."""

    option_groups: list[OptionGroupIn] | None = Field(None, max_length=10)
    checkout_questions: list[CheckoutQuestionIn] | None = Field(None, max_length=10)
    # Suggested deposit for manual requests (10-90%), e.g. 60 for cakes.
    deposit_percent: int | None = Field(None, ge=10, le=90)

    @model_validator(mode="after")
    def _ids(self):
        seen: set[str] = set()
        for group in self.option_groups or []:
            while not group.id or group.id in seen:
                group.id = _new_option_id()
            seen.add(group.id)
        if len({g.name.strip().lower() for g in self.option_groups or []}) != len(self.option_groups or []):
            raise ValueError("Each option needs a different name.")
        photos = 0
        for question in self.checkout_questions or []:
            while not question.id or question.id in seen:
                question.id = _new_option_id()
            seen.add(question.id)
            photos += question.type == "photo"
        if photos > 1:
            raise ValueError("Ask for at most one photo per item.")
        if self.option_groups == []:
            self.option_groups = None
        if self.checkout_questions == []:
            self.checkout_questions = None
        return self


class ProductCreate(ItemOptionsIn, StayFieldsIn):
    """Schema for creating a product."""

    # Optional — auto-generated from the name when blank, so non-technical users
    # (freelancers, services, marketers, etc.) never have to think about a "SKU".
    sku: str | None = Field(None, max_length=50)
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = None
    barcode: str | None = Field(None, max_length=50)
    category_id: int | None = None

    # Pricing
    cost_price: Decimal | None = Field(None, ge=0)
    selling_price: Decimal = Field(..., ge=0)

    # Stock
    quantity_in_stock: int = Field(default=0, ge=0)
    reorder_level: int = Field(default=10, ge=0)
    reorder_quantity: int = Field(default=20, ge=1)
    unit: str = Field(default="pcs", max_length=20)

    # Flags
    track_stock: bool = True
    # Fulfilment: physical items are delivered; service/digital are not.
    fulfilment_type: Literal["physical", "service", "digital", "stay"] = "physical"
    # Bookable services: minutes one booking takes (defaults to 60).
    duration_minutes: int | None = Field(None, ge=15, le=720)
    # Bookable services: remind the customer to rebook this many weeks later (None = off).
    rebook_after_weeks: int | None = Field(None, ge=1, le=52)

    # Media
    image_url: str | None = None
    storefront_featured: bool = False
    storefront_discount_percent: int = 0
    storefront_bundle_label: str | None = None
    # Buyers may choose to repeat this order weekly, every 2 weeks or monthly.
    allow_repeat: bool = False


class ProductUpdate(ItemOptionsIn, StayFieldsIn):
    """Schema for updating a product."""

    sku: str | None = Field(None, min_length=1, max_length=50)
    name: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = None
    barcode: str | None = Field(None, max_length=50)
    category_id: int | None = None

    cost_price: Decimal | None = Field(None, ge=0)
    selling_price: Decimal | None = Field(None, ge=0)

    # Direct quantity edits apply to services/digital only (physical stock is
    # adjusted via stock movements to keep an audit trail).
    quantity_in_stock: int | None = Field(None, ge=0)
    reorder_level: int | None = Field(None, ge=0)
    reorder_quantity: int | None = Field(None, ge=1)
    unit: str | None = Field(None, max_length=20)

    track_stock: bool | None = None
    is_active: bool | None = None
    fulfilment_type: Literal["physical", "service", "digital", "stay"] | None = None
    duration_minutes: int | None = Field(None, ge=15, le=720)
    # Bookable services: remind the customer to rebook this many weeks later (None = off).
    rebook_after_weeks: int | None = Field(None, ge=1, le=52)
    image_url: str | None = None
    # Opt out of the storefront-wide social promotion opt-in for this one item.
    exclude_from_social: bool | None = None
    allow_repeat: bool | None = None


class ProductOut(BaseModel):
    """Schema for product API response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    sku: str
    name: str
    description: str | None = None
    barcode: str | None = None

    category_id: int | None = None
    category_name: str | None = None  # Populated from relationship

    cost_price: Decimal | None = None
    selling_price: Decimal

    quantity_in_stock: int = 0
    reorder_level: int = 10
    reorder_quantity: int = 20
    unit: str = "pcs"

    is_active: bool = True
    track_stock: bool = True
    fulfilment_type: str = "physical"
    duration_minutes: int | None = None
    rebook_after_weeks: int | None = None
    exclude_from_social: bool = False
    # Stay units only (fulfilment_type "stay"); None otherwise.
    units_available: int | None = None
    weekend_price: Decimal | None = None
    min_nights: int | None = None
    max_nights: int | None = None
    max_guests: int | None = None
    check_in_time: str | None = None
    check_out_time: str | None = None
    caution_fee: Decimal | None = None
    cleaning_fee: Decimal | None = None
    house_rules: str | None = None
    stay_address: str | None = None
    stay_directions: str | None = None
    # Item options (see ItemOptionsIn); None for plain items.
    option_groups: list[dict] | None = None
    checkout_questions: list[dict] | None = None
    deposit_percent: int | None = None
    allow_repeat: bool = False

    image_url: str | None = None

    # Computed fields
    is_low_stock: bool = False
    is_out_of_stock: bool = False
    stock_value: Decimal | None = None
    profit_margin: Decimal | None = None

    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None


class ProductListOut(BaseModel):
    """Schema for paginated product list."""

    products: list[ProductOut]
    total: int
    page: int
    page_size: int
    total_pages: int


# ============================================================================
# Stock Movement Schemas
# ============================================================================

StockMovementTypeEnum = Literal["purchase", "sale", "adjustment", "return_in", "return_out", "transfer", "opening"]


class StockAdjustmentCreate(BaseModel):
    """Schema for manual stock adjustment."""

    product_id: int
    quantity: int  # Positive to add, negative to remove
    movement_type: StockMovementTypeEnum = "adjustment"
    reason: str | None = None
    notes: str | None = None
    unit_cost: Decimal | None = Field(None, ge=0)

    @field_validator("quantity")
    @classmethod
    def quantity_not_zero(cls, v: int) -> int:
        if v == 0:
            raise ValueError("Quantity cannot be zero")
        return v

    @field_validator("movement_type")
    @classmethod
    def no_manual_sales(cls, v: str) -> str:
        # Sales leave stock only through a paid invoice, so every sale carries the invoice fee.
        if v == "sale":
            raise ValueError("Sales reduce stock when their invoice is paid. Create an invoice or record a quick sale.")
        return v


class StockMovementOut(BaseModel):
    """Schema for stock movement API response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    product_name: str | None = None  # Populated from relationship
    product_sku: str | None = None

    movement_type: str
    quantity: int
    quantity_before: int
    quantity_after: int

    unit_cost: Decimal | None = None
    total_cost: Decimal | None = None

    reference_type: str | None = None
    reference_id: str | None = None

    reason: str | None = None
    notes: str | None = None

    created_at: dt.datetime
    created_by: str | None = None


class StockMovementListOut(BaseModel):
    """Schema for paginated stock movement list."""

    movements: list[StockMovementOut]
    total: int
    page: int
    page_size: int


# ============================================================================
# Supplier Schemas
# ============================================================================


class SupplierCreate(BaseModel):
    """Schema for creating a supplier."""

    name: str = Field(..., min_length=1, max_length=200)
    contact_name: str | None = Field(None, max_length=100)
    email: str | None = Field(None, max_length=255)
    phone: str | None = Field(None, max_length=32)
    address: str | None = None
    notes: str | None = None


class SupplierUpdate(BaseModel):
    """Schema for updating a supplier."""

    name: str | None = Field(None, min_length=1, max_length=200)
    contact_name: str | None = Field(None, max_length=100)
    email: str | None = Field(None, max_length=255)
    phone: str | None = Field(None, max_length=32)
    address: str | None = None
    notes: str | None = None
    is_active: bool | None = None


class SupplierOut(BaseModel):
    """Schema for supplier API response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    contact_name: str | None = None
    email: str | None = None
    phone: str | None = None
    address: str | None = None
    notes: str | None = None
    is_active: bool = True
    created_at: dt.datetime | None = None


# ============================================================================
# Inventory Analytics Schemas
# ============================================================================


class InventorySummary(BaseModel):
    """Summary stats for inventory dashboard."""

    total_products: int = 0
    active_products: int = 0
    low_stock_count: int = 0
    out_of_stock_count: int = 0
    total_stock_value: Decimal = Decimal("0")
    total_potential_revenue: Decimal = Decimal("0")
    categories_count: int = 0


class LowStockAlert(BaseModel):
    """Alert for products with low stock."""

    product_id: int
    product_name: str
    sku: str
    current_stock: int
    reorder_level: int
    reorder_quantity: int
    unit: str
