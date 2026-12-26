import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

import httpx

from app.core.config import BaseAppSettings
from app.services.bitnob_live import BitnobLiveError, _client_credentials, _request, _require_live
from app.services.bitnob_payout_pricing import net_payout_target, validate_net_payout


@dataclass(frozen=True)
class BankIntent:
    reference: str
    quote_id: str
    payout_id: str
    gross_kobo: int
    net_kobo: int
    beneficiary_digest: str


def _id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise BitnobLiveError("Bitnob returned an invalid payout identifier.")
    return value


def _beneficiary_digest(beneficiary: dict[str, object]) -> str:
    fields = ("destination_type", "country", "bank_code", "account_number", "account_name")
    payload = json.dumps({key: beneficiary.get(key) for key in fields}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


class BitnobBank:
    def __init__(self, config: BaseAppSettings, *, transport: httpx.BaseTransport | None = None):
        self.credentials = _client_credentials(config)
        self.company = _id(config.BITNOB_LIVE_COMPANY_ID)
        self.transport = transport

    def merchant_bank_code(self, bank_name: str) -> str:
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=self.transport) as http:
            _require_live(http, self.credentials)
            data = _request(http, self.credentials, "GET", "/api/payouts/banks/NG")
        banks = data.get("banks")
        codes = {
            entry["bank_code"] for entry in banks if isinstance(entry, dict)
            and isinstance(entry.get("bank_name"), str)
            and entry["bank_name"].strip().casefold() == bank_name.strip().casefold()
            and isinstance(entry.get("bank_code"), str) and re.fullmatch(r"[0-9]{6}", entry["bank_code"])
        } if isinstance(banks, list) else set()
        if len(codes) != 1:
            raise BitnobLiveError("Bitnob could not uniquely match the merchant's verified bank.")
        return codes.pop()

    def verified_beneficiary(self, bank_code: str, account_number: str) -> dict[str, object]:
        if not re.fullmatch(r"[0-9]{6}", bank_code) or not re.fullmatch(r"[0-9]{10}", account_number):
            raise BitnobLiveError("A valid NGN bank code and account number are required.")
        expected = {"country": "NG", "bank_code": bank_code, "account_number": account_number}
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=self.transport) as http:
            _require_live(http, self.credentials)
            account = _request(
                http, self.credentials, "GET",
                f"/api/payouts/account-lookup?country=NG&account_number={account_number}&bank_code={bank_code}",
            )
        name = account.get("account_name")
        if account.get("is_verified") is not True or any(account.get(key) != val for key, val in expected.items()):
            raise BitnobLiveError("Bitnob did not verify the specified bank account.")
        if not isinstance(name, str) or not name.strip():
            raise BitnobLiveError("Bitnob did not confirm the account holder's name.")
        return {**expected, "destination_type": "bank", "account_name": name.strip()}

    def _payout(
        self, method: Literal["GET", "POST"], path: str, terms: dict[str, object] | None = None,
    ) -> dict[str, object]:
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=self.transport) as http:
            _require_live(http, self.credentials)
            data = _request(http, self.credentials, method, path, terms)
        payout = data.get("payout")
        if not isinstance(payout, dict) or payout.get("company_id") != self.company:
            raise BitnobLiveError("Bitnob did not confirm the payout company.")
        return payout

    def quote(self, reference: str, gross_kobo: int, beneficiary: dict[str, object]) -> BankIntent:
        _id(reference)

        def request_quote(key: str, kobo: int) -> dict[str, object]:
            return self._payout("POST", "/api/payouts/quotes", {
                "reference": key, "source": "offchain", "country": "NG", "from_asset": "NGN",
                "to_currency": "NGN", "amount": f"{Decimal(kobo) / 100:.2f}",
            })

        estimate_reference = f"fee-{reference}"
        gross_quote = request_quote(estimate_reference, gross_kobo)
        net = net_payout_target(gross_quote, estimate_reference, gross_kobo)
        quote = request_quote(reference, net)
        validate_net_payout(quote, reference, net_kobo=net, gross_kobo=gross_kobo)
        if quote.get("status") != "QUOTE":
            raise BitnobLiveError("Bitnob did not return an uninitialized payout quote.")
        return BankIntent(reference, _id(quote.get("quote_id")), _id(quote.get("id")), gross_kobo, net,
                          _beneficiary_digest(beneficiary))

    def _check(self, payout: dict[str, object], intent: BankIntent) -> str:
        validate_net_payout(payout, intent.reference, net_kobo=intent.net_kobo, gross_kobo=intent.gross_kobo)
        beneficiary = payout.get("beneficiary")
        status = payout.get("status")
        if (
            payout.get("quote_id") != intent.quote_id or payout.get("id") != intent.payout_id
            or not isinstance(beneficiary, dict) or _beneficiary_digest(beneficiary) != intent.beneficiary_digest
            or not isinstance(status, str)
        ):
            raise BitnobLiveError("Bitnob payout identity or beneficiary differs from the approved payout.")
        return status

    def initialize(self, intent: BankIntent, beneficiary: dict[str, object]) -> None:
        if _beneficiary_digest(beneficiary) != intent.beneficiary_digest:
            raise BitnobLiveError("Beneficiary changed before Bitnob initialization.")
        payout = self._payout("POST", f"/api/payouts/{_id(intent.quote_id)}/initialize", {
            "reference": intent.reference, "beneficiary": beneficiary, "payment_reason": "Invoice settlement",
        })
        if self._check(payout, intent) != "INITIATED":
            raise BitnobLiveError("Bitnob payout was not initialized. Reconcile the original reference.")

    def finalize(self, intent: BankIntent) -> str:
        if self.status(intent) != "INITIATED":
            raise BitnobLiveError("Bitnob payout is not ready to finalize. Reconcile the original reference.")
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=self.transport) as http:
            _require_live(http, self.credentials)
            _request(http, self.credentials, "POST", f"/api/payouts/{_id(intent.quote_id)}/finalize")
        return self.status(intent)

    def status(self, intent: BankIntent) -> str:
        return self._check(self._payout("GET", f"/api/payouts/{_id(intent.payout_id)}"), intent)
