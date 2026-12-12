"""Merchant opt-in for existing platform-balance collections, without subaccounts."""

import sqlalchemy as sa

from alembic import op

revision = "20261212_online_collection"
down_revision = "20261212_flutterwave_splits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user", sa.Column("online_payments_opt_in", sa.Boolean(), nullable=False, server_default=sa.false())
    )


def downgrade() -> None:
    op.drop_column("user", "online_payments_opt_in")
