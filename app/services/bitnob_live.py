import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Literal
from uuid import UUID

import httpx

from app.core.config import BaseAppSettings
from app.utils.invoice_assets import ASSETS, InvoiceAsset


class BitnobLiveError(RuntimeError):
    pass


@dataclass(frozen=True)
class UsdtQuote:
    id: str
    amount_kobo: int
    required_units: int
    expires_at: datetime
    price: str = ""
    exact_input: bool = False
    asset: str = "USDT"

    def covers_deposit(self, deposit_units: int, now: datetime) -> bool:
        return now < self.expires_at and deposit_units >= self.required_units


@dataclass(frozen=True)
class EthereumUsdtDeposit:
    event_id: UUID
    transaction_id: UUID
    address: str
    tx_hash: str
    units: int
    asset: str = "USDT"
    chain: str = "ethereum"


def _asset_spec(asset: str) -> InvoiceAsset:
    if not isinstance(asset, str) or asset not in ASSETS:
        raise BitnobLiveError("Unsupported Bitnob asset.")
    return ASSETS[asset]


def _bitcoin_mainnet(address: str) -> bool:
    if re.fullmatch(r"[13][1-9A-HJ-NP-Za-km-z]{25,34}", address):
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        number = 0
        for char in address:
            number = number * 58 + alphabet.index(char)
        raw = b"\0" * (len(address) - len(address.lstrip("1"))) + number.to_bytes((number.bit_length() + 7) // 8)
        return (len(raw) == 25 and raw[0] in (0, 5)
                and hashlib.sha256(hashlib.sha256(raw[:-4]).digest()).digest()[:4] == raw[-4:])

    # BIP 173/350: mainnet SegWit v0 (Bech32) and Taproot (Bech32m).
    if not address.isascii() or not (address.islower() or address.isupper()) or len(address) not in (42, 62):
        return False
    address = address.lower()
    if not (address.startswith("bc1q") or (address.startswith("bc1p") and len(address) == 62)):
        return False
    values = ["qpzry9x8gf2tvdw0s3jn54khce6mua7l".find(c) for c in address[3:]]
    if -1 in values or (len(address) == 62 and values[-7] & 15):
        return False
    checksum = 1
    for value in [3, 3, 0, 2, 3, *values]:  # expanded "bc" followed by data and checksum
        top = checksum >> 25
        checksum = ((checksum & 0x1FFFFFF) << 5) ^ value
        for i, generator in enumerate((0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)):
            if top & (1 << i):
                checksum ^= generator
    return checksum == (1 if values[0] == 0 else 0x2BC830A3)


def _address(value: object, chain: str) -> str | None:
    if isinstance(value, str):
        if chain == "ethereum" and re.fullmatch(r"0x[0-9a-fA-F]{40}", value) and int(value, 16):
            return value.lower()
        if chain == "bitcoin" and _bitcoin_mainnet(value):
            return value.lower() if value.lower().startswith("bc1") else value
    return None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate webhook field")
    return result


def parse_confirmed_deposit(
    config: BaseAppSettings, raw_body: bytes, signature: str,
) -> EthereumUsdtDeposit | None:
    """Return None only for an authenticated dashboard test ping."""
    secret = config.BITNOB_LIVE_WEBHOOK_SECRET.get_secret_value()
    if (
        config.ENV != "prod"
        or not secret
        or len(raw_body) > 262_144
        or not re.fullmatch(r"[a-fA-F0-9]{128}", signature)
    ):
        raise BitnobLiveError("Missing or invalid Bitnob webhook authentication.")
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(expected, signature.lower()):
        raise BitnobLiveError("Bitnob webhook signature mismatch.")
    try:
        event = json.loads(raw_body, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise BitnobLiveError("Invalid Bitnob webhook payload.") from None
    if isinstance(event, dict) and ("test" in event or event.get("event") == "webhook.test"):
        ping = event.get("data") if event.get("event") == "webhook.test" else event
        if (
            isinstance(ping, dict)
            and set(ping) == {"test", "message", "webhook_id"}
            and ping["test"] is True
            and ping["message"] == "This is a test event from Bitnob to verify your webhook endpoint."
            and isinstance(ping["webhook_id"], str)
            and re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", ping["webhook_id"])
        ):
            return None
        raise BitnobLiveError("Unexpected Bitnob test payload.")
    data = event.get("data") if isinstance(event, dict) else None
    if not isinstance(data, dict) or event.get("event") != "deposit.success":
        raise BitnobLiveError("Expected a confirmed Bitnob deposit.")
    asset = data.get("currency")
    spec = ASSETS.get(asset) if isinstance(asset, str) else None
    address = _address(data.get("address"), spec.chain) if spec else None
    tx_hash, units = data.get("hash"), data.get("amount")
    hash_pattern = r"[0-9a-fA-F]{64}" if asset == "BTC" else r"0x[0-9a-fA-F]{64}"
    if (
        not spec or data.get("chain") != spec.chain or data.get("fee") != "0" or not address
        or not isinstance(tx_hash, str) or not re.fullmatch(hash_pattern, tx_hash) or not int(tx_hash, 16)
        or not isinstance(units, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", units)
    ):
        raise BitnobLiveError("Unexpected Bitnob deposit details; reconcile before crediting.")
    event_id, transaction_id = event.get("event_id"), data.get("transaction_id")
    if not isinstance(event_id, str) or not isinstance(transaction_id, str):
        raise BitnobLiveError("Bitnob deposit identifiers are missing.")
    try:
        return EthereumUsdtDeposit(UUID(event_id), UUID(transaction_id), address, tx_hash.lower(),
                                   int(units), asset=asset, chain=spec.chain)
    except ValueError:
        raise BitnobLiveError("Invalid Bitnob deposit identifiers.") from None


def _client_credentials(config: BaseAppSettings, *, require_checkout: bool = True) -> tuple[str, str]:
    if config.ENV != "prod" or (require_checkout and not config.BITNOB_LIVE_CHECKOUT_ENABLED):
        raise BitnobLiveError("Bitnob live checkout is disabled.")

    client_id = config.BITNOB_LIVE_CLIENT_ID.strip()
    secret = config.BITNOB_LIVE_CLIENT_SECRET.get_secret_value().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", client_id) or not secret:
        raise BitnobLiveError("Bitnob live credentials are incomplete.")
    return client_id, secret


def _request(
    http: httpx.Client,
    credentials: tuple[str, str],
    method: Literal["GET", "POST"],
    path: str,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    client_id, secret = credentials
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(16)
    body = "" if payload is None else json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    endpoint = path.partition("?")[0]
    signature = hmac.new(secret.encode(), f"{client_id}:{timestamp}:{nonce}:{body}".encode(), hashlib.sha256)
    try:
        response = http.request(
            method,
            f"https://api.bitnob.com{path}",
            content=body.encode(),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Auth-Client": client_id,
                "X-Auth-Timestamp": timestamp,
                "X-Auth-Nonce": nonce,
                "X-Auth-Signature": signature.hexdigest(),
            },
        )
    except httpx.RequestError:
        raise BitnobLiveError(f"Bitnob {endpoint} could not be reached. No retry was attempted.") from None

    if not response.is_success:
        request_id = response.headers.get("x-correlation-id", "")
        correlation = f" ({request_id})" if re.fullmatch(r"req_[a-zA-Z0-9-]{1,64}", request_id) else ""
        raise BitnobLiveError(f"Bitnob {endpoint} returned HTTP {response.status_code}{correlation}.")
    try:
        result = response.json()
    except ValueError as exc:
        raise BitnobLiveError(f"Bitnob {endpoint} returned invalid JSON.") from exc
    if (
        not isinstance(result, dict) or result.get("success") is False or "error" in result
        or not isinstance(result.get("data"), dict)
    ):
        raise BitnobLiveError(f"Bitnob {endpoint} returned an unconfirmed response.")
    return result["data"]


def _require_live(http: httpx.Client, credentials: tuple[str, str]) -> None:
    if _request(http, credentials, "GET", "/api/whoami").get("environment") != "live":
        raise BitnobLiveError("Bitnob did not confirm the credentials are live.")


def verify_live_access(config: BaseAppSettings, *, transport: httpx.BaseTransport | None = None) -> None:
    credentials = _client_credentials(config)
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=transport) as http:
        _require_live(http, credentials)


def _parse_quote(data: dict[str, object], amount_kobo: int, terms: dict[str, object]) -> UsdtQuote:
    quote = data.get("quote")
    if not isinstance(quote, dict) or any(quote.get(key) != value for key, value in terms.items()):
        raise BitnobLiveError("Bitnob returned different quote terms.")

    quote_id, price, expires_at = (quote.get(key) for key in ("id", "price", "expires_at"))
    if (
        not isinstance(quote_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", quote_id)
        or not isinstance(price, str) or not re.fullmatch(r"\d{1,10}(?:\.\d{1,12})?", price, re.ASCII)
        or not isinstance(expires_at, str)
    ):
        raise BitnobLiveError("Bitnob returned an invalid quote.")
    try:
        expiry = datetime.fromisoformat(expires_at)
    except ValueError as exc:
        raise BitnobLiveError("Bitnob returned an invalid quote expiry.") from exc
    if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
        raise BitnobLiveError("Bitnob quote has expired.")

    if terms["side"] == "SELL":
        exchange = quote.get("exchange")
        quantity = Decimal(str(terms["quantity"]))
        if (
            Decimal(price) <= 0 or not isinstance(exchange, dict)
            or exchange.get("send_currency") != "USDT" or exchange.get("receive_currency") != "NGN"
            or not _matches_number(exchange.get("send_quantity"), quantity)
        ):
            raise BitnobLiveError("Bitnob did not confirm the exact USDT input.")
        received = exchange.get("receive_quantity")
        if not isinstance(received, str) or not re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,2}0*)?", received):
            raise BitnobLiveError("Bitnob did not quote whole kobo.")
        kobo = int(Decimal(received) * 100)
        if not 50_000 <= kobo <= 1_000_000_000:
            raise BitnobLiveError("NGN proceeds outside the supported trade range.")
        return UsdtQuote(quote_id, kobo, int(quantity * 1_000_000), expiry, price, exact_input=True)
    asset = str(terms["quote_currency"])
    precision = _asset_spec(asset).network_precision
    cost = (Decimal(price) * amount_kobo).scaleb(precision - 2)
    units = int(cost.to_integral_value(rounding=ROUND_CEILING))
    if not (1 if asset == "BTC" else 1_000_000) <= units <= 2**53 - 1:
        raise BitnobLiveError("Quote is outside the supported transfer range.")
    exchange = quote.get("exchange")
    if (asset != "USDT" or exchange is not None) and (
        not isinstance(exchange, dict) or exchange.get("send_currency") != asset
        or exchange.get("receive_currency") != "NGN"
        or not _matches_number(exchange.get("send_quantity"), Decimal(units).scaleb(-precision))
        or not _matches_number(exchange.get("receive_quantity"), Decimal(amount_kobo) / 100)
    ):
        raise BitnobLiveError("Bitnob did not confirm the expected exchange amounts.")
    return UsdtQuote(quote_id, amount_kobo, units, expiry, price, asset=asset)


def _sell_terms(units: int) -> dict[str, object]:
    return {
        "base_currency": "USDT", "quote_currency": "NGN", "side": "SELL",
        "quantity": f"{Decimal(units) / 1_000_000:.2f}",
    }


def fetch_exact_input_quote(
    config: BaseAppSettings, units: int, *, transport: httpx.BaseTransport | None = None,
) -> UsdtQuote:
    if units < 1_000_000 or units % 10_000:
        raise BitnobLiveError("A whole-cent invoice of at least one USDT is required.")
    credentials = _client_credentials(config)
    terms = _sell_terms(units)
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=transport) as http:
        _require_live(http, credentials)
        return _parse_quote(_request(http, credentials, "POST", "/api/trading/quotes", terms), 0, terms)


def execute_conversion(
    config: BaseAppSettings, reference: str, quote: UsdtQuote, *, transport: httpx.BaseTransport | None = None,
) -> str:
    _asset_spec(quote.asset)
    if (not re.fullmatch(r"trade-SUOOPS-[A-Z]+-[0-9a-f]{32}", reference)
            or not reference.startswith(f"trade-SUOOPS-{quote.asset}-")
            or not quote.price or (quote.exact_input and quote.asset != "USDT")):
        raise BitnobLiveError("A persisted conversion reference and priced quote are required.")
    credentials = _client_credentials(config)
    terms: dict[str, object] = {
        "base_currency": "NGN", "quote_currency": quote.asset, "side": "BUY",
        "quantity": str(quote.amount_kobo // 100), "quote_id": quote.id,
        "reference": reference, "price": quote.price,
    }
    if quote.exact_input:
        terms.update(_sell_terms(quote.required_units))
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=transport) as http:
        _require_live(http, credentials)
        if datetime.now(timezone.utc) >= quote.expires_at:
            raise BitnobLiveError("The conversion quote expired; reconcile the stored intent.")
        data = _request(http, credentials, "POST", "/api/trading/orders", terms)
    order = data.get("order")
    if not isinstance(order, dict) or any(order.get(key) != value for key, value in terms.items()):
        raise BitnobLiveError("Bitnob returned different conversion terms.")
    order_id = order.get("id")
    if (
        not isinstance(order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", order_id)
        or order.get("status") != "filled"
        or not _matches_number(order.get("filled_quantity"), Decimal(str(terms["quantity"])))
        or not _matches_number(order.get("remaining_quantity"), Decimal(0))
    ):
        raise BitnobLiveError("Bitnob has not confirmed the complete conversion.")
    return order_id


def _matches_number(value: object, expected: Decimal) -> bool:
    return (
        isinstance(value, str) and bool(re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,12})?", value))
        and Decimal(value) == expected
    )


def verify_conversion_credit(
    config: BaseAppSettings, order_id: str, quote: UsdtQuote, *, transport: httpx.BaseTransport | None = None,
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", order_id):
        raise BitnobLiveError("Invalid Bitnob order identifier.")
    credentials = _client_credentials(config)
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=transport) as http:
        _require_live(http, credentials)
        receipt = _request(http, credentials, "GET", f"/api/exchange-rates/conversions/{order_id}")
    if (
        receipt.get("id") != order_id or receipt.get("company_id") != config.BITNOB_LIVE_COMPANY_ID
        or receipt.get("status") != "completed" or receipt.get("from_currency") != quote.asset
        or receipt.get("to_currency") != "NGN"
        or not _matches_number(receipt.get("from_amount"), Decimal(quote.required_units).scaleb(
            -_asset_spec(quote.asset).network_precision
        ))
        or not _matches_number(receipt.get("to_amount"), Decimal(quote.amount_kobo) / 100)
    ):
        raise BitnobLiveError("Bitnob did not confirm the expected NGN credit.")


def fetch_deposit_rate(
    config: BaseAppSettings, asset: str, *, transport: httpx.BaseTransport | None = None,
) -> Decimal:
    """Indicative NGN per coin, not a quote that authorizes a trade."""
    _asset_spec(asset)
    credentials = _client_credentials(config)
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=transport) as http:
        _require_live(http, credentials)
        data = _request(http, credentials, "GET", f"/api/exchange-rates?from={asset}&to=NGN")
    rate = data.get("sell_rate")
    stamp = data.get("timestamp")
    if (
        data.get("base_currency") != asset or data.get("target_currency") != "NGN"
        or not isinstance(rate, str) or not re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,12})?", rate)
        or Decimal(rate) <= 0 or not isinstance(stamp, str)
    ):
        raise BitnobLiveError("Missing or mismatched deposit rate.")
    try:
        observed = datetime.fromisoformat(stamp)
    except ValueError as exc:
        raise BitnobLiveError("Invalid deposit rate timestamp.") from exc
    if observed.tzinfo is None or not -30 <= (datetime.now(timezone.utc) - observed).total_seconds() <= 300:
        raise BitnobLiveError("Deposit rate is not current.")
    return Decimal(rate)


def supported_deposit_total(amount_kobo: int) -> bool:
    return 50_000 <= amount_kobo <= 1_000_000_000 and amount_kobo % 100 == 0


def estimate_deposit_units(amount_kobo: int, asset: str, rate: Decimal) -> int:
    if not supported_deposit_total(amount_kobo) or rate <= 0:
        raise BitnobLiveError("Deposit estimate requires a supported whole-naira amount and positive rate.")
    precision = _asset_spec(asset).network_precision
    units = int((Decimal(amount_kobo).scaleb(precision - 2) / rate).to_integral_value(rounding=ROUND_CEILING))
    if not (1 if asset == "BTC" else 1_000_000) <= units <= 2**53 - 1:
        raise BitnobLiveError("Estimate is outside the supported transfer range.")
    return units


def fetch_usdt_quote(
    config: BaseAppSettings, amount_kobo: int, *, transport: httpx.BaseTransport | None = None,
) -> UsdtQuote:
    return fetch_crypto_quote(config, amount_kobo, "USDT", transport=transport)


def fetch_crypto_quote(
    config: BaseAppSettings, amount_kobo: int, asset: str, *, transport: httpx.BaseTransport | None = None,
) -> UsdtQuote:
    _asset_spec(asset)
    if not supported_deposit_total(amount_kobo):
        raise BitnobLiveError("Bitnob quote requires whole naira within the supported trade range.")
    credentials = _client_credentials(config)
    terms: dict[str, object] = {
        "base_currency": "NGN", "quote_currency": asset, "side": "BUY", "quantity": str(amount_kobo // 100),
    }
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=transport) as http:
        _require_live(http, credentials)
        return _parse_quote(_request(http, credentials, "POST", "/api/trading/quotes", terms), amount_kobo, terms)


def create_ethereum_address(
    config: BaseAppSettings, reference: str, *, transport: httpx.BaseTransport | None = None,
) -> str:
    return create_crypto_address(config, reference, "USDT", transport=transport)


def create_crypto_address(
    config: BaseAppSettings, reference: str, asset: str, *, transport: httpx.BaseTransport | None = None,
) -> str:
    chain = _asset_spec(asset).chain
    credentials = _client_credentials(config)
    company = config.BITNOB_LIVE_COMPANY_ID.strip()
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", company)
        or not re.fullmatch(r"SUOOPS-[A-Z]+-[0-9a-f]{32}", reference)
        or not reference.startswith(f"SUOOPS-{asset}-")
    ):
        raise BitnobLiveError("A company ID and persisted checkout reference are required.")
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False, transport=transport) as http:
        _require_live(http, credentials)
        data = _request(http, credentials, "POST", "/api/addresses", {"chain": chain, "reference": reference})
    address = _address(data.get("address"), chain)
    if (
        data.get("company_id") != company or data.get("customer_id") or data.get("status") != "active"
        or data.get("chain") != chain or data.get("reference") != reference or not address
    ):
        raise BitnobLiveError("Bitnob did not confirm a matching company deposit address. Do not retry blindly.")
    return address
