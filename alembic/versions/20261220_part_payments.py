"""Record part payments against manual invoices."""

import sqlalchemy as sa

from alembic import op

revision = "20261220_part_payments"
down_revision = "20261220_bookings_deposits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("amount_paid", sa.Numeric(18, 2), nullable=False, server_default="0"))
    op.create_table(
        "invoice_payment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("invoice_id", sa.Integer(), sa.ForeignKey("invoice.id", ondelete="CASCADE"), nullable=False),
        sa.Column("issuer_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("note", sa.String(200)),
        sa.Column("source_hash", sa.String(64)),
        sa.Column("recorded_by_user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("issuer_id", "source_hash", name="uq_invoice_payment_source"),
    )
    op.create_index("ix_invoice_payment_invoice", "invoice_payment", ["invoice_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_invoice_payment_invoice", table_name="invoice_payment")
    op.drop_table("invoice_payment")
    op.drop_column("invoice", "amount_paid")
