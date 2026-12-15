"""Persist one reviewed NGN disbursement decision per Bitnob checkout."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_bitnob_bank_transfer"
down_revision = "20261215_bitnob_conversion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bitnob_live_checkout", sa.Column("bank_transfer", sa.JSON()))


def downgrade() -> None:
    op.drop_column("bitnob_live_checkout", "bank_transfer")
