from __future__ import annotations

import hashlib
import hmac
import logging
from decimal import Decimal

from app.core.config import settings
from app.services.paystack_http import paystack_async_client

logger = logging.getLogger(__name__)


class PaystackProvider:
    name = "paystack"

    def __init__(self, secret: str):
        self.secret = secret
        self.base = "https://api.paystack.co"

    async def create_payment_link(
        self,
        reference: str,
        amount: Decimal,
        email: str | None = None,
    ) -> str:
        """
        Create a Paystack payment link.

        Args:
            reference: Unique transaction reference
            amount: Target amount you want to receive (in Naira)
            email: Customer email
        """
        payload = {
            "reference": reference,
            "amount": int(Decimal(amount) * 100),
            "email": email or "placeholder@example.com",
            "callback_url": f"{settings.FRONTEND_URL}/payments/confirm",
        }
        try:
            async with paystack_async_client(timeout=10.0) as client:
                r = await client.post(
                    f"{self.base}/transaction/initialize",
                    headers={"Authorization": f"Bearer {self.secret}"},
                    json=payload,
                )
                r.raise_for_status()
                data = r.json()
            url = data.get("data", {}).get("authorization_url")
            if not url:
                raise ValueError("No authorization_url in Paystack response")
            return url
        except Exception as e:  # noqa: BLE001
            logger.error("Paystack payment initialization failed: %s", e)
            raise RuntimeError(
                f"Payment provider error: unable to create payment link (ref: {reference}). "
                "Please try again or contact support."
            ) from e

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> bool:
        if not signature:
            return False
        digest = hmac.new(self.secret.encode(), raw_body, hashlib.sha512).hexdigest()
        return hmac.compare_digest(digest, signature)


class PaymentRouter:
    """Single-provider router for Paystack integrations."""

    def __init__(self, paystack_secret_key: str):
        if not paystack_secret_key:
            raise ValueError("Paystack secret key is required")
        self.provider = PaystackProvider(paystack_secret_key)

    async def create_payment_link(
        self,
        reference: str,
        amount: Decimal,
        email: str | None = None,
    ) -> str:
        return await self.provider.create_payment_link(reference, amount, email)

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> bool:
        return self.provider.verify_webhook(raw_body, signature)
