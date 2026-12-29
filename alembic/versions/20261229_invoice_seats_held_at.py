"""Invoice.seats_held_at: re-hold event seats when a buyer starts paying."""

import sqlalchemy as sa

from alembic import op

revision = "20261229_seats_held_at"
down_revision = "20261229_group_orders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("seats_held_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("invoice", "seats_held_at")
