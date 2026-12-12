"""Persist paid merchant identity attempts and independently reviewed eligibility."""

import sqlalchemy as sa

from alembic import op

revision = "20261212_merchant_verification"
down_revision = "20261212_online_collection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "merchant_verifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("reference", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("provider_id", sa.String(100), unique=True),
        sa.Column("flow_id", sa.String(100), nullable=False),
        sa.Column("encrypted_name", sa.Text(), nullable=False),
        sa.Column("encrypted_url", sa.Text()),
        sa.Column("business_rc", sa.String(20), nullable=False),
        sa.Column("business_name", sa.String(200), nullable=False),
        sa.Column("payout_fingerprint", sa.String(64), nullable=False),
        sa.Column("consent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fee_reserved_kobo", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("fee_charged_kobo", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("provider_status", sa.String(24)),
        sa.Column("provider_outcome", sa.String(32)),
        sa.Column("provider_updated_at", sa.DateTime(timezone=True)),
        sa.Column("identity_verified_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("reviewed_by", sa.Integer(), sa.ForeignKey("admin_users.id")),
        sa.Column("review_reference", sa.String(200)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_merchant_verifications_user_id", "merchant_verifications", ["user_id"])


def downgrade() -> None:
    op.drop_table("merchant_verifications")
