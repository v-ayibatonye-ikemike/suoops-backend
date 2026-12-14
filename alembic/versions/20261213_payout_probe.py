"""Keep a single durable corporate test transfer across retries and workers."""

import sqlalchemy as sa

from alembic import op

revision = "20261213_payout_probe"
down_revision = "20261212_merchant_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "corporate_payout_probe",
        sa.Column("reference", sa.String(64), primary_key=True),
        sa.Column("admin_id", sa.Integer, nullable=False),
        sa.Column("recipient", sa.String(128), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT count(*) FROM corporate_payout_probe")).scalar():
        raise RuntimeError("Cannot discard a live payout record.")
    op.drop_table("corporate_payout_probe")
