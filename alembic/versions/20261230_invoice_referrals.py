"""Invoice-fee referral rewards: influencer activation bonus + fee share, two-sided wallet credit.

Additive only: existing referral codes, referrals, rewards and payouts are untouched.
Also splits the wallet into real money vs promo credit (``user.wallet_promo_kobo``;
existing balances are treated as real) so rewards are only paid on real fees, and stamps
existing referrals as already paid/activated so only new referrals earn the new rewards.
"""

import sqlalchemy as sa

from alembic import op

revision = "20261230_invoice_referrals"
down_revision = "20261230_options"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column(
        "referral_code", sa.Column("activation_bonus_naira", sa.Integer(), nullable=False, server_default="300"),
    )
    op.add_column(
        "referral_code", sa.Column("activation_invoice_count", sa.Integer(), nullable=False, server_default="5"),
    )
    op.add_column("referral_code", sa.Column("fee_share_pct", sa.Integer(), nullable=False, server_default="10"))
    op.add_column("referral_code", sa.Column("fee_share_months", sa.Integer(), nullable=False, server_default="6"))

    op.add_column("referral", sa.Column("first_paid_invoice_at", _TS, nullable=True))
    op.add_column("referral", sa.Column("activated_at", _TS, nullable=True))
    op.add_column(
        "referral", sa.Column("referrer_credit_kobo", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "referral", sa.Column("business_credit_kobo", sa.BigInteger(), nullable=False, server_default="0"),
    )

    op.add_column("referral_reward", sa.Column("amount_kobo", sa.BigInteger(), nullable=True))
    op.add_column(
        "referral_reward",
        sa.Column("referred_user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("referral_reward", sa.Column("idempotency_key", sa.String(120), nullable=True))
    op.create_index("ix_referral_reward_referred_user_id", "referral_reward", ["referred_user_id"])
    op.create_unique_constraint("uq_referral_reward_idempotency_key", "referral_reward", ["idempotency_key"])

    op.create_table(
        "referral_fee_event",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "referral_id", sa.Integer(), sa.ForeignKey("referral.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("referred_user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("invoice_ref", sa.String(64), nullable=False),
        sa.Column("fee_kobo", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("real_fee_kobo", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("reversed_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("referred_user_id", "invoice_ref", name="uq_referral_fee_event_invoice"),
    )
    op.create_index("ix_referral_fee_event_referral_id", "referral_fee_event", ["referral_id"])
    op.create_index("ix_referral_fee_event_referred_user_id", "referral_fee_event", ["referred_user_id"])

    op.add_column("user", sa.Column("wallet_promo_kobo", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("wallet_entry", sa.Column("promo_kobo", sa.BigInteger(), nullable=False, server_default="0"))

    # Legacy referrals must never earn the new rewards (two-sided credit / activation / fee share).
    op.execute(
        "UPDATE referral SET first_paid_invoice_at = CURRENT_TIMESTAMP, activated_at = CURRENT_TIMESTAMP"
    )


def downgrade() -> None:
    op.drop_column("wallet_entry", "promo_kobo")
    op.drop_column("user", "wallet_promo_kobo")
    op.drop_index("ix_referral_fee_event_referred_user_id", table_name="referral_fee_event")
    op.drop_index("ix_referral_fee_event_referral_id", table_name="referral_fee_event")
    op.drop_table("referral_fee_event")
    op.drop_constraint("uq_referral_reward_idempotency_key", "referral_reward", type_="unique")
    op.drop_index("ix_referral_reward_referred_user_id", table_name="referral_reward")
    op.drop_column("referral_reward", "idempotency_key")
    op.drop_column("referral_reward", "referred_user_id")
    op.drop_column("referral_reward", "amount_kobo")
    for col in ("business_credit_kobo", "referrer_credit_kobo", "activated_at", "first_paid_invoice_at"):
        op.drop_column("referral", col)
    for col in ("fee_share_months", "fee_share_pct", "activation_invoice_count", "activation_bonus_naira"):
        op.drop_column("referral_code", col)
