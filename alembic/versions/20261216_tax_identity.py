"""Annual tax declarations separate from legacy profile defaults."""

import sqlalchemy as sa

from alembic import op

revision = "20261216_tax_identity"
down_revision = "20261215_crypto_checkout"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("monthly_tax_reports", sa.Column("pdf_basis_totals", sa.String(128)))
    op.add_column("monthly_tax_reports", sa.Column("regime", sa.String(10)))
    op.add_column("monthly_tax_reports", sa.Column("cit_mode", sa.String(10)))
    op.create_table(
        "annual_tax_identity",
        sa.Column("user_id", sa.Integer, sa.ForeignKey("user.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("year", sa.Integer, primary_key=True),
        sa.Column("entity", sa.String(20), nullable=False),
        sa.Column("external_turnover", sa.Numeric(18, 2)),
        sa.Column("declared_turnover", sa.Numeric(18, 2)),
        sa.Column("fixed_assets", sa.Numeric(18, 2)),
        sa.Column("professional_services", sa.Boolean),
        sa.Column("confirmed_size", sa.String(20)),
    )


def downgrade() -> None:
    op.drop_column("monthly_tax_reports", "pdf_basis_totals")
    op.drop_column("monthly_tax_reports", "cit_mode")
    op.drop_column("monthly_tax_reports", "regime")
    op.drop_table("annual_tax_identity")
