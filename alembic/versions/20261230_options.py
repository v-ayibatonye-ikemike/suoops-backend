"""Item options, checkout questions, per-item deposit suggestion and repeat orders."""

import sqlalchemy as sa

from alembic import op

revision = "20261230_options"
down_revision = "20261230_airtight_drafts"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("product", sa.Column("option_groups", sa.JSON(), nullable=True))
    op.add_column("product", sa.Column("checkout_questions", sa.JSON(), nullable=True))
    op.add_column("product", sa.Column("deposit_percent", sa.Integer(), nullable=True))
    op.add_column(
        "product", sa.Column("allow_repeat", sa.Boolean(), nullable=False, server_default=sa.false()),
    )

    op.create_table(
        "repeat_order",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("customer_name", sa.String(100), nullable=False),
        sa.Column("customer_phone", sa.String(20), nullable=True),
        sa.Column("customer_email", sa.String(255), nullable=True),
        sa.Column("delivery_address", sa.String(200), nullable=True),
        sa.Column("fulfilment_method", sa.String(10), nullable=True),
        sa.Column("items", sa.JSON(), nullable=False),
        sa.Column("interval", sa.String(10), nullable=False),
        sa.Column("anchor_day", sa.Integer(), nullable=False),
        sa.Column("next_run_on", sa.Date(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="active"),
        sa.Column("token", sa.String(64), nullable=False, unique=True),
        sa.Column("source", sa.String(10), nullable=False, server_default="store"),
        sa.Column("last_request_id", sa.Integer(), nullable=True),
        sa.Column("first_request_id", sa.Integer(), nullable=True),
        sa.Column("first_invoice_id", sa.Integer(), nullable=True),
        sa.Column("last_run_on", sa.Date(), nullable=True),
        sa.Column("created_at", _TS, nullable=False),
        sa.Column("updated_at", _TS, nullable=True),
    )
    op.create_index("ix_repeat_order_owner", "repeat_order", ["user_id", "id"])
    op.create_index("ix_repeat_order_due", "repeat_order", ["status", "next_run_on"])

    op.add_column(
        "storefront_request",
        sa.Column(
            "repeat_order_id", sa.Integer(), sa.ForeignKey("repeat_order.id", ondelete="SET NULL"), nullable=True,
        ),
    )
    op.add_column("storefront_request", sa.Column("repeat_run_on", sa.Date(), nullable=True))
    op.create_index("ix_storefront_request_repeat_order_id", "storefront_request", ["repeat_order_id"])
    op.create_unique_constraint(
        "uq_storefront_request_repeat_run", "storefront_request", ["repeat_order_id", "repeat_run_on"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_storefront_request_repeat_run", "storefront_request", type_="unique")
    op.drop_index("ix_storefront_request_repeat_order_id", table_name="storefront_request")
    op.drop_column("storefront_request", "repeat_run_on")
    op.drop_column("storefront_request", "repeat_order_id")
    op.drop_index("ix_repeat_order_due", table_name="repeat_order")
    op.drop_index("ix_repeat_order_owner", table_name="repeat_order")
    op.drop_table("repeat_order")
    for name in ("allow_repeat", "deposit_percent", "checkout_questions", "option_groups"):
        op.drop_column("product", name)
