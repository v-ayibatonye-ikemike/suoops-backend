"""Private ownership and deduplication for the existing support queue."""

import sqlalchemy as sa

from alembic import op

revision = "20261208_smart_support"
down_revision = "20261208_invoice_delivery"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("support_tickets", sa.Column("owner_user_id", sa.Integer(), nullable=True))
    op.add_column("support_tickets", sa.Column("fingerprint", sa.String(64), nullable=True))
    op.add_column("support_tickets", sa.Column("occurrences", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("support_tickets", sa.Column("correlation_id", sa.String(32), nullable=True))
    op.create_index("ix_support_tickets_owner_user_id", "support_tickets", ["owner_user_id"])
    op.create_index("ix_support_tickets_fingerprint", "support_tickets", ["fingerprint"])


def downgrade():
    owned = op.get_bind().execute(sa.text(
        "SELECT id FROM support_tickets WHERE owner_user_id IS NOT NULL "
        "OR fingerprint IS NOT NULL OR correlation_id IS NOT NULL LIMIT 1"
    )).first()
    if owned:
        raise RuntimeError(
            "Archive account-linked support tickets before removing their ownership and incident metadata."
        )
    op.drop_index("ix_support_tickets_fingerprint", table_name="support_tickets")
    op.drop_index("ix_support_tickets_owner_user_id", table_name="support_tickets")
    for column in ("correlation_id", "occurrences", "fingerprint", "owner_user_id"):
        op.drop_column("support_tickets", column)
