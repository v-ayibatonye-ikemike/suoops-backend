"""Appointment reminders, self-service reschedule/cancel policy and rebooking nudges."""

import sqlalchemy as sa

from alembic import op

revision = "20261230_reminders"
down_revision = "20261230_board_cod"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)
_REQUEST_TIMES = (
    "appt_day_before_sent_at",
    "appt_soon_sent_at",
    "appt_seller_alerted_at",
    "appt_confirmed_at",
    "appt_cancelled_at",
    "appt_no_show_at",
    "rebook_nudge_sent_at",
)


def upgrade() -> None:
    op.add_column("user", sa.Column("appt_reminders_enabled", sa.Boolean(), server_default="true", nullable=False))
    op.add_column("user", sa.Column("reschedule_cutoff_hours", sa.Integer(), server_default="24", nullable=False))
    op.add_column("user", sa.Column("max_reschedules", sa.Integer(), server_default="1", nullable=False))
    op.add_column("user", sa.Column("cancellation_policy", sa.String(500), nullable=True))
    op.add_column("user", sa.Column("cancel_keeps_deposit", sa.Boolean(), server_default="true", nullable=False))
    for name in _REQUEST_TIMES:
        op.add_column("storefront_request", sa.Column(name, _TS, nullable=True))
    op.add_column(
        "storefront_request",
        sa.Column("appt_reschedule_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "storefront_request",
        sa.Column("rebook_opt_out", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column("product", sa.Column("rebook_after_weeks", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("product", "rebook_after_weeks")
    op.drop_column("storefront_request", "rebook_opt_out")
    op.drop_column("storefront_request", "appt_reschedule_count")
    for name in reversed(_REQUEST_TIMES):
        op.drop_column("storefront_request", name)
    for name in (
        "cancel_keeps_deposit",
        "cancellation_policy",
        "max_reschedules",
        "reschedule_cutoff_hours",
        "appt_reminders_enabled",
    ):
        op.drop_column("user", name)
