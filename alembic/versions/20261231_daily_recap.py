"""Owner preference + send stamps for the evening business recap email."""

import sqlalchemy as sa

from alembic import op

revision = "20261231_daily_recap"
down_revision = "20261230_menu_tools"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user",
        sa.Column("daily_summary_email_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column("user", sa.Column("recap_last_daily_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("user", sa.Column("recap_last_weekly_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("user", "recap_last_weekly_at")
    op.drop_column("user", "recap_last_daily_at")
    op.drop_column("user", "daily_summary_email_enabled")
