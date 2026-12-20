"""Deposits, reminders and private per-buyer measurements for storefront orders."""

import sqlalchemy as sa

from alembic import op

revision = "20261220_bookings_deposits"
down_revision = "20261220_order_tracking"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("order_total", sa.Numeric(18, 2)),
    ("deposit_amount", sa.Numeric(18, 2)),
    ("reminder_sent_at", sa.DateTime(timezone=True)),
    ("followup_sent_at", sa.DateTime(timezone=True)),
    ("merchant_reminded_at", sa.DateTime(timezone=True)),
    ("whatsapp_updates_to", sa.String(20)),
)


def upgrade() -> None:
    for name, column_type in _COLUMNS:
        op.add_column("storefront_request", sa.Column(name, column_type))
    op.add_column(
        "storefront_request",
        sa.Column("balance_invoice_id", sa.Integer(), sa.ForeignKey("invoice.id", ondelete="SET NULL")),
    )
    op.create_table(
        "customer_measurement",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contact_key", sa.String(255), nullable=False),
        sa.Column("entries", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "contact_key", name="uq_customer_measurement_contact"),
    )


def downgrade() -> None:
    op.drop_table("customer_measurement")
    op.drop_column("storefront_request", "balance_invoice_id")
    for name, _ in reversed(_COLUMNS):
        op.drop_column("storefront_request", name)
