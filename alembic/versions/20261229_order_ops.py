"""Seller-logged orders, delivery jobs and rider links on storefront requests."""

import sqlalchemy as sa

from alembic import op

revision = "20261229_order_ops"
down_revision = "20261222_announcements"
branch_labels = None
depends_on = None

_COLUMNS = (
    "rider_located_at", "rider_lng", "rider_lat", "rider_token", "rider_phone", "rider_name",
    "pickup_address", "notes", "source",
)


def upgrade() -> None:
    op.add_column(
        "storefront_request", sa.Column("source", sa.String(10), nullable=False, server_default="store"),
    )
    op.add_column("storefront_request", sa.Column("notes", sa.String(500)))
    op.add_column("storefront_request", sa.Column("pickup_address", sa.String(200)))
    op.add_column("storefront_request", sa.Column("rider_name", sa.String(100)))
    op.add_column("storefront_request", sa.Column("rider_phone", sa.String(20)))
    op.add_column("storefront_request", sa.Column("rider_token", sa.String(64)))
    op.add_column("storefront_request", sa.Column("rider_lat", sa.Float()))
    op.add_column("storefront_request", sa.Column("rider_lng", sa.Float()))
    op.add_column("storefront_request", sa.Column("rider_located_at", sa.DateTime(timezone=True)))
    op.create_unique_constraint("uq_storefront_request_rider_token", "storefront_request", ["rider_token"])
    # Inbound WhatsApp location pins are matched to orders by the rider's phone.
    op.create_index("ix_storefront_request_rider_phone", "storefront_request", ["rider_phone"])


def downgrade() -> None:
    op.drop_index("ix_storefront_request_rider_phone", table_name="storefront_request")
    op.drop_constraint("uq_storefront_request_rider_token", "storefront_request", type_="unique")
    for column in _COLUMNS:
        op.drop_column("storefront_request", column)
