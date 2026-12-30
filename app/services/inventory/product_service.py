"""
Product Service - CRUD operations for products.

Follows SRP: Only handles product-related operations.
"""

from __future__ import annotations

import logging
from typing import Sequence

from sqlalchemy import or_
from sqlalchemy.orm import joinedload

from app.models.inventory_models import Product, ProductCategory, StockMovement, StockMovementType
from app.models.inventory_schemas import OPTION_FIELDS, STAY_FIELDS, ProductCreate, ProductUpdate
from app.services.inventory.base import BaseInventoryService

logger = logging.getLogger(__name__)


class ProductService(BaseInventoryService):
    """
    Service for product operations.

    Handles CRUD operations for products in the catalog.
    Each user has their own product catalog with independent SKUs.
    """

    def _generate_unique_sku(self, name: str) -> str:
        """Build a short, unique SKU from the product name.

        Used when the user doesn't provide one, so services/freelancers never
        have to fill in a "SKU" field.
        """
        import re
        import secrets

        base = re.sub(r"[^A-Z0-9]+", "-", (name or "ITEM").upper()).strip("-")[:16] or "ITEM"
        for _ in range(12):
            candidate = f"{base}-{secrets.token_hex(2).upper()}"
            exists = (
                self._db.query(Product.id)
                .filter(
                    Product.user_id == self._user_id,
                    Product.sku == candidate,
                )
                .first()
            )
            if not exists:
                return candidate
        return f"{base}-{secrets.token_hex(4).upper()}"

    def create_product(self, data: ProductCreate) -> Product:
        """
        Create a new product.

        If initial stock is provided, also creates an opening stock movement.
        """
        # SKU is optional for the user. When provided it must be unique; when
        # blank, auto-generate a unique one from the product name.
        sku = (data.sku or "").strip()
        if sku:
            existing = (
                self._db.query(Product)
                .filter(
                    Product.user_id == self._user_id,
                    Product.sku == sku,
                )
                .first()
            )
            if existing:
                raise ValueError(f"Product with SKU '{sku}' already exists")
        else:
            sku = self._generate_unique_sku(data.name)

        # Validate category if provided
        if data.category_id:
            category = (
                self._db.query(ProductCategory)
                .filter(
                    ProductCategory.id == data.category_id,
                    ProductCategory.user_id == self._user_id,
                )
                .first()
            )
            if not category:
                raise ValueError(f"Category with ID {data.category_id} not found")

        product = Product(
            user_id=self._user_id,
            sku=sku,
            name=data.name,
            description=data.description,
            barcode=data.barcode,
            category_id=data.category_id,
            cost_price=data.cost_price,
            selling_price=data.selling_price,
            quantity_in_stock=data.quantity_in_stock,
            reorder_level=data.reorder_level,
            reorder_quantity=data.reorder_quantity,
            unit=data.unit,
            track_stock=data.track_stock,
            fulfilment_type=data.fulfilment_type,
            duration_minutes=data.duration_minutes,
            rebook_after_weeks=data.rebook_after_weeks if data.fulfilment_type == "service" else None,
            image_url=data.image_url,
        )
        if data.fulfilment_type != "stay":
            options = data.model_dump(include=set(OPTION_FIELDS))
            for key, value in options.items():
                setattr(product, key, value)
        if data.fulfilment_type == "stay":
            _apply_stay_defaults(product, data.model_dump(include=set(STAY_FIELDS)))
        self._db.add(product)
        self._db.flush()  # Get the product ID

        # Create opening stock movement if initial quantity > 0
        if data.quantity_in_stock > 0 and product.track_stock:
            movement = StockMovement(
                user_id=self._user_id,
                product_id=product.id,
                movement_type=StockMovementType.OPENING,
                quantity=data.quantity_in_stock,
                quantity_before=0,
                quantity_after=data.quantity_in_stock,
                unit_cost=data.cost_price,
                total_cost=data.cost_price * data.quantity_in_stock if data.cost_price else None,
                reason="Opening stock balance",
                created_by="system",
            )
            self._db.add(movement)

        self._db.commit()
        self._db.refresh(product)
        logger.info("Created product: %s (sku=%s) for user %s", product.name, product.sku, self._user_id)
        return product

    def get_product(self, product_id: int) -> Product | None:
        """Get a product by ID with category loaded."""
        return (
            self._db.query(Product)
            .options(joinedload(Product.category))
            .filter(
                Product.id == product_id,
                Product.user_id == self._user_id,
            )
            .first()
        )

    def get_product_by_sku(self, sku: str) -> Product | None:
        """Get a product by SKU."""
        return (
            self._db.query(Product)
            .filter(
                Product.user_id == self._user_id,
                Product.sku == sku,
            )
            .first()
        )

    def get_product_by_barcode(self, barcode: str) -> Product | None:
        """Get a product by barcode."""
        return (
            self._db.query(Product)
            .filter(
                Product.user_id == self._user_id,
                Product.barcode == barcode,
            )
            .first()
        )

    def list_products(
        self,
        page: int = 1,
        page_size: int = 20,
        category_id: int | None = None,
        search: str | None = None,
        include_inactive: bool = False,
        low_stock_only: bool = False,
        out_of_stock_only: bool = False,
    ) -> tuple[Sequence[Product], int]:
        """
        List products with filtering and pagination.

        Returns a tuple of (products, total_count).
        """
        query = self._db.query(Product).options(joinedload(Product.category)).filter(Product.user_id == self._user_id)

        if not include_inactive:
            query = query.filter(Product.is_active.is_(True))

        if category_id:
            query = query.filter(Product.category_id == category_id)

        if search:
            search_term = f"%{search}%"
            query = query.filter(
                or_(
                    Product.name.ilike(search_term),
                    Product.sku.ilike(search_term),
                    Product.barcode.ilike(search_term),
                    Product.description.ilike(search_term),
                )
            )

        if low_stock_only:
            query = query.filter(
                Product.track_stock.is_(True),
                Product.quantity_in_stock <= Product.reorder_level,
                Product.quantity_in_stock > 0,
            )

        if out_of_stock_only:
            query = query.filter(
                Product.track_stock.is_(True),
                Product.quantity_in_stock <= 0,
            )

        # Get total count
        total = query.count()

        # Apply pagination
        offset = (page - 1) * page_size
        products = query.order_by(Product.name).offset(offset).limit(page_size).all()

        return products, total

    def update_product(self, product_id: int, data: ProductUpdate) -> Product | None:
        """Update a product."""
        product = self.get_product(product_id)
        if not product:
            return None

        update_data = data.model_dump(exclude_unset=True)

        # Validate unique SKU if changing
        if "sku" in update_data and update_data["sku"] != product.sku:
            existing = (
                self._db.query(Product)
                .filter(
                    Product.user_id == self._user_id,
                    Product.sku == update_data["sku"],
                    Product.id != product_id,
                )
                .first()
            )
            if existing:
                raise ValueError(f"Product with SKU '{update_data['sku']}' already exists")

        # Validate category if changing
        if "category_id" in update_data and update_data["category_id"]:
            category = (
                self._db.query(ProductCategory)
                .filter(
                    ProductCategory.id == update_data["category_id"],
                    ProductCategory.user_id == self._user_id,
                )
                .first()
            )
            if not category:
                raise ValueError(f"Category with ID {update_data['category_id']} not found")

        # quantity_in_stock is normally managed via stock movements (audit trail)
        # for PHYSICAL products, so it isn't editable inline. Services/digital have
        # no such audit need — allow setting their available quantity directly.
        if "quantity_in_stock" in update_data:
            resulting_type = update_data.get("fulfilment_type", getattr(product, "fulfilment_type", "physical"))
            if resulting_type == "physical":
                update_data.pop("quantity_in_stock")

        if update_data.get("allow_repeat", False) is None:
            update_data.pop("allow_repeat")
        stay_updates = {key: update_data.pop(key) for key in STAY_FIELDS if key in update_data}
        for key, value in update_data.items():
            setattr(product, key, value)
        if product.fulfilment_type == "stay":
            _apply_stay_defaults(product, stay_updates)
            # Stays price per night; item options and repeats don't apply.
            product.option_groups = product.checkout_questions = product.deposit_percent = None
            product.allow_repeat = False

        self._db.commit()
        self._db.refresh(product)
        logger.info("Updated product: %s (id=%s)", product.name, product.id)
        return product

    def delete_product(self, product_id: int) -> bool:
        """Soft delete a product (set is_active=False)."""
        product = self.get_product(product_id)
        if not product:
            return False

        product.is_active = False
        self._db.commit()
        logger.info("Deleted product: %s (id=%s)", product.name, product.id)
        return True


def _apply_stay_defaults(product: Product, fields: dict) -> None:
    """A stay unit is priced per night and booked by date, never by stock or time slot."""
    for key, value in fields.items():
        setattr(product, key, value)
    product.track_stock = False
    product.duration_minutes = None
    product.rebook_after_weeks = None
    product.unit = "night"
    product.units_available = product.units_available or 1
    product.min_nights = product.min_nights or 1
    product.check_in_time = product.check_in_time or "14:00"
    product.check_out_time = product.check_out_time or "12:00"
    if product.max_nights and product.max_nights < product.min_nights:
        raise ValueError("Maximum nights can't be less than minimum nights.")
