"""Require fresh owner acceptance without altering settlement accounts."""

import sqlalchemy as sa

from alembic import op

revision = "20261217_online_review"
down_revision = "20261216_online_fee"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user", sa.Column("online_terms_v1_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("invoice", sa.Column("legacy_bank_hidden", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.execute("""
        UPDATE invoice SET legacy_bank_hidden = TRUE
        WHERE online_fee_kobo IS NULL AND issuer_id IN (
            SELECT id FROM "user" WHERE online_payments_opt_in
                OR paystack_subaccount_active OR flutterwave_subaccount_active
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Restoring pre-review checkout could reopen paused links. Use a forward migration.")
