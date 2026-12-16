import datetime as dt
from unittest.mock import patch

import httpx
import pytest

from app.core.config import settings
from app.services.collections.base import CollectionError
from app.services.paystack_settlements import settled_charges

DAY = dt.date(2026, 12, 1)
SETTLEMENT = {"id": 42, "domain": "live", "currency": "NGN", "status": "success"}
CHARGE = {**SETTLEMENT, "id": 17, "reference": "INVPAY-example", "amount": 56000}


def page(rows, number=1, count=1):
    return httpx.Response(
        200, request=httpx.Request("GET", "https://api.paystack.co/settlement"),
        json={"status": True, "data": rows, "meta": {"page": number, "pageCount": count}},
    )


@pytest.fixture
def get(monkeypatch):
    monkeypatch.setattr(settings, "PAYSTACK_SECRET", "fixture")
    with patch("app.services.paystack_settlements.paystack_client") as client:
        yield client.return_value.__enter__.return_value.get


def test_main_account_and_both_page_levels(get):
    get.side_effect = [
        page([{**SETTLEMENT, "status": "pending"}], 1, 2), page([SETTLEMENT], 2, 2),
        page([{**CHARGE, "domain": "test"}], 1, 2), page([CHARGE], 2, 2),
    ]
    assert settled_charges(DAY, DAY) == {("INVPAY-example", "17", 56000): 42}
    assert get.call_args_list[0].kwargs["params"]["subaccount"] == "none"
    assert get.call_args.args[0].endswith("/settlement/42/transactions")
    assert [c.kwargs["params"]["page"] for c in get.call_args_list] == [1, 2, 1, 2]


@pytest.mark.parametrize("change", [
    {"currency": "USD"}, {"status": "reversed"}, {"split": {"id": 2}},
    {"subaccount": {"id": 1}}, {"amount": None}, {"id": None},
])
def test_invalid_charge_excluded(get, change):
    get.side_effect = [page([SETTLEMENT]), page([{**CHARGE, **change}])]
    assert not settled_charges(DAY, DAY)


def test_customer_fee_indexes_only_paid_amount(get):
    charge = {**CHARGE, "requested_amount": 56000, "fees": 900, "amount": 56900}
    get.side_effect = [page([SETTLEMENT]), page([charge])]
    assert settled_charges(DAY, DAY) == {("INVPAY-example", "17", 56900): 42}


@pytest.mark.parametrize("change", [
    {"requested_amount": 55000}, {"requested_amount": 55000, "fees": 999},
    {"requested_amount": 56001}, {"requested_amount": "56000"},
    {"fees": True}, {"fees": -1}, {"fees": 56000},
])
def test_inconsistent_settlement_amounts_excluded(get, change):
    get.side_effect = [page([SETTLEMENT]), page([{**CHARGE, **change}])]
    assert not settled_charges(DAY, DAY)


def test_same_charge_cannot_settle_for_two_amounts(get):
    get.side_effect = [page([SETTLEMENT]), page([CHARGE, {**CHARGE, "amount": 56900}])]
    with pytest.raises(CollectionError, match="Conflicting"):
        settled_charges(DAY, DAY)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("timeout"), page([CHARGE], count=None)])
def test_unavailable_or_incomplete_evidence(get, failure):
    get.side_effect = [page([SETTLEMENT]), failure]
    with pytest.raises(CollectionError):
        settled_charges(DAY, DAY)
