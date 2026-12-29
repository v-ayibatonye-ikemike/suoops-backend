"""Draft invoices on storefront order requests (no fee until the seller issues them)."""

import sqlalchemy as sa

from alembic import op

revision = "20261230_airtight_drafts"
down_revision = "20261229_stays"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("storefront_request", sa.Column("draft_invoice", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("storefront_request", "draft_invoice")
