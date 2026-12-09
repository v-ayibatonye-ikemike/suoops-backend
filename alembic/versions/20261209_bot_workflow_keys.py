"""Keep confirmed WhatsApp supplier and purchase creation retry-safe."""

import sqlalchemy as sa

from alembic import op

revision = "20261209_bot_workflow_keys"
down_revision = "20261209_purchase_expense"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("supplier", "purchase_order"):
        op.add_column(table, sa.Column("source_message_key", sa.String(128), nullable=True))
        op.create_unique_constraint(f"uq_{table}_source_message", table, ["user_id", "source_message_key"])


def downgrade() -> None:
    for table in ("purchase_order", "supplier"):
        op.drop_constraint(f"uq_{table}_source_message", table, type_="unique")
        op.drop_column(table, "source_message_key")
