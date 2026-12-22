"""Allow anonymized AI audit metadata to outlive deleted accounts."""

import sqlalchemy as sa

from alembic import op

revision = "20261208_ai_account_retention"
down_revision = "20261208_invoice_delivery"
branch_labels = None
depends_on = None

REFERENCES = (
    ("ai_usage_event", "data_owner_id", False, None),
    ("ai_usage_event", "actor_user_id", True, None),
    ("ai_tenant_preference", "updated_by_user_id", False, None),
    ("ai_feedback", "data_owner_id", False, "CASCADE"),
    ("ai_feedback", "actor_user_id", False, None),
    ("ai_proposed_action", "data_owner_id", False, None),
    ("ai_proposed_action", "proposed_by_user_id", False, None),
    ("ai_proposed_action", "decided_by_user_id", True, None),
    ("ai_collection_draft", "data_owner_id", False, None),
    ("ai_collection_draft", "created_by_user_id", False, None),
    ("ai_collection_draft", "invoice_id", False, "CASCADE"),
)


def _replace_reference(table: str, column: str, *, nullable: bool, ondelete: str | None) -> None:
    references = [
        reference
        for reference in sa.inspect(op.get_bind()).get_foreign_keys(table)
        if reference["constrained_columns"] == [column]
    ]
    if len(references) != 1 or not references[0]["name"]:
        raise RuntimeError(
            f"Expected one named foreign key for {table}.{column}; no changes applied to this reference."
        )
    reference = references[0]
    op.drop_constraint(reference["name"], table, type_="foreignkey")
    op.alter_column(table, column, existing_type=sa.Integer(), nullable=nullable)
    op.create_foreign_key(
        reference["name"],
        table,
        reference["referred_table"],
        [column],
        reference["referred_columns"],
        ondelete=ondelete,
    )


def upgrade() -> None:
    for table, column, _, _ in REFERENCES:
        _replace_reference(table, column, nullable=True, ondelete="CASCADE" if column == "invoice_id" else "SET NULL")


def downgrade() -> None:
    connection = op.get_bind()
    for name, column, was_nullable, _ in REFERENCES:
        if not was_nullable:
            table = sa.table(name, sa.column(column))
            count = connection.execute(
                sa.select(sa.func.count()).select_from(table).where(table.c[column].is_(None))
            ).scalar_one()
            if count:
                raise RuntimeError("Archive anonymized AI audit records before downgrading; no records were deleted.")
    for table, column, was_nullable, ondelete in reversed(REFERENCES):
        _replace_reference(table, column, nullable=was_nullable, ondelete=ondelete)
