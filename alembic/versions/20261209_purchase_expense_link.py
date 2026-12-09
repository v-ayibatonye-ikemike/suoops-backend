"""Link purchase orders to existing expense invoices without duplicating spending."""

import sqlalchemy as sa

from alembic import op

revision = "20261209_purchase_expense"
down_revision = "20261208_smart_support"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("purchase_order", sa.Column("expense_invoice_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_purchase_order_expense_invoice", "purchase_order", "invoice",
        ["expense_invoice_id"], ["id"], ondelete="SET NULL",
    )
    op.create_unique_constraint("uq_purchase_order_expense_invoice", "purchase_order", ["expense_invoice_id"])


def downgrade() -> None:
    op.drop_constraint("uq_purchase_order_expense_invoice", "purchase_order", type_="unique")
    op.drop_constraint("fk_purchase_order_expense_invoice", "purchase_order", type_="foreignkey")
    op.drop_column("purchase_order", "expense_invoice_id")
