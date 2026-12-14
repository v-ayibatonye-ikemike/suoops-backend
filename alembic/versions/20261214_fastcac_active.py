"""Persist FastCAC registry status independently of registration matching."""

import sqlalchemy as sa
from alembic import op

revision = "20261214_fastcac_active"
down_revision = "20261213_payout_probe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tax_profiles", sa.Column("cac_registry_active", sa.Boolean(), nullable=True))
    op.add_column("tax_profiles", sa.Column("cac_status_checked_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("tax_profiles", "cac_status_checked_at")
    op.drop_column("tax_profiles", "cac_registry_active")
