"""User.pending_phone: a phone is attached to an account only once proven."""

import sqlalchemy as sa

from alembic import op

revision = "20261229_pending_phone"
down_revision = "20261229_seats_held_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user", sa.Column("pending_phone", sa.String(32), nullable=True))
    op.add_column("user", sa.Column("pending_phone_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_user_pending_phone", "user", ["pending_phone"])


def downgrade() -> None:
    op.drop_index("ix_user_pending_phone", table_name="user")
    op.drop_column("user", "pending_phone_at")
    op.drop_column("user", "pending_phone")
