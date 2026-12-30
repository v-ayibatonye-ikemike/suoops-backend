"""Production board, cash on delivery, delivery codes and rider settlement."""

import sqlalchemy as sa

from alembic import op

revision = "20261230_board_cod"
down_revision = "20261230_jobcards"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)
_MONEY = sa.Numeric(18, 2)


def _user_fk(ondelete: str = "CASCADE") -> sa.ForeignKey:
    return sa.ForeignKey("user.id", ondelete=ondelete)


def upgrade() -> None:
    op.create_table(
        "ops_settings",
        sa.Column("user_id", sa.Integer(), _user_fk(), primary_key=True),
        sa.Column("at_risk_days", sa.Integer(), server_default="2", nullable=False),
        sa.Column("digest_enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("delivery_code_default", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("digest_sent_on", sa.Date(), nullable=True),
        sa.Column("cod_summary_sent_on", sa.Date(), nullable=True),
        sa.Column("updated_at", _TS, nullable=True),
    )

    op.create_table(
        "board_card",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), _user_fk(), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("ref_id", sa.Integer(), nullable=False),
        sa.Column("assignee_user_id", sa.Integer(), _user_fk("SET NULL"), nullable=True),
        sa.Column("stage", sa.String(16), nullable=True),
        sa.Column("due_at", _TS, nullable=True),
        sa.Column("updated_at", _TS, nullable=False),
        sa.UniqueConstraint("user_id", "kind", "ref_id", name="uq_board_card_item"),
    )
    op.create_index("ix_board_card_assignee", "board_card", ["user_id", "assignee_user_id"])

    op.create_table(
        "dispatch_merchant",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), _user_fk(), nullable=False),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customer.id", ondelete="CASCADE"), nullable=False),
        sa.Column("pickup_address", sa.String(200), nullable=True),
        sa.Column("default_fee", _MONEY, nullable=True),
        sa.Column("auto_invoice", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("auto_invoiced_through", sa.Date(), nullable=True),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("user_id", "customer_id", name="uq_dispatch_merchant_customer"),
    )
    op.create_index("ix_dispatch_merchant_user_id", "dispatch_merchant", ["user_id"])

    op.create_table(
        "delivery_cash",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "request_id",
            sa.Integer(),
            sa.ForeignKey("storefront_request.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("user_id", sa.Integer(), _user_fk(), nullable=False),
        sa.Column(
            "merchant_id", sa.Integer(), sa.ForeignKey("dispatch_merchant.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("cod_amount", _MONEY, nullable=True),
        sa.Column("delivery_fee", _MONEY, nullable=True),
        sa.Column("collected_amount", _MONEY, nullable=True),
        sa.Column("collected_method", sa.String(10), nullable=True),
        sa.Column("collected_at", _TS, nullable=True),
        sa.Column("collected_rider_name", sa.String(100), nullable=True),
        sa.Column("collected_rider_phone", sa.String(20), nullable=True),
        sa.Column("recorded_payment", _MONEY, nullable=True),
        sa.Column("fee_invoice_key", sa.String(64), nullable=True),
        sa.Column("cod_invoice_key", sa.String(64), nullable=True),
        sa.Column("code_hash", sa.String(64), nullable=True),
        sa.Column("code_failures", sa.Integer(), server_default="0", nullable=False),
        sa.Column("code_sent_at", _TS, nullable=True),
        sa.Column("code_verified_at", _TS, nullable=True),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_delivery_cash_owner_collected", "delivery_cash", ["user_id", "collected_at"])
    op.create_index("ix_delivery_cash_merchant", "delivery_cash", ["user_id", "merchant_id", "created_at"])

    op.create_table(
        "rider_handover",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), _user_fk(), nullable=False),
        sa.Column("rider_key", sa.String(110), nullable=False),
        sa.Column("rider_name", sa.String(100), nullable=True),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("amount", _MONEY, nullable=False),
        sa.Column("method", sa.String(10), nullable=False),
        sa.Column("note", sa.String(200), nullable=True),
        sa.Column("recorded_by_user_id", sa.Integer(), _user_fk("SET NULL"), nullable=True),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_rider_handover_owner_day", "rider_handover", ["user_id", "day"])


def downgrade() -> None:
    op.drop_index("ix_rider_handover_owner_day", table_name="rider_handover")
    op.drop_table("rider_handover")
    op.drop_index("ix_delivery_cash_merchant", table_name="delivery_cash")
    op.drop_index("ix_delivery_cash_owner_collected", table_name="delivery_cash")
    op.drop_table("delivery_cash")
    op.drop_index("ix_dispatch_merchant_user_id", table_name="dispatch_merchant")
    op.drop_table("dispatch_merchant")
    op.drop_index("ix_board_card_assignee", table_name="board_card")
    op.drop_table("board_card")
    op.drop_table("ops_settings")
