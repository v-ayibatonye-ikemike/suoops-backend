"""Main-account settlement membership; Settle to Balance is an account setting."""

import datetime as dt
from collections.abc import Iterator

import httpx

from app.services.collections.base import CollectionError
from app.services.collections.paystack import _PAYSTACK_BASE, _headers
from app.services.paystack_http import paystack_client


def _rows(client: httpx.Client, path: str, **params: str) -> Iterator[dict]:
    pages = None
    for page in range(1, 51):
        response = client.get(
            f"{_PAYSTACK_BASE}/{path}", headers=_headers(), params={**params, "page": page, "perPage": 100}
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or body.get("status") is not True:
            raise CollectionError("Paystack settlement request rejected")
        meta, rows = body.get("meta"), body.get("data")
        if not isinstance(meta, dict) or not isinstance(rows, list):
            raise CollectionError("Invalid Paystack settlement response")
        count = meta.get("pageCount")
        if (
            type(count) is not int or not 0 <= count <= 50 or meta.get("page") != page
            or (pages is not None and count != pages) or (not count and rows)
        ):
            raise CollectionError("Invalid Paystack settlement pagination")
        pages = count
        for row in rows:
            if not isinstance(row, dict):
                raise CollectionError("Invalid Paystack settlement row")
            yield row
        if page >= pages:
            return


def _eligible(row: dict) -> bool:
    return (
        row.get("domain") == "live" and row.get("currency") == "NGN" and row.get("status") == "success"
        and type(row.get("id")) is int and row["id"] > 0 and not row.get("subaccount")
    )


def settled_charges(start: dt.date, end: dt.date) -> dict[tuple[str, str, int], int]:
    result: dict[tuple[str, str, int], int] = {}
    try:
        with paystack_client(timeout=10) as client:
            params = {"from": start.isoformat(), "to": end.isoformat(), "subaccount": "none"}
            for settlement in _rows(client, "settlement", **params):
                if not _eligible(settlement):
                    continue
                sid = settlement["id"]
                for charge in _rows(client, f"settlement/{sid}/transactions"):
                    if not _eligible(charge) or charge.get("split"):
                        continue
                    ref, amount = charge.get("reference"), charge.get("amount")
                    if isinstance(ref, str) and ref.startswith("INVPAY-") and type(amount) is int and amount > 0:
                        key = (ref, str(charge["id"]), amount)
                        if result.setdefault(key, sid) != sid:
                            raise CollectionError("Conflicting Paystack settlement membership")
    except (httpx.HTTPError, ValueError) as exc:
        raise CollectionError("Paystack settlement verification unavailable") from exc
    return result
