"""Record wallet changes in an append-only ledger and track integrity alerts.

Existing balances become one opening entry each, so balances and ledger sums
match at the moment the ledger starts.
"""

import sqlalchemy as sa

from alembic import op

revision = "20261220_wallet_ledger"
down_revision = "20261219_store_requests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wallet_entry",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("reference", sa.String(120)),
        sa.Column("note", sa.String(255)),
        sa.Column("admin_id", sa.Integer()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("kind", "reference", name="uq_wallet_entry_kind_reference"),
    )
    op.create_index("ix_wallet_entry_user_id_id", "wallet_entry", ["user_id", "id"])
    op.execute(
        'INSERT INTO wallet_entry (user_id, amount_kobo, kind, created_at) '
        'SELECT id, wallet_balance_kobo, \'opening_balance\', now() FROM "user" '
        'WHERE COALESCE(wallet_balance_kobo, 0) <> 0'
    )
    op.create_table(
        "integrity_alert",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("check", sa.String(40), nullable=False),
        sa.Column("subject", sa.String(120), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="SET NULL")),
        sa.Column("amount_kobo", sa.BigInteger()),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("resolved_by", sa.Integer()),
        sa.Column("resolution_note", sa.String(500)),
        sa.UniqueConstraint("check", "subject", name="uq_integrity_alert_check_subject"),
    )


def downgrade() -> None:
    op.drop_table("integrity_alert")
    op.drop_index("ix_wallet_entry_user_id_id", table_name="wallet_entry")
    op.drop_table("wallet_entry")
