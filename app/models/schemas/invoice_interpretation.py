from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Currency = Literal["NGN", "USD"]
PriceBasis = Literal["total", "each"]


class InvoiceInterpretIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=4000)
    currency: Currency = "NGN"
    choices: dict[str, PriceBasis] = Field(default_factory=dict, max_length=100)


class DraftLine(BaseModel):
    description: str | None
    quantity: int
    unit_price: Decimal | None
    line_total: Decimal | None


class PriceOption(BaseModel):
    basis: PriceBasis
    unit_price: Decimal | None
    line_total: Decimal | None
    unavailable_reason: str | None = None


class PriceAmbiguity(BaseModel):
    line_index: int
    description: str
    quantity: int
    stated_amount: Decimal
    options: list[PriceOption]


class InvoiceDraft(BaseModel):
    customer_name: str | None
    customer_phone: str | None
    customer_email: str | None
    currency: Currency
    due_date: dt.date | None
    lines: list[DraftLine]
    total: Decimal | None


class InvoiceInterpretOut(BaseModel):
    draft: InvoiceDraft
    ambiguities: list[PriceAmbiguity]
    missing_fields: list[str]
    guidance: list[str]
