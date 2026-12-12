"""Persist Flutterwave merchant settlement mappings without changing escrow."""

import sqlalchemy as sa

from alembic import op

revision = "20261212_flutterwave_splits"
down_revision = "20261209_bot_workflow_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user", sa.Column("flutterwave_subaccount_code", sa.String(100), nullable=True))
    op.add_column("user", sa.Column("flutterwave_subaccount_bank_hash", sa.String(64), nullable=True))
    op.add_column(
        "user", sa.Column("flutterwave_subaccount_active", sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE paymentprovider ADD VALUE IF NOT EXISTS 'FLUTTERWAVE'")


def downgrade() -> None:
    for column in ("flutterwave_subaccount_active", "flutterwave_subaccount_bank_hash", "flutterwave_subaccount_code"):
        op.drop_column("user", column)
    # PostgreSQL enum additions are retained so historical transactions stay readable.
