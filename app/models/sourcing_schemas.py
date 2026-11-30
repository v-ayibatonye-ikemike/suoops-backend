"""Read-only HioBuy product contracts. Prices are CNY yuan, not order fen."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints

Channel = Literal["1688", "taobao", "weidian"]
ProductId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
Amount = Annotated[FiniteFloat, Field(ge=0)]


class SearchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: Channel
    keyword: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]
    page: int = Field(default=1, ge=1, le=20)
    page_size: int = Field(default=12, ge=1, le=20)


class DetailIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: Channel
    id: ProductId


class LocalizedText(BaseModel):
    original: str
    translated: str | None = None


class ProductPrice(BaseModel):
    display_amount: Amount | None = None
    original_amount: Amount | None = None
    promotion_amount: Amount | None = None


class ProductSummary(BaseModel):
    id: ProductId
    channel: Channel
    title: LocalizedText
    price: ProductPrice


class VariantAttribute(BaseModel):
    name: str
    value: str


class ProductVariant(BaseModel):
    sku_id: ProductId
    price: ProductPrice
    stock: int | None = Field(default=None, ge=0)
    min_order_quantity: Amount | None = None
    attributes: list[VariantAttribute] = Field(default_factory=list)


class ProductDetail(ProductSummary):
    variants: list[ProductVariant]


class SearchOut(BaseModel):
    channel: Channel
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
    total: int = Field(ge=0)
    items: list[ProductSummary]
    request_id: str | None = None


class DetailOut(BaseModel):
    product: ProductDetail
    request_id: str | None = None


class SourcingStatus(BaseModel):
    available: bool
    message: str
