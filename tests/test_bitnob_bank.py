import json

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import BaseAppSettings
from app.services.bitnob_bank import BitnobBank
from app.services.bitnob_live import BitnobLiveError


@pytest.mark.parametrize("drift", [False, True])
def test_bank_payout_finalizes_only_matching_initialized_terms(drift: bool) -> None:
    config = BaseAppSettings(_env_file=None).model_copy(update={
        "ENV": "prod", "BITNOB_LIVE_CHECKOUT_ENABLED": True, "BITNOB_LIVE_CLIENT_ID": "fixture",
        "BITNOB_LIVE_CLIENT_SECRET": SecretStr("fixture"), "BITNOB_LIVE_COMPANY_ID": "company",
    })
    beneficiary = {
        "destination_type": "bank", "country": "NG", "bank_code": "123456",
        "account_number": "1234567890", "account_name": "Test Owner",
    }
    payout = {
        "reference": "payout", "company_id": "company", "id": "payout-id", "quote_id": "quote-id",
        "source": "OFFCHAIN", "country": "NG", "from_asset": "NGN", "to_currency": "NGN",
        "settlement_amount": "1950", "total_amount": "2000", "beneficiary": beneficiary,
    }
    finalized = False

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal finalized
        path = request.url.path
        if path == "/api/whoami":
            return httpx.Response(200, json={"data": {"environment": "live"}})
        if path == "/api/payouts/quotes":
            terms = json.loads(request.content)
            if terms["reference"] == "fee-payout":
                assert terms["amount"] == "2000.00"
                result = {**payout, "reference": "fee-payout", "settlement_amount": "2000", "total_amount": "2050"}
            else:
                assert terms["reference"] == "payout" and terms["amount"] == "1950.00"
                result = payout
            return httpx.Response(200, json={"data": {"payout": {**result, "status": "QUOTE"}}})
        if path == "/api/payouts/quote-id/initialize":
            assert json.loads(request.content)["beneficiary"] == beneficiary
            return httpx.Response(200, json={"data": {"payout": {**payout, "status": "INITIATED"}}})
        if path == "/api/payouts/quote-id/finalize":
            assert not finalized
            finalized = True
            return httpx.Response(200, json={"data": {"payout": payout}})
        assert path == "/api/payouts/payout-id" and request.method == "GET"
        result = {**payout, "status": "SUCCESS" if finalized else "INITIATED"}
        if drift:
            result["total_amount"] = "2000.01"
        return httpx.Response(200, json={"data": {"payout": result}})

    bank = BitnobBank(config, transport=httpx.MockTransport(handle))
    intent = bank.quote("payout", 200_000, beneficiary)
    assert intent.net_kobo == 195_000
    bank.initialize(intent, beneficiary)
    if drift:
        with pytest.raises(BitnobLiveError, match="changed the payout fee"):
            bank.finalize(intent)
        assert not finalized
    else:
        assert bank.finalize(intent) == "SUCCESS"
        assert finalized
