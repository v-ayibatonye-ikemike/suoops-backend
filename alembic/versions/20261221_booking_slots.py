"""Bookable time slots: service duration, booking length and business capacity."""

import sqlalchemy as sa

from alembic import op

revision = "20261221_booking_slots"
down_revision = "20261221_concierge_log"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("product", sa.Column("duration_minutes", sa.Integer(), nullable=True))
    op.add_column("storefront_request", sa.Column("duration_minutes", sa.Integer(), nullable=True))
    op.add_column("user", sa.Column("booking_capacity", sa.Integer(), nullable=False, server_default="1"))
    op.create_index(
        "ix_storefront_request_bookings", "storefront_request", ["user_id", "needed_by"],
        postgresql_where=sa.text("duration_minutes IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_storefront_request_bookings", table_name="storefront_request")
    op.drop_column("user", "booking_capacity")
    op.drop_column("storefront_request", "duration_minutes")
    op.drop_column("product", "duration_minutes")
