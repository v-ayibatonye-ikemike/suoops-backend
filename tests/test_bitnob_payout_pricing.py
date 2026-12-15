import pytest

from app.services.bitnob_live import BitnobLiveError
from app.services.bitnob_payout_pricing import net_payout_target, validate_net_payout


def _quote(reference: str, credit: str, debit: str) -> dict[str, object]:
    return {
        "reference": reference, "source": "OFFCHAIN", "country": "NG", "status": "QUOTE",
        "from_asset": "NGN", "to_currency": "NGN", "settlement_amount": credit, "total_amount": debit,
    }


def test_recipient_bears_fee_without_debiting_platform_balance() -> None:
    target = net_payout_target(_quote("estimate", "2000", "2050.25"), "estimate", 200_000)
    assert target == 194_975
    terms = validate_net_payout(_quote("payout", "1949.75", "2000"), "payout", net_kobo=target, gross_kobo=200_000)
    assert (terms.recipient_kobo, terms.fee_kobo, terms.debit_kobo) == (194_975, 5_025, 200_000)


@pytest.mark.parametrize(("reference", "credit", "debit"), [
    ("different", "1949.75", "2000"),
    ("payout", "1949.74", "2000"),
    ("payout", "1949.75", "2000.01"),
    ("payout", "1949.75", "1999.99"),
    ("payout", "1949.75", "2000.001"),
])
def test_requote_or_initialization_drift_fails_closed(reference: str, credit: str, debit: str) -> None:
    with pytest.raises(BitnobLiveError):
        validate_net_payout(_quote(reference, credit, debit), "payout", net_kobo=194_975, gross_kobo=200_000)
