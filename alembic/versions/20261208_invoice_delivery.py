"""Track durable web and bot invoice delivery with verified provider receipts."""

import sqlalchemy as sa

from alembic import op

revision = "20261208_invoice_delivery"
down_revision = "20261208_whatsapp_reliability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("whatsapp_outbound", "inbound_key", existing_type=sa.String(64), nullable=True)
    op.add_column("whatsapp_outbound", sa.Column("invoice_id", sa.Integer(), nullable=True))
    op.add_column("whatsapp_outbound", sa.Column("status_at", sa.DateTime(timezone=True), nullable=True))
    op.create_foreign_key(
        "fk_whatsapp_outbound_invoice", "whatsapp_outbound", "invoice", ["invoice_id"], ["id"], ondelete="CASCADE"
    )
    op.create_index("ix_whatsapp_outbound_invoice_id", "whatsapp_outbound", ["invoice_id"])


def downgrade() -> None:
    connection = op.get_bind()
    standalone = connection.execute(
        sa.text("SELECT count(*) FROM whatsapp_outbound WHERE inbound_key IS NULL")
    ).scalar()
    if standalone:
        raise RuntimeError(
            "Archive standalone invoice deliveries before downgrading; no delivery records were deleted."
        )
    op.drop_index("ix_whatsapp_outbound_invoice_id", table_name="whatsapp_outbound")
    op.drop_constraint("fk_whatsapp_outbound_invoice", "whatsapp_outbound", type_="foreignkey")
    op.drop_column("whatsapp_outbound", "status_at")
    op.drop_column("whatsapp_outbound", "invoice_id")
    op.alter_column("whatsapp_outbound", "inbound_key", existing_type=sa.String(64), nullable=False)
