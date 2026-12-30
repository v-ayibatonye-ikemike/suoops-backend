"""Job cards (intake log with stages, photos and a customer status link) and quotes."""

import sqlalchemy as sa

from alembic import op

revision = "20261230_jobcards"
down_revision = "20261229_stays"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)


def _user(name: str, *, nullable: bool = False, ondelete: str = "CASCADE") -> sa.Column:
    return sa.Column(name, sa.Integer(), sa.ForeignKey("user.id", ondelete=ondelete), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "job_card",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user("user_id"),
        sa.Column("tag_number", sa.Integer(), nullable=False),
        sa.Column("customer_name", sa.String(100), nullable=False),
        sa.Column("customer_phone", sa.String(20), nullable=True),
        sa.Column("customer_email", sa.String(255), nullable=True),
        sa.Column("contact_key", sa.String(255), nullable=True),
        sa.Column("item_type", sa.String(30), nullable=False),
        sa.Column("item_description", sa.String(200), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=True),
        sa.Column("identifiers", sa.JSON(), nullable=False),
        sa.Column("complaint", sa.Text(), nullable=True),
        sa.Column("condition_notes", sa.Text(), nullable=True),
        sa.Column("promised_date", sa.Date(), nullable=True),
        _user("assigned_user_id", nullable=True, ondelete="SET NULL"),
        sa.Column("status", sa.String(20), server_default="received", nullable=False),
        sa.Column("status_changed_at", _TS, nullable=False),
        sa.Column("public_token", sa.String(64), nullable=False, unique=True),
        sa.Column("ready_notified_at", _TS, nullable=True),
        _user("created_by_user_id", nullable=True, ondelete="SET NULL"),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", _TS, nullable=False),
        sa.UniqueConstraint("user_id", "tag_number", name="uq_job_card_tag"),
    )
    op.create_index("ix_job_card_owner_status", "job_card", ["user_id", "status"])
    op.create_index("ix_job_card_owner_contact", "job_card", ["user_id", "contact_key"])

    op.create_table(
        "job_card_identifier",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("job_card.id", ondelete="CASCADE"), nullable=False),
        _user("user_id"),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("value_key", sa.String(80), nullable=False),
    )
    op.create_index("ix_job_card_identifier_job_id", "job_card_identifier", ["job_id"])
    op.create_index("ix_job_card_identifier_lookup", "job_card_identifier", ["user_id", "value_key"])

    op.create_table(
        "job_card_event",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("job_card.id", ondelete="CASCADE"), nullable=False),
        sa.Column("from_status", sa.String(20), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("note", sa.String(300), nullable=True),
        _user("actor_user_id", nullable=True, ondelete="SET NULL"),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_job_card_event_job_id", "job_card_event", ["job_id"])

    op.create_table(
        "job_card_photo",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("job_card.id", ondelete="CASCADE"), nullable=False),
        _user("user_id"),
        sa.Column("data", sa.Text(), nullable=False),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_job_card_photo_job_id", "job_card_photo", ["job_id"])

    op.create_table(
        "quote",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user("user_id"),
        sa.Column("quote_number", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("job_card.id", ondelete="SET NULL"), nullable=True),
        sa.Column("customer_name", sa.String(100), nullable=False),
        sa.Column("customer_phone", sa.String(20), nullable=True),
        sa.Column("customer_email", sa.String(255), nullable=True),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("lines", sa.JSON(), nullable=False),
        sa.Column("total", sa.Numeric(18, 2), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("valid_until", sa.Date(), nullable=True),
        sa.Column("status", sa.String(12), server_default="draft", nullable=False),
        sa.Column("public_token", sa.String(64), nullable=False, unique=True),
        sa.Column("sent_at", _TS, nullable=True),
        sa.Column("decided_at", _TS, nullable=True),
        sa.Column("decided_by", sa.String(10), nullable=True),
        sa.Column("decision_note", sa.String(300), nullable=True),
        sa.Column("invoice_id", sa.Integer(), sa.ForeignKey("invoice.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "storefront_request_id", sa.Integer(),
            sa.ForeignKey("storefront_request.id", ondelete="SET NULL"), nullable=True,
        ),
        _user("created_by_user_id", nullable=True, ondelete="SET NULL"),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", _TS, nullable=False),
        sa.UniqueConstraint("user_id", "quote_number", name="uq_quote_number"),
    )
    op.create_index("ix_quote_owner_status", "quote", ["user_id", "status"])
    op.create_index("ix_quote_job_id", "quote", ["job_id"])


def downgrade() -> None:
    op.drop_table("quote")
    op.drop_table("job_card_photo")
    op.drop_table("job_card_event")
    op.drop_table("job_card_identifier")
    op.drop_table("job_card")
