"""Snapshot the monthly paid count used to price newly issued invoices."""

import sqlalchemy as sa

from alembic import op

revision = "20261219_paid_volume"
down_revision = "20261219_expense_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("pricing_paid_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("invoice", "pricing_paid_count")
