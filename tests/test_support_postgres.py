import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_whatsapp_postgres import merchant
from test_whatsapp_postgres import postgres as postgres

from app.models.support_models import SupportTicket
from app.services.support_incidents import record_incident

pytestmark = pytest.mark.skipif(
    not os.getenv("WHATSAPP_TEST_DATABASE_URL"),
    reason="Requires dedicated PostgreSQL regression database",
)


def test_concurrent_incidents_share_ticket_and_keep_every_occurrence(request):
    sessions, _ = request.getfixturevalue("postgres")
    owner = merchant(sessions, 100000)

    def report(_):
        with sessions() as db:
            return record_incident(
                db, user_id=owner, source="api_error", location="/dashboard/invoices",
            ).id

    with ThreadPoolExecutor(max_workers=8) as pool:
        references = list(pool.map(report, range(8)))
    assert len(set(references)) == 1
    with sessions() as db:
        ticket = db.query(SupportTicket).one()
        assert ticket.owner_user_id == owner
        assert ticket.occurrences == 8


def test_concurrent_different_incidents_cannot_exceed_daily_cap(request):
    sessions, _ = request.getfixturevalue("postgres")
    owner = merchant(sessions, 100000)

    def report(section):
        with sessions() as db:
            ticket = record_incident(
                db, user_id=owner, source="api_error", location=f"/dashboard/{section}",
            )
            return ticket.id if ticket else None

    sections = ["invoices", "billing", "settings", "inventory", "collections", "analytics", "expenses", "tax"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        references = list(pool.map(report, sections))
    assert sum(reference is not None for reference in references) == 5
    with sessions() as db:
        assert db.query(SupportTicket).count() == 5
