"""Persist WhatsApp processing, delivery and invoice operation identity."""

import sqlalchemy as sa

from alembic import op

revision = "20261208_whatsapp_reliability"
down_revision = "20261127_payment_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("source_message_key", sa.String(64), nullable=True))
    op.create_unique_constraint("uq_invoice_issuer_source_message", "invoice", ["issuer_id", "source_message_key"])
    op.create_table(
        "whatsapp_inbound",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("sender", sa.String(32), nullable=False),
        sa.Column("business_id", sa.String(80), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("lease_token", sa.String(36), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("error", sa.String(120), nullable=True),
    )
    op.create_index("ix_whatsapp_inbound_sender", "whatsapp_inbound", ["sender"])
    op.create_index("ix_whatsapp_inbound_created_at", "whatsapp_inbound", ["created_at"])
    op.create_index("ix_whatsapp_inbound_recovery", "whatsapp_inbound", ["state", "available_at"])
    op.create_table(
        "whatsapp_conversation",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("lease_token", sa.String(36), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_whatsapp_conversation_available_at", "whatsapp_conversation", ["available_at"])
    op.create_table(
        "whatsapp_outbound",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column(
            "inbound_key", sa.String(64), sa.ForeignKey("whatsapp_inbound.key", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("purpose", sa.String(60), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.String(255), unique=True, nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("error", sa.String(120), nullable=True),
    )
    op.create_index("ix_whatsapp_outbound_inbound_key", "whatsapp_outbound", ["inbound_key"])
    op.create_index("ix_whatsapp_outbound_created_at", "whatsapp_outbound", ["created_at"])
    op.create_index("ix_whatsapp_outbound_recovery", "whatsapp_outbound", ["state", "available_at"])


def downgrade() -> None:
    op.drop_table("whatsapp_outbound")
    op.drop_table("whatsapp_conversation")
    op.drop_table("whatsapp_inbound")
    op.drop_constraint("uq_invoice_issuer_source_message", "invoice", type_="unique")
    op.drop_column("invoice", "source_message_key")
