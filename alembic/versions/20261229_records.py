"""Link expenses to the sale/order they were spent on (profit per order)."""

import sqlalchemy as sa

from alembic import op

revision = "20261229_records"
down_revision = "20261222_announcements"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("cost_for_invoice_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_invoice_cost_for_invoice", "invoice", "invoice", ["cost_for_invoice_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index("ix_invoice_cost_for_invoice_id", "invoice", ["cost_for_invoice_id"])


def downgrade() -> None:
    op.drop_index("ix_invoice_cost_for_invoice_id", table_name="invoice")
    op.drop_constraint("fk_invoice_cost_for_invoice", "invoice", type_="foreignkey")
    op.drop_column("invoice", "cost_for_invoice_id")
