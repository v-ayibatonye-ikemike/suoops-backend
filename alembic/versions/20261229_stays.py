"""Stays (date bookings of shortlet units / hotel rooms), iCal sync, caution fees and business niche."""

import sqlalchemy as sa

from alembic import op

revision = "20261229_stays"
down_revision = "20261229_pending_phone"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)

_PRODUCT_COLUMNS = (
    ("units_available", sa.Integer()),
    ("weekend_price", sa.Numeric(15, 2)),
    ("min_nights", sa.Integer()),
    ("max_nights", sa.Integer()),
    ("max_guests", sa.Integer()),
    ("check_in_time", sa.String(5)),
    ("check_out_time", sa.String(5)),
    ("caution_fee", sa.Numeric(15, 2)),
    ("cleaning_fee", sa.Numeric(15, 2)),
    ("house_rules", sa.Text()),
    ("stay_address", sa.String(300)),
    ("stay_directions", sa.Text()),
    ("stay_ical_token", sa.String(64)),
)


def upgrade() -> None:
    for name, type_ in _PRODUCT_COLUMNS:
        op.add_column("product", sa.Column(name, type_, nullable=True))
    op.create_index("ix_product_stay_ical_token", "product", ["stay_ical_token"], unique=True)
    op.add_column("invoice", sa.Column("caution_amount", sa.Numeric(18, 2), nullable=True))
    op.add_column("user", sa.Column("business_niche", sa.String(20), nullable=True))
    op.add_column("user", sa.Column("business_niche_confirmed_at", _TS, nullable=True))

    op.create_table(
        "stay_calendar_source",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("product.id", ondelete="CASCADE"), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("label", sa.String(60), nullable=True),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
        sa.Column("last_synced_at", _TS, nullable=True),
        sa.Column("last_attempt_at", _TS, nullable=True),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column("event_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_index("ix_stay_calendar_source_user_id", "stay_calendar_source", ["user_id"])
    op.create_index("ix_stay_calendar_source_product_id", "stay_calendar_source", ["product_id"])

    op.create_table(
        "stay_booking",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("product.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "request_id", sa.Integer(), sa.ForeignKey("storefront_request.id", ondelete="CASCADE"),
            nullable=True, unique=True,
        ),
        sa.Column("check_in", sa.Date(), nullable=False),
        sa.Column("check_out", sa.Date(), nullable=False),
        sa.Column("guests", sa.Integer(), nullable=False),
        sa.Column("units", sa.Integer(), nullable=False),
        sa.Column("nightly", sa.JSON(), nullable=False),
        sa.Column("nights_total", sa.Numeric(18, 2), nullable=False),
        sa.Column("cleaning_fee", sa.Numeric(18, 2), nullable=False),
        sa.Column("caution_fee", sa.Numeric(18, 2), nullable=False),
        sa.Column("status", sa.String(12), server_default="active", nullable=False),
        sa.Column("source", sa.String(10), server_default="store", nullable=False),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
        sa.Column("held_at", _TS, nullable=False),
        sa.Column("secured_at", _TS, nullable=True),
        sa.Column("overbooked_at", _TS, nullable=True),
        sa.Column("caution_status", sa.String(16), nullable=True),
        sa.Column("caution_deducted", sa.Numeric(18, 2), nullable=True),
        sa.Column("caution_reason", sa.String(300), nullable=True),
        sa.Column("caution_settled_at", _TS, nullable=True),
        *(sa.Column(name, _TS, nullable=True) for name in (
            "ack_sent_at", "hold_reminder_sent_at", "checkin_pack_sent_at", "pre_arrival_sent_at",
            "checkout_reminder_sent_at", "thanks_sent_at", "caution_reminder_sent_at",
        )),
    )
    op.create_index("ix_stay_booking_user_id", "stay_booking", ["user_id"])
    op.create_index("ix_stay_booking_product_dates", "stay_booking", ["product_id", "check_in", "check_out"])
    op.create_index("ix_stay_booking_owner_dates", "stay_booking", ["user_id", "check_in"])

    op.create_table(
        "stay_block",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("product.id", ondelete="CASCADE"), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("note", sa.String(200), nullable=True),
        sa.Column("units", sa.Integer(), nullable=True),
        sa.Column("uid", sa.String(255), nullable=True),
        sa.Column(
            "source_id", sa.Integer(), sa.ForeignKey("stay_calendar_source.id", ondelete="CASCADE"), nullable=True,
        ),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_stay_block_user_id", "stay_block", ["user_id"])
    op.create_index("ix_stay_block_source_id", "stay_block", ["source_id"])
    op.create_index("ix_stay_block_product_dates", "stay_block", ["product_id", "start_date", "end_date"])


def downgrade() -> None:
    op.drop_table("stay_block")
    op.drop_table("stay_booking")
    op.drop_table("stay_calendar_source")
    op.drop_column("user", "business_niche_confirmed_at")
    op.drop_column("user", "business_niche")
    op.drop_column("invoice", "caution_amount")
    op.drop_index("ix_product_stay_ical_token", table_name="product")
    for name, _ in reversed(_PRODUCT_COLUMNS):
        op.drop_column("product", name)
