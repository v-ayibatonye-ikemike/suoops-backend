"""Persist Bitnob checkout instructions and deposit evidence."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_bitnob_deposits"
down_revision = "20261215_bitnob_reservation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bitnob_live_checkout",
        sa.Column("invoice_id", sa.Integer(), sa.ForeignKey("invoice.id"), primary_key=True),
        sa.Column("reference", sa.String(64), nullable=False, unique=True),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("estimated_units", sa.BigInteger()),
        sa.Column("address", sa.String(42), unique=True),
        sa.Column("state", sa.String(32), nullable=False),
    )
    op.create_table(
        "bitnob_live_deposit",
        sa.Column("transaction_id", sa.String(36), primary_key=True),
        sa.Column("event_id", sa.String(36), nullable=False, unique=True),
        sa.Column("invoice_id", sa.Integer(), sa.ForeignKey("bitnob_live_checkout.invoice_id"), nullable=False, index=True),
        sa.Column("tx_hash", sa.String(66), nullable=False),
        sa.Column("units", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("bitnob_live_deposit")
    op.drop_table("bitnob_live_checkout")
