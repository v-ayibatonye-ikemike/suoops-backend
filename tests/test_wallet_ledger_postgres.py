"""The wallet ledger stays exact under concurrent debits on real PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_whatsapp_postgres import merchant
from test_whatsapp_postgres import postgres as postgres

from app.core.exceptions import InvoiceBalanceExhaustedError
from app.models.integrity_models import WalletEntry
from app.models.models import User
from app.services import financial_integrity
from app.services.invoice_service import build_invoice_service

pytestmark = pytest.mark.skipif(
    not os.getenv("WHATSAPP_TEST_DATABASE_URL"),
    reason="Requires dedicated PostgreSQL regression database",
)


def test_parallel_invoice_fees_match_the_ledger_exactly(request):
    sessions, _ = request.getfixturevalue("postgres")
    owner = merchant(sessions, 5000 * 5)
    workers = 8
    barrier = Barrier(workers)

    def create(index):
        barrier.wait()
        with sessions() as db:
            try:
                build_invoice_service(db).create_invoice(owner, {
                    "invoice_type": "revenue", "amount": 5000, "currency": "NGN",
                    "customer_name": f"Buyer {index}", "customer_phone": f"+23480100000{index:02d}",
                    "lines": [{"description": f"Order {index}", "quantity": 1, "unit_price": 5000}],
                })
                return True
            except InvoiceBalanceExhaustedError:
                return False

    with ThreadPoolExecutor(workers) as pool:
        created = sum(pool.map(create, range(workers)))

    with sessions() as db:
        balance = db.get(User, owner).wallet_balance_kobo
        kinds = [kind for (kind,) in db.query(WalletEntry.kind).filter_by(user_id=owner)]
        assert created == 5 and balance == 0
        assert kinds.count("invoice_fee") == 5 and "unattributed" not in kinds
        assert financial_integrity.reconcile(db) == []
