"""Log concierge setup done by SuoOps admins on behalf of a business."""

import sqlalchemy as sa

from alembic import op

revision = "20261221_concierge_log"
down_revision = "20261220_part_payments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "concierge_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("admin_id", sa.Integer(), sa.ForeignKey("admin_users.id", ondelete="SET NULL")),
        sa.Column("admin_email", sa.String(255), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_concierge_log_user_id", "concierge_log", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_concierge_log_user_id", table_name="concierge_log")
    op.drop_table("concierge_log")
