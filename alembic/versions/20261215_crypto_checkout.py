"""Support Bitcoin addresses; the existing reservation reference binds the coin."""

import sqlalchemy as sa
from alembic import op

revision = "20261215_crypto_checkout"
down_revision = "20261215_usdt_invoice"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("bitnob_live_checkout", "address", existing_type=sa.String(42), type_=sa.String(90))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT count(*) FROM invoice WHERE bitnob_checkout_reference IS NOT NULL "
        "AND bitnob_checkout_reference NOT LIKE 'SUOOPS-USDT-%'"
    )) or op.get_bind().scalar(sa.text(
        "SELECT count(*) FROM bitnob_live_checkout WHERE length(address)>42 OR reference NOT LIKE 'SUOOPS-USDT-%'"
    )):
        raise RuntimeError("Multi-asset reservations cannot be processed by a USDT-only release.")
    op.alter_column("bitnob_live_checkout", "address", existing_type=sa.String(90), type_=sa.String(42))
