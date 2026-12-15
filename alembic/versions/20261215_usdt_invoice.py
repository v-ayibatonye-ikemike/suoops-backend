"""Allow USDT invoice currency without rewriting existing amounts."""

import sqlalchemy as sa
from alembic import op

revision = "20261215_usdt_invoice"
down_revision = "20261215_bitnob_surplus"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("invoice", "currency", existing_type=sa.String(3), type_=sa.String(4))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM invoice WHERE length(currency) > 3")):
        raise RuntimeError("Cannot narrow currency while USDT invoices exist.")
    op.alter_column("invoice", "currency", existing_type=sa.String(4), type_=sa.String(3))
