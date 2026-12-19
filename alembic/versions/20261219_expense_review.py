"""Hold high-value expenses until independent confirmation."""

import sqlalchemy as sa

from alembic import op

revision = "20261219_expense_review"
down_revision = "20261217_online_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoice", sa.Column("expense_verification_status", sa.String(24)))
    op.add_column("invoice", sa.Column("expense_supplier_email", sa.String(255)))
    op.add_column("invoice", sa.Column("expense_confirmation_expires", sa.DateTime(timezone=True)))
    for name in ("expense_evidence_digest", "expense_reference_digest", "expense_confirmation_digest"):
        op.add_column("invoice", sa.Column(name, sa.String(64)))
        op.create_index(f"uq_invoice_{name}", "invoice", [name], unique=True)


def downgrade() -> None:
    raise RuntimeError("Do not discard pending expense evidence. Use a forward migration.")
