"""Separate merchant payment confirmation from platform payment review."""

import sqlalchemy as sa

from alembic import op

revision = "20261127_payment_review"
down_revision = "20261014_escrow_safety"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("payment_review_status", sa.String(20), nullable=True))
    op.add_column("invoice", sa.Column("payment_review_reason", sa.String(255), nullable=True))
    op.add_column("invoice", sa.Column("payment_review_note", sa.String(1000), nullable=True))
    op.add_column("invoice", sa.Column("payment_reviewed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "invoice",
        sa.Column(
            "payment_reviewed_by_admin_id",
            sa.Integer(),
            sa.ForeignKey("admin_users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_invoice_payment_review_queue", "invoice", ["payment_review_status", "paid_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_invoice_payment_review_queue", table_name="invoice")
    for name in (
        "payment_reviewed_by_admin_id",
        "payment_reviewed_at",
        "payment_review_note",
        "payment_review_reason",
        "payment_review_status",
    ):
        op.drop_column("invoice", name)
