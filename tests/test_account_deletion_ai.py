import datetime as dt
import importlib.util
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.db.base_class import Base
from app.models.ai_models import (
    AICollectionDraft,
    AICopilotBriefing,
    AIFeedback,
    AIProposedAction,
    AITenantPreference,
    AIUsageEvent,
)
from app.models.models import Customer, Invoice, User
from app.services.account_deletion_service import AccountDeletionService
from tests.test_whatsapp_postgres import DATABASE_URL
from tests.test_whatsapp_postgres import postgres as postgres


@pytest.fixture
def fk_session(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(connection)
        connection.commit()
        with Session(connection) as session:
            monkeypatch.setattr("app.services.account_deletion_service.log_audit_event", Mock())
            yield session
    engine.dispose()


def owner(session, phone="+2348111000001"):
    user = User(name="Owner", phone=phone)
    session.add(user)
    session.commit()
    return user


def briefing(user_id):
    return AICopilotBriefing(
        data_owner_id=user_id,
        briefing_date=dt.date.today(),
        facts_hash="f" * 64,
        headline="Business update",
        summary="Synthetic test briefing",
    )


def test_zero_invoice_account_with_copilot_briefing_can_be_deleted(fk_session):
    user = owner(fk_session)
    user_id = user.id
    fk_session.add(briefing(user_id))
    fk_session.commit()
    AccountDeletionService(fk_session).delete_account(user_id)
    assert fk_session.get(User, user_id) is None
    assert fk_session.query(AICopilotBriefing).count() == 0


@pytest.mark.parametrize("retain_decisions", [False, True])
def test_owned_ai_is_removed_or_anonymized_but_other_business_is_preserved(fk_session, retain_decisions):
    user = owner(fk_session)
    other = owner(fk_session, "+2348111000002")
    user_id, other_id = user.id, other.id
    customer = Customer(name="Test buyer")
    fk_session.add(customer)
    fk_session.flush()
    invoice = Invoice(invoice_id="INV-AI-DELETE", issuer_id=user_id, customer_id=customer.id, amount=1000)
    fk_session.add(invoice)
    fk_session.flush()
    fk_session.add_all(
        [
            briefing(user_id),
            briefing(other_id),
            AIFeedback(data_owner_id=user_id, actor_user_id=user_id, feature="assistant", sentiment="positive"),
            AITenantPreference(data_owner_id=user_id, updated_by_user_id=user_id),
            AIUsageEvent(
                operation_id="usage",
                data_owner_id=user_id,
                actor_user_id=user_id,
                feature="assistant",
                provider="test",
                model="test",
                prompt_version="1",
                status="success",
                input_hash="a" * 64,
                details={"customer_name": "Private buyer"},
            ),
            AIProposedAction(
                public_id="action",
                data_owner_id=user_id,
                proposed_by_user_id=user_id,
                decided_by_user_id=user_id,
                action_type="review",
                title="Review invoice",
                reason="Testing",
                action_url="/dashboard",
                dedupe_key="action",
                payload={"invoice_id": invoice.id},
                status="approved" if retain_decisions else "proposed",
            ),
            AICollectionDraft(
                public_id="draft",
                data_owner_id=user_id,
                created_by_user_id=user_id,
                invoice_id=invoice.id,
                channel="whatsapp",
                recipient_masked="***0002",
                message="Testing",
                priority_score=1,
                priority_level="low",
                explanation="Testing",
                dedupe_key="draft",
                status="sent" if retain_decisions else "draft",
            ),
        ]
    )
    fk_session.commit()
    AccountDeletionService(fk_session).delete_account(user_id)
    assert fk_session.get(User, user_id) is None
    assert fk_session.get(User, other_id) is not None
    assert fk_session.query(AICopilotBriefing).one().data_owner_id == other_id
    assert fk_session.query(AITenantPreference).count() == 0
    usage = fk_session.query(AIUsageEvent).one()
    assert usage.data_owner_id is None and usage.actor_user_id is None
    assert usage.details is None
    assert usage.feature == "assistant"
    feedback = fk_session.query(AIFeedback).one()
    assert feedback.data_owner_id is None and feedback.actor_user_id is None
    assert feedback.comment is None and feedback.context_id is None
    assert feedback.sentiment == "positive"
    if retain_decisions:
        action = fk_session.query(AIProposedAction).one()
        assert action.status == "approved"
        assert action.data_owner_id is None and action.proposed_by_user_id is None
        assert action.decided_by_user_id is None
        assert action.title == "Deleted account action" and action.payload == {}
        draft = fk_session.query(AICollectionDraft).one()
        assert draft.status == "sent"
        assert draft.data_owner_id is None and draft.created_by_user_id is None and draft.invoice_id is None
        assert draft.message == "[removed]" and draft.recipient_masked == "[removed]"
    else:
        assert fk_session.query(AIProposedAction).count() == 0
        assert fk_session.query(AICollectionDraft).count() == 0


def test_deleted_actor_is_anonymized_without_removing_other_business_history(fk_session):
    user = owner(fk_session)
    other = owner(fk_session, "+2348111000002")
    user_id = user.id
    fk_session.add(
        AIFeedback(
            data_owner_id=other.id,
            actor_user_id=user_id,
            feature="assistant",
            sentiment="positive",
        )
    )
    fk_session.commit()
    AccountDeletionService(fk_session).delete_account(user_id)
    assert fk_session.get(User, user_id) is None
    feedback = fk_session.query(AIFeedback).one()
    assert feedback.data_owner_id == other.id
    assert feedback.actor_user_id is None


def test_failure_rolls_back_private_data_removal_and_anonymization(fk_session, monkeypatch):
    user = owner(fk_session)
    user_id = user.id
    fk_session.add_all(
        [
            briefing(user_id),
            AIUsageEvent(
                operation_id="usage",
                data_owner_id=user_id,
                actor_user_id=user_id,
                feature="assistant",
                provider="test",
                model="test",
                prompt_version="1",
                status="success",
                input_hash="a" * 64,
            ),
        ]
    )
    fk_session.commit()
    monkeypatch.setattr(fk_session, "delete", Mock(side_effect=RuntimeError("Deletion interrupted")))
    with pytest.raises(RuntimeError, match="Deletion interrupted"):
        AccountDeletionService(fk_session).delete_account(user_id)
    assert fk_session.get(User, user_id) is not None
    assert fk_session.query(AICopilotBriefing).one().data_owner_id == user_id
    assert fk_session.query(AIUsageEvent).one().data_owner_id == user_id


@pytest.mark.skipif(not DATABASE_URL, reason="Requires dedicated PostgreSQL regression database")
def test_postgres_ai_retention_migration_preserves_rows_and_blocks_lossy_downgrade(request, monkeypatch):
    sessions, engine = request.getfixturevalue("postgres")
    path = Path(__file__).parents[1] / "alembic" / "versions" / "20261208_ai_account_retention.py"
    spec = importlib.util.spec_from_file_location("ai_account_retention_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
    with sessions() as session:
        user = owner(session)
        user_id = user.id
        session.add_all(
            [
                briefing(user_id),
                AIUsageEvent(
                    operation_id="pg-usage",
                    data_owner_id=user_id,
                    actor_user_id=user_id,
                    feature="assistant",
                    provider="test",
                    model="test",
                    prompt_version="1",
                    status="success",
                    input_hash="a" * 64,
                    estimated_cost_usd=Decimal("0.125"),
                ),
            ]
        )
        session.commit()
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        columns = {column["name"]: column for column in inspect(connection).get_columns("ai_usage_event")}
        assert columns["data_owner_id"]["nullable"] is True
        references = inspect(connection).get_foreign_keys("ai_usage_event")
        owner_fk = next(reference for reference in references if reference["constrained_columns"] == ["data_owner_id"])
        assert owner_fk["options"]["ondelete"] == "SET NULL"
    monkeypatch.setattr("app.services.account_deletion_service.log_audit_event", Mock())
    with sessions() as session:
        AccountDeletionService(session).delete_account(user_id)
        usage = session.query(AIUsageEvent).one()
        assert usage.data_owner_id is None and usage.actor_user_id is None
        assert usage.estimated_cost_usd == Decimal("0.125")
        assert session.query(AICopilotBriefing).count() == 0
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="Archive anonymized AI audit"):
                migration.downgrade()
        assert "data_owner_id" in {column["name"] for column in inspect(connection).get_columns("ai_usage_event")}
