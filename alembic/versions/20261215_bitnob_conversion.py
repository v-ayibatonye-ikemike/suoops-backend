"""Persist an immutable Bitnob conversion intent before provider submission."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_bitnob_conversion"
down_revision = "20261215_bitnob_deposits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bitnob_live_checkout", sa.Column("conversion", sa.JSON()))


def downgrade() -> None:
    op.drop_column("bitnob_live_checkout", "conversion")
