"""Group orders: one shareable link, one invoice per member."""

import sqlalchemy as sa

from alembic import op

revision = "20261229_group_orders"
down_revision = "20261229_tickets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "group_order",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("description", sa.String(1000)),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("product.id", ondelete="SET NULL")),
        sa.Column("unit_price", sa.Numeric(15, 2), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True)),
        sa.Column("organiser_name", sa.String(100)),
        sa.Column("organiser_phone", sa.String(24)),
        sa.Column("token", sa.String(64), nullable=False),
        sa.Column("organiser_token", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("token", name="uq_group_order_token"),
        sa.UniqueConstraint("organiser_token", name="uq_group_order_organiser_token"),
    )
    op.create_index("ix_group_order_user_id", "group_order", ["user_id"])
    op.create_index("ix_group_order_product_id", "group_order", ["product_id"])
    op.create_table(
        "group_order_member",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "group_order_id", sa.Integer(), sa.ForeignKey("group_order.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("phone", sa.String(24), nullable=False),
        sa.Column("email", sa.String(255)),
        sa.Column("option", sa.String(60), nullable=False, server_default=""),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("invoice_id", sa.Integer(), sa.ForeignKey("invoice.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("group_order_id", "phone", "option", name="uq_group_order_member_phone_option"),
    )
    op.create_index("ix_group_order_member_group_order_id", "group_order_member", ["group_order_id"])
    op.create_index("ix_group_order_member_invoice_id", "group_order_member", ["invoice_id"])


def downgrade() -> None:
    op.drop_table("group_order_member")
    op.drop_table("group_order")
