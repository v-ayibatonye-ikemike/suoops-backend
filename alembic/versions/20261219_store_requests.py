"""Keep storefront invoice requests separate from financial records."""

import sqlalchemy as sa

from alembic import op

revision = "20261219_store_requests"
down_revision = "20261219_paid_volume"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("storefront_delivery_address", sa.String(200)))
    op.add_column("invoice", sa.Column("storefront_photo", sa.Text()))
    op.create_table(
        "storefront_request",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("customer_name", sa.String(100), nullable=False),
        sa.Column("customer_phone", sa.String(20)),
        sa.Column("customer_email", sa.String(255)),
        sa.Column("delivery_address", sa.String(200)),
        sa.Column("reference_photo", sa.Text()),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("lines", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_storefront_request_owner_id", "storefront_request", ["user_id", "id"])


def downgrade() -> None:
    op.drop_table("storefront_request")
    op.drop_column("invoice", "storefront_photo")
    op.drop_column("invoice", "storefront_delivery_address")
