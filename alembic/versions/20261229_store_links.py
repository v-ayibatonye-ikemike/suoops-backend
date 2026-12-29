"""Storefront link-in-bio social/contact links."""

import sqlalchemy as sa

from alembic import op

revision = "20261229_store_links"
down_revision = "20261222_announcements"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user", sa.Column("storefront_links", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("user", "storefront_links")
