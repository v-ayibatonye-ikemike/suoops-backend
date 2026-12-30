"""Per-business menu choices for optional tools (job cards, quotes, board, deliveries, stays)."""

import sqlalchemy as sa

from alembic import op

revision = "20261230_menu_tools"
down_revision = "20261230_invoice_referrals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user", sa.Column("menu_tools", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("user", "menu_tools")
