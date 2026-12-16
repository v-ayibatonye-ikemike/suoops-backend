"""Lock the success fee on new online invoices only."""

import sqlalchemy as sa

from alembic import op

revision = "20261216_online_fee"
down_revision = "20261216_tax_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("online_fee_kobo", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM invoice WHERE online_fee_kobo IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Cannot remove the billing policy of existing online invoices")
    op.drop_column("invoice", "online_fee_kobo")
