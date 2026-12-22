"""Admin-written announcements to businesses."""

import sqlalchemy as sa

from alembic import op

revision = "20261222_announcements"
down_revision = "20261221_booking_slots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "announcement",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("subject", sa.String(150), nullable=False),
        sa.Column("headline", sa.String(120), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("cta_label", sa.String(40)),
        sa.Column("cta_url", sa.String(300)),
        sa.Column("whatsapp_text", sa.String(1000)),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("stats", sa.JSON(), nullable=False),
        sa.Column("created_by_email", sa.String(255), nullable=False),
        sa.Column("sent_by_email", sa.String(255)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("announcement")
