"""Persist reviewed USDT surplus refund intent."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_bitnob_surplus"
down_revision = "20261215_bitnob_bank_transfer"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bitnob_live_checkout", sa.Column("surplus_refund", sa.JSON()))


def downgrade() -> None:
    op.drop_column("bitnob_live_checkout", "surplus_refund")
