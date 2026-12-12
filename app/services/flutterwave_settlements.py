"""Verify that a card collection actually reached the platform's NGN balance."""

import datetime as dt

import httpx

from app.core.config import settings
from app.services.collections.base import CollectionError
from app.services.flutterwave_http import flutterwave_client


def settled_charges(start: dt.date, end: dt.date) -> dict[tuple[str, str], int]:
    if not settings.FLUTTERWAVE_SECRET:
        raise CollectionError("Flutterwave settlement verification is not configured")
    base = settings.FLUTTERWAVE_BASE.rstrip("/")
    headers = {"Authorization": f"Bearer {settings.FLUTTERWAVE_SECRET}"}
    confirmed: dict[tuple[str, str], int] = {}
    try:
        with flutterwave_client(timeout=20) as client:
            page = 1
            while page <= 50:
                response = client.get(
                    f"{base}/v3/settlements",
                    headers=headers,
                    params={"page": page, "from": start.isoformat(), "to": end.isoformat()},
                )
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict) or body.get("status") != "success":
                    raise CollectionError("Flutterwave settlement list was not confirmed")
                rows = body.get("data")
                meta = body.get("meta")
                page_info = meta.get("page_info") if isinstance(meta, dict) else None
                total_pages = page_info.get("total_pages") if isinstance(page_info, dict) else None
                if not isinstance(rows, list) or type(total_pages) is not int or not 0 <= total_pages <= 50:
                    raise CollectionError("Flutterwave settlement pagination was not confirmed")
                for row in rows:
                    if not isinstance(row, dict):
                        raise CollectionError("Invalid Flutterwave settlement record")
                    if row.get("status") != "completed" or row.get("currency") != "NGN":
                        continue
                    settlement_id = row.get("id")
                    if type(settlement_id) is not int or settlement_id <= 0:
                        raise CollectionError("Invalid Flutterwave settlement identifier")
                    detail_response = client.get(f"{base}/v3/settlements/{settlement_id}", headers=headers)
                    detail_response.raise_for_status()
                    detail_body = detail_response.json()
                    if not isinstance(detail_body, dict) or detail_body.get("status") != "success":
                        raise CollectionError("Flutterwave settlement details were not confirmed")
                    detail = detail_body.get("data")
                    if not isinstance(detail, dict) or detail.get("id") != settlement_id:
                        raise CollectionError("Flutterwave settlement identifier mismatch")
                    if (
                        detail.get("status") != "completed"
                        or detail.get("currency") != "NGN"
                        or detail.get("destination") not in {"wallet", "autowallet"}
                    ):
                        continue
                    transactions = detail.get("transactions")
                    if not isinstance(transactions, list):
                        raise CollectionError("Flutterwave settlement transactions were not confirmed")
                    for transaction in transactions:
                        if not isinstance(transaction, dict):
                            raise CollectionError("Invalid Flutterwave settled transaction")
                        if (
                            transaction.get("status") == "successful"
                            and transaction.get("currency") == "NGN"
                            and transaction.get("subaccount_settlement") == 0
                            and type(transaction.get("id")) is int
                            and transaction["id"] > 0
                            and isinstance(transaction.get("tx_ref"), str)
                        ):
                            confirmed[(transaction["tx_ref"], str(transaction["id"]))] = settlement_id
                if page >= total_pages:
                    return confirmed
                page += 1
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise CollectionError("Flutterwave settlement verification unavailable") from exc
    raise CollectionError("Flutterwave settlement pagination exceeded the supported limit")
