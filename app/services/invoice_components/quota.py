"""Quota/plan helpers extracted from InvoiceService.

NEW BILLING MODEL:
- Invoice balance based (not monthly limits)
- 100 invoices = ₦2,500 per pack
- All plans can purchase packs
- Balance is decremented on revenue invoice creation
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.core.exceptions import InvoiceBalanceExhaustedError, UserNotFoundError
from app.models import models
from app.utils.feature_gate import (
    MANUAL_INVOICE_MIN_FEE_KOBO,
    WALLET_TOPUP_TIERS,
    platform_fee_kobo,
)

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


def _is_invoice_fee(kind: str) -> bool:
    """Wallet debits that are SuoOps invoice fees (issue, offline confirm, cancel of an issued invoice)."""
    return kind.startswith("invoice_fee")


class InvoiceQuotaMixin:
    """Provides invoice wallet utilities for invoice flows."""

    db: Session

    def _wallet_kobo(self, user) -> int:
        """Prepaid wallet balance in kobo (the active billing field)."""
        return int(getattr(user, "wallet_balance_kobo", 0) or 0)

    def check_invoice_quota(self, issuer_id: int) -> dict[str, object]:
        """Check the user's wallet and return quota info."""
        user = self.db.query(models.User).filter(models.User.id == issuer_id).one_or_none()
        if not user:
            raise UserNotFoundError()

        wallet = self._wallet_kobo(user)
        can_create = user.online_payments_active or wallet >= MANUAL_INVOICE_MIN_FEE_KOBO
        naira = wallet / 100

        if user.online_payments_active:
            message = "Online invoices: standard 1% on payment, min ₦50. Discounts after 15 paid sales each month."
        elif not can_create:
            message = (
                "Your invoice wallet is empty. Top up to keep creating invoices, "
                "or share your storefront link so customers order and pay online."
            )
        elif wallet < 50000:  # under ₦500
            message = f"⚠️ Wallet low: ₦{naira:,.0f} left. Top up soon."
        else:
            message = f"Wallet balance: ₦{naira:,.0f}"

        return {
            "can_create": can_create,
            "plan": user.plan.value,
            "wallet_balance_kobo": wallet,
            "wallet_balance_naira": naira,
            # Legacy key: rough "invoices left" at the minimum fee.
            "invoice_balance": wallet // MANUAL_INVOICE_MIN_FEE_KOBO,
            "topup_from": WALLET_TOPUP_TIERS[0],
            "message": message,
        }

    def enforce_quota(
        self, issuer_id: int, invoice_type: str, amount=None, *, paid_count: int = 0, fee_kobo: int | None = None,
    ) -> None:
        """Raise if the wallet can't cover this revenue invoice's fee."""
        if invoice_type != "revenue":
            return  # Expense invoices don't consume the wallet

        fee = fee_kobo if fee_kobo is not None else platform_fee_kobo(amount, channel="manual", paid_count=paid_count)
        # Lock the user row to serialise concurrent invoice creation against the
        # wallet balance (race condition).
        user = self.db.query(models.User).with_for_update().filter(models.User.id == issuer_id).one_or_none()
        if not user:
            raise UserNotFoundError()
        if self._wallet_kobo(user) < fee:
            raise InvoiceBalanceExhaustedError(
                balance=self._wallet_kobo(user),
                pack_price=WALLET_TOPUP_TIERS[0],
            )

    def deduct_invoice_balance(
        self, issuer_id: int, amount=None, *, paid_count: int = 0, commit: bool = True,
        reference: str | None = None, kind: str = "invoice_fee", fee_kobo: int | None = None,
    ) -> None:
        """Charge atomically, optionally inside the invoice transaction."""
        fee = fee_kobo if fee_kobo is not None else platform_fee_kobo(amount, channel="manual", paid_count=paid_count)
        # Lock the user row so concurrent deductions serialise and cannot both
        # read the same balance and overdraw the wallet (race condition).
        user = self.db.query(models.User).with_for_update().filter(models.User.id == issuer_id).one_or_none()
        if not user:
            raise UserNotFoundError()
        # Promo (non-cash) credit is spent first, so referral rewards only ever see real money.
        promo = int(
            self.db.query(models.User.wallet_promo_kobo).filter(models.User.id == issuer_id).scalar() or 0
        )
        promo_spent = min(fee, max(promo, 0))
        charged = (
            self.db.query(models.User)
            .filter(
                models.User.id == issuer_id,
                models.User.wallet_balance_kobo >= fee,
                models.User.wallet_promo_kobo >= promo_spent,
            )
            .update(
                {
                    models.User.wallet_balance_kobo: models.User.wallet_balance_kobo - fee,
                    models.User.wallet_promo_kobo: models.User.wallet_promo_kobo - promo_spent,
                },
                synchronize_session="fetch",
            )
        )
        if not charged:
            raise InvoiceBalanceExhaustedError(
                balance=self._wallet_kobo(user),
                pack_price=WALLET_TOPUP_TIERS[0],
            )
        from app.models.integrity_models import WalletEntry

        # The bulk UPDATE bypasses the ORM flush listener, so record the debit here.
        self.db.add(WalletEntry(
            user_id=issuer_id, amount_kobo=-fee, kind=kind, reference=reference, promo_kobo=-promo_spent,
        ))
        if _is_invoice_fee(kind):
            from app.services.referral_rewards import record_fee_charged

            record_fee_charged(self.db, issuer_id, reference, fee, "wallet", real_fee_kobo=fee - promo_spent)
        if commit:
            self.db.commit()
            self._sync_wallet_balance(user)
        logger.info("Wallet fee %s for user %s: %s", fee, issuer_id, "committed" if commit else "staged")

    def _sync_wallet_balance(self, user: models.User) -> None:
        try:
            from app.services.brevo_service import sync_low_balance_status
            from app.utils.async_utils import run_async

            run_async(sync_low_balance_status(user))
        except Exception as exc:
            logger.debug("Brevo low balance sync skipped: %s", exc)
