"""Hotels: rooms and housekeeping, front desk, guest register, guest flags, nightly report,
plus shortlet add-ons (price rules, long-stay discounts, balance terms, guest ID check)."""

import sqlalchemy as sa

from alembic import op

revision = "20261230_hotel"
down_revision = "20261230_reminders"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)

_BOOKING_COLUMNS = (
    ("checked_in_at", _TS),
    ("checked_out_at", _TS),
    ("id_status", sa.String(12)),
    ("id_file_key", sa.String(300)),
    ("id_file_type", sa.String(40)),
    ("id_uploaded_at", _TS),
    ("id_reviewed_at", _TS),
    ("id_note", sa.String(200)),
    ("id_request_sent_at", _TS),
    ("balance_nudge_sent_at", _TS),
    ("balance_reminder_sent_at", _TS),
    ("balance_overdue_sent_at", _TS),
    ("balance_auto_at", _TS),
    ("balance_waived_at", _TS),
    ("extra_invoice_ids", sa.JSON()),
)


def _user_fk(name: str, ondelete: str = "CASCADE", nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.Integer(), sa.ForeignKey("user.id", ondelete=ondelete), nullable=nullable)


def upgrade() -> None:
    for name, type_ in _BOOKING_COLUMNS:
        op.add_column("stay_booking", sa.Column(name, type_, nullable=True))

    op.create_table(
        "stay_room",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_fk("user_id"),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("product.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(20), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="ready"),
        sa.Column("out_of_order_reason", sa.String(200)),
        sa.Column("out_of_order_from", sa.Date()),
        sa.Column("out_of_order_until", sa.Date()),
        sa.Column("status_updated_at", _TS),
        _user_fk("status_updated_by", "SET NULL", True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("product_id", "name", name="uq_stay_room_product_name"),
    )
    op.create_index("ix_stay_room_user_id", "stay_room", ["user_id"])
    op.create_index("ix_stay_room_product_id", "stay_room", ["product_id"])

    op.create_table(
        "stay_booking_room",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_fk("user_id"),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("stay_booking.id", ondelete="CASCADE"), nullable=False),
        sa.Column("room_id", sa.Integer(), sa.ForeignKey("stay_room.id", ondelete="CASCADE"), nullable=False),
        sa.Column("assigned_at", _TS, nullable=False),
        _user_fk("assigned_by", "SET NULL", True),
        sa.UniqueConstraint("booking_id", "room_id", name="uq_stay_booking_room"),
    )
    op.create_index("ix_stay_booking_room_user_id", "stay_booking_room", ["user_id"])
    op.create_index("ix_stay_booking_room_booking_id", "stay_booking_room", ["booking_id"])
    op.create_index("ix_stay_booking_room_room_id", "stay_booking_room", ["room_id"])

    op.create_table(
        "stay_unit_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_fk("user_id"),
        sa.Column(
            "product_id", sa.Integer(), sa.ForeignKey("product.id", ondelete="CASCADE"), nullable=False, unique=True,
        ),
        sa.Column("price_rules", sa.JSON(), nullable=False),
        sa.Column("long_stay_discounts", sa.JSON(), nullable=False),
        sa.Column("deposit_percent", sa.Integer()),
        sa.Column("balance_due_hours", sa.Integer()),
        sa.Column("require_guest_id", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_stay_unit_settings_user_id", "stay_unit_settings", ["user_id"])

    op.create_table(
        "stay_guest_register",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_fk("user_id"),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("stay_booking.id", ondelete="SET NULL")),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("product.id", ondelete="SET NULL")),
        sa.Column("room_id", sa.Integer(), sa.ForeignKey("stay_room.id", ondelete="SET NULL")),
        sa.Column("full_name", sa.String(120), nullable=False),
        sa.Column("phone", sa.String(24)),
        sa.Column("id_type", sa.String(20), nullable=False),
        sa.Column("id_number_enc", sa.Text()),
        sa.Column("id_photo_key", sa.String(300)),
        sa.Column("id_photo_type", sa.String(40)),
        sa.Column("nationality", sa.String(60)),
        sa.Column("arriving_from", sa.String(120)),
        sa.Column("next_destination", sa.String(120)),
        sa.Column("guests_count", sa.Integer(), nullable=False),
        sa.Column("arrival_date", sa.Date(), nullable=False),
        sa.Column("departure_date", sa.Date()),
        sa.Column("signature_name", sa.String(120)),
        sa.Column("consent_at", _TS, nullable=False),
        _user_fk("created_by", "SET NULL", True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_stay_guest_register_user_id", "stay_guest_register", ["user_id"])
    op.create_index("ix_stay_guest_register_booking_id", "stay_guest_register", ["booking_id"])
    op.create_index("ix_stay_guest_register_owner_arrival", "stay_guest_register", ["user_id", "arrival_date"])

    op.create_table(
        "stay_guest_flag",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_fk("user_id"),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("stay_booking.id", ondelete="SET NULL")),
        sa.Column("guest_name", sa.String(120)),
        sa.Column("phone_digits", sa.String(20)),
        sa.Column("email", sa.String(255)),
        sa.Column("reason", sa.String(20), nullable=False),
        sa.Column("note", sa.String(500)),
        _user_fk("created_by", "SET NULL", True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_stay_guest_flag_owner_phone", "stay_guest_flag", ["user_id", "phone_digits"])
    op.create_index("ix_stay_guest_flag_owner_email", "stay_guest_flag", ["user_id", "email"])

    op.create_table(
        "stay_housekeeping_task",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_fk("user_id"),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("product.id", ondelete="CASCADE"), nullable=False),
        sa.Column("room_id", sa.Integer(), sa.ForeignKey("stay_room.id", ondelete="SET NULL")),
        sa.Column("booking_id", sa.Integer(), sa.ForeignKey("stay_booking.id", ondelete="SET NULL"), unique=True),
        sa.Column("status", sa.String(10), nullable=False, server_default="open"),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("done_at", _TS),
        _user_fk("done_by", "SET NULL", True),
    )
    op.create_index("ix_stay_housekeeping_owner_status", "stay_housekeeping_task", ["user_id", "status"])

    op.create_table(
        "stay_nightly_report",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_fk("user_id"),
        sa.Column("report_date", sa.Date(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("sent_at", _TS),
        sa.UniqueConstraint("user_id", "report_date", name="uq_stay_nightly_report"),
    )


def downgrade() -> None:
    op.drop_table("stay_nightly_report")
    op.drop_index("ix_stay_housekeeping_owner_status", table_name="stay_housekeeping_task")
    op.drop_table("stay_housekeeping_task")
    op.drop_index("ix_stay_guest_flag_owner_email", table_name="stay_guest_flag")
    op.drop_index("ix_stay_guest_flag_owner_phone", table_name="stay_guest_flag")
    op.drop_table("stay_guest_flag")
    op.drop_index("ix_stay_guest_register_owner_arrival", table_name="stay_guest_register")
    op.drop_index("ix_stay_guest_register_booking_id", table_name="stay_guest_register")
    op.drop_index("ix_stay_guest_register_user_id", table_name="stay_guest_register")
    op.drop_table("stay_guest_register")
    op.drop_index("ix_stay_unit_settings_user_id", table_name="stay_unit_settings")
    op.drop_table("stay_unit_settings")
    op.drop_index("ix_stay_booking_room_room_id", table_name="stay_booking_room")
    op.drop_index("ix_stay_booking_room_booking_id", table_name="stay_booking_room")
    op.drop_index("ix_stay_booking_room_user_id", table_name="stay_booking_room")
    op.drop_table("stay_booking_room")
    op.drop_index("ix_stay_room_product_id", table_name="stay_room")
    op.drop_index("ix_stay_room_user_id", table_name="stay_room")
    op.drop_table("stay_room")
    for name, _ in reversed(_BOOKING_COLUMNS):
        op.drop_column("stay_booking", name)
