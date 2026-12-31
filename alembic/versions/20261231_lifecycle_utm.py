"""Onboarding completion time and signup campaign (UTM) tags on the user."""

import sqlalchemy as sa

from alembic import op

revision = "20261231_lifecycle_utm"
down_revision = "20261231_daily_recap"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user", sa.Column("onboarding_completed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("user", sa.Column("utm_source", sa.String(50), nullable=True))
    op.add_column("user", sa.Column("utm_medium", sa.String(50), nullable=True))
    op.add_column("user", sa.Column("utm_campaign", sa.String(100), nullable=True))
    op.add_column("user", sa.Column("utm_content", sa.String(100), nullable=True))
    op.add_column("user", sa.Column("utm_term", sa.String(100), nullable=True))


def downgrade() -> None:
    for column in ("utm_term", "utm_content", "utm_campaign", "utm_medium", "utm_source", "onboarding_completed_at"):
        op.drop_column("user", column)
