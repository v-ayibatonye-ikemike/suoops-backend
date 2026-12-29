"""Event tickets: products sold as event entry and the tickets issued when paid."""

import sqlalchemy as sa

from alembic import op

revision = "20261229_tickets"
down_revision = "20261222_announcements"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ticket_event",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("product.id", ondelete="CASCADE"), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("venue", sa.String(200)),
        sa.Column("online_url", sa.String(500)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("product_id", name="uq_ticket_event_product_id"),
    )
    op.create_index("ix_ticket_event_user_id", "ticket_event", ["user_id"])
    op.create_table(
        "event_ticket",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("ticket_event.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("invoice_id", sa.Integer(), sa.ForeignKey("invoice.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("holder_name", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("checked_in_at", sa.DateTime(timezone=True)),
        sa.Column("checked_in_by_user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="SET NULL")),
        sa.UniqueConstraint("code", name="uq_event_ticket_code"),
        sa.UniqueConstraint("invoice_id", "product_id", "seq", name="uq_event_ticket_invoice_seq"),
    )
    op.create_index("ix_event_ticket_user_id", "event_ticket", ["user_id"])
    op.create_index("ix_event_ticket_invoice_id", "event_ticket", ["invoice_id"])
    op.create_index("ix_event_ticket_event", "event_ticket", ["event_id", "id"])


def downgrade() -> None:
    op.drop_table("event_ticket")
    op.drop_table("ticket_event")
