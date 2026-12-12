"""Bind Flutterwave split settlements to the seller's on-file bank account."""

from __future__ import annotations

import datetime as dt
import hashlib
import logging

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import models
from app.services.flutterwave_http import flutterwave_client
from app.services.payouts.base import PayoutError
from app.services.payouts.flutterwave import FlutterwavePayoutProvider

logger = logging.getLogger(__name__)


class FlutterwaveSubaccountError(Exception):
    """A merchant's Flutterwave settlement destination could not be confirmed."""


def split_settlement_frozen(user: models.User) -> bool:
    frozen = user.payout_frozen_until
    if frozen is None:
        return False
    if frozen.tzinfo is None:
        frozen = frozen.replace(tzinfo=dt.timezone.utc)
    return frozen > dt.datetime.now(dt.timezone.utc)


class FlutterwaveSubaccountService:
    def __init__(self, db: Session):
        self.db = db

    def ensure_subaccount(self, user: models.User, *, for_checkout: bool = False) -> str:
        user = self.db.query(models.User).filter_by(id=user.id).populate_existing().with_for_update().one()
        if for_checkout and not user.online_payments_active:
            raise FlutterwaveSubaccountError("This business has not enabled online payments.")
        if for_checkout and split_settlement_frozen(user):
            raise FlutterwaveSubaccountError("Online settlement is paused during the bank-change security cooldown.")
        if not (user.bank_name and user.account_number and user.account_name):
            raise FlutterwaveSubaccountError("Add and verify your settlement account before enabling online payments.")
        if not settings.FLUTTERWAVE_SECRET:
            raise FlutterwaveSubaccountError("Flutterwave online payments are not configured.")

        fingerprint = hashlib.sha256(f"{user.bank_name.casefold().strip()}:{user.account_number}".encode()).hexdigest()
        if user.flutterwave_subaccount_code and user.flutterwave_subaccount_bank_hash == fingerprint:
            user.flutterwave_subaccount_active = True
            self.db.commit()
            return user.flutterwave_subaccount_code

        provider = FlutterwavePayoutProvider()
        try:
            bank_code = provider._resolve_bank_code(user.bank_name)
            with flutterwave_client(timeout=20) as client:
                response = client.post(
                    f"{settings.FLUTTERWAVE_BASE.rstrip('/')}/v3/subaccounts",
                    headers=provider._headers(),
                    json={
                        "account_bank": bank_code,
                        "account_number": user.account_number,
                        "country": "NG",
                        "business_name": user.business_name or user.name or f"SuoOps business {user.id}",
                        "business_mobile": user.phone or "",
                        "split_type": "flat",
                        "split_value": 0,
                    },
                )
                response.raise_for_status()
                body = response.json()
        except (httpx.HTTPError, ValueError, PayoutError) as exc:
            self.db.rollback()
            logger.warning("Flutterwave merchant setup unavailable user=%s error_type=%s", user.id, type(exc).__name__)
            raise FlutterwaveSubaccountError(
                "Could not confirm your settlement account. Please try again later."
            ) from exc

        data = body.get("data") if isinstance(body, dict) else None
        code = data.get("subaccount_id") if isinstance(data, dict) else None
        if not (
            isinstance(body, dict)
            and isinstance(data, dict)
            and body.get("status") == "success"
            and isinstance(code, str)
            and code.startswith("RS_")
            and 3 < len(code) <= 100
            and data.get("account_number") == user.account_number
            and str(data.get("account_bank")) == bank_code
        ):
            self.db.rollback()
            logger.error("Flutterwave merchant setup returned unconfirmed bank mapping user=%s", user.id)
            raise FlutterwaveSubaccountError("Flutterwave did not confirm the requested settlement account.")
        user.flutterwave_subaccount_code = code
        user.flutterwave_subaccount_bank_hash = fingerprint
        user.flutterwave_subaccount_active = True
        self.db.commit()
        logger.info("Flutterwave merchant settlement ready user=%s", user.id)
        return code
