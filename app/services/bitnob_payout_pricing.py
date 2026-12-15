import re
from dataclasses import dataclass
from decimal import Decimal

from app.services.bitnob_live import BitnobLiveError


@dataclass(frozen=True)
class BankPayoutTerms:
    recipient_kobo: int
    fee_kobo: int
    debit_kobo: int


def _kobo(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,2})?", value):
        raise BitnobLiveError("Bitnob returned an invalid NGN payment amount.")
    return int(Decimal(value) * 100)


def _ngn_terms(payout: dict[str, object], reference: str) -> BankPayoutTerms:
    expected = {
        "reference": reference, "source": "OFFCHAIN", "country": "NG",
        "from_asset": "NGN", "to_currency": "NGN",
    }
    if any(payout.get(key) != value for key, value in expected.items()):
        raise BitnobLiveError("Bitnob returned a different payout route or reference.")
    recipient = _kobo(payout.get("settlement_amount"))
    debit = _kobo(payout.get("total_amount"))
    if recipient <= 0 or debit < recipient:
        raise BitnobLiveError("Bitnob returned inconsistent NGN payment amounts.")
    return BankPayoutTerms(recipient, debit - recipient, debit)


def net_payout_target(gross_quote: dict[str, object], reference: str, gross_kobo: int) -> int:
    """Use a non-executable gross quote to calculate a new net quote request."""
    terms = _ngn_terms(gross_quote, reference)
    if gross_quote.get("status") != "QUOTE" or terms.recipient_kobo != gross_kobo:
        raise BitnobLiveError("Bitnob did not quote the requested gross entitlement.")
    if terms.fee_kobo >= gross_kobo:
        raise BitnobLiveError("Bitnob's fee leaves no amount to pay the recipient.")
    return gross_kobo - terms.fee_kobo


def validate_net_payout(
    payout: dict[str, object], reference: str, *, net_kobo: int, gross_kobo: int,
) -> BankPayoutTerms:
    """Require the final recipient credit plus fee to match the reserved entitlement."""
    terms = _ngn_terms(payout, reference)
    if terms.recipient_kobo != net_kobo or terms.debit_kobo != gross_kobo:
        raise BitnobLiveError("Bitnob changed the payout fee or recipient amount. Do not finalize.")
    return terms
