"""Keep storefront requests after invoicing so buyers can track fulfilment."""

import sqlalchemy as sa

from alembic import op

revision = "20261220_order_tracking"
down_revision = "20261220_wallet_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "storefront_request",
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
    )
    op.add_column(
        "storefront_request",
        sa.Column("invoice_id", sa.Integer(), sa.ForeignKey("invoice.id", ondelete="SET NULL")),
    )
    op.add_column("storefront_request", sa.Column("fulfilment_method", sa.String(10)))
    op.add_column("storefront_request", sa.Column("needed_by", sa.DateTime(timezone=True)))
    op.add_column("storefront_request", sa.Column("fulfilment_status", sa.String(20)))
    op.add_column("storefront_request", sa.Column("fulfilment_updated_at", sa.DateTime(timezone=True)))
    op.add_column("storefront_request", sa.Column("tracking_token", sa.String(64)))
    op.create_unique_constraint("uq_storefront_request_tracking_token", "storefront_request", ["tracking_token"])
    op.create_index("ix_storefront_request_owner_status", "storefront_request", ["user_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_storefront_request_owner_status", table_name="storefront_request")
    op.drop_constraint("uq_storefront_request_tracking_token", "storefront_request", type_="unique")
    for column in ("tracking_token", "fulfilment_updated_at", "fulfilment_status", "needed_by",
                   "fulfilment_method", "invoice_id", "status"):
        op.drop_column("storefront_request", column)
