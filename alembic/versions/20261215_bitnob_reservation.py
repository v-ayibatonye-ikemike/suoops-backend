"""Persist an exclusive Bitnob checkout reference on the invoice."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_bitnob_reservation"
down_revision = "20261214_fastcac_active"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("bitnob_checkout_reference", sa.String(64), nullable=True))
    op.create_index(
        "ix_invoice_bitnob_checkout_reference", "invoice", ["bitnob_checkout_reference"], unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_invoice_bitnob_checkout_reference", table_name="invoice")
    op.drop_column("invoice", "bitnob_checkout_reference")
