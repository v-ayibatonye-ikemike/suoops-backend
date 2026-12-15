"""Invoice denominations and blockchain transfer units are intentionally distinct."""
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class InvoiceAsset:
    chain: str
    precision: int
    network_precision: int

    @property
    def multiplier(self) -> int:
        return 10 ** (self.network_precision - self.precision)

    def display(self, amount: Decimal | int | float) -> str:
        return f"{Decimal(str(amount)).scaleb(-self.precision):,.{self.precision}f}"


ASSETS = {
    "USDT": InvoiceAsset("ethereum", 2, 6),
    "USDC": InvoiceAsset("ethereum", 2, 6),
    "BTC": InvoiceAsset("bitcoin", 8, 8),
}


def checkout_assets() -> list[str]:
    from app.core.config import settings

    assets = ["USDT"]
    if settings.BITNOB_BTC_CHECKOUT_ENABLED:
        assets.append("BTC")
    if settings.BITNOB_USDC_CHECKOUT_ENABLED:
        assets.append("USDC")
    return assets


def reserved_asset(reference: str | None) -> str | None:
    return next((coin for coin in ASSETS if (reference or "").startswith(f"SUOOPS-{coin}-")), None)
