from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.bot.draft_store import delete_draft, encode_draft, load_draft, save_draft
from app.bot.message_delivery import (
    current_message_key,
    customer_delivery_status,
    invoice_delivery_context,
    reply_purpose,
    set_invoice_key,
)
from app.bot.whatsapp_client import WhatsAppClient
from app.core.config import settings
from app.core.exceptions import InvoiceBalanceExhaustedError, MissingBankDetailsError
from app.models import models
from app.services.invoice_pricing import resolve_unit_price
from app.services.invoice_service import build_invoice_service
from app.utils.currency_fmt import fmt_money, fmt_money_full, get_user_currency
from app.utils.pii import mask_phone

logger = logging.getLogger(__name__)

# ── Pending-price session store ─────────────────────────────────
# When a user sends quantity-only items ("5 wig, 10 shoe") and has
# no product catalog, the bot asks for prices and stores state here.
# Same ephemeral pattern as product_invoice_flow._carts.

_PRICE_TTL = 900  # 15 minutes


@dataclass
class PendingPriceSession:
    """Ephemeral state for invoice items awaiting user price input."""

    user_id: int
    lines: list[dict[str, Any]]  # [{description, quantity}, ...]
    data: dict[str, Any]  # original parsed data (name, phone, etc.)
    created_at: float = field(default_factory=time.time)

    @property
    def is_expired(self) -> bool:
        return (time.time() - self.created_at) > _PRICE_TTL


def get_pending_price_session(phone: str) -> PendingPriceSession | None:
    data = load_draft("prices", phone)
    if data is None:
        return None
    session = PendingPriceSession(**data)
    if session.is_expired:
        clear_pending_price_session(phone)
        return None
    return session


def clear_pending_price_session(phone: str) -> None:
    """Remove pending-price session for phone."""
    delete_draft("prices", phone)


def save_pending_price_session(phone: str, session: PendingPriceSession) -> None:
    save_draft(
        "prices",
        phone,
        {
            "user_id": session.user_id,
            "lines": session.lines,
            "data": session.data,
            "created_at": session.created_at,
        },
        _PRICE_TTL,
    )


class InvoiceIntentProcessor:
    """Handle the invoice creation intent extracted from NLP results."""

    def __init__(self, db: Session, client: WhatsAppClient):
        self.db = db
        self.client = client

    async def handle(self, sender: str, parse: Any, payload: dict[str, Any]) -> None:
        if getattr(parse, "intent", None) != "create_invoice":
            # Don't respond to non-invoice messages - let other processors handle them
            return

        data = getattr(parse, "entities", {})

        issuer_id = self._resolve_issuer_id(sender)
        if issuer_id is None:
            logger.warning("Unable to resolve issuer for WhatsApp sender: %s", sender)
            self.client.send_text(
                sender,
                "👋 Hi! I don't recognise this number yet.\n\n"
                "📲 *Already have an account?*\n"
                "Make sure this WhatsApp number is added "
                "in your profile at suoops.com/dashboard/settings\n\n"
                "🆕 *New to SuoOps?*\n"
                "Register free at suoops.com — start sending invoices "
                "via WhatsApp in under 2 minutes!",
            )
            return

        invoice_service = build_invoice_service(self.db, user_id=issuer_id)
        await self._create_invoice(invoice_service, issuer_id, sender, data, payload)

    @staticmethod
    def _best_description(data: dict[str, Any]) -> str | None:
        """Pick the best item description from parsed data, if any."""
        lines = data.get("lines") or []
        for line in lines:
            desc = (line.get("description") or "").strip()
            if desc and desc.lower() not in {"item", "service", "customer", ""}:
                return desc
        return None

    @staticmethod
    def _clarification_token(data: dict[str, Any]) -> str:
        identity = {
            "operation": data.get("source_message_key"),
            "question": data["clarification"],
            "editing": data.get("_editing_line", False),
        }
        return hashlib.sha256(encode_draft(identity).encode()).hexdigest()[:16]

    def send_clarification(self, sender: str, data: dict[str, Any]) -> None:
        question = data["clarification"]
        if question["kind"] == "multiple_items":
            question = question["items"][0]
        if data.get("_editing_line"):
            self.client.send_text(
                sender,
                f"Send the corrected *{question['description']}* item, for example "
                "*4 shirts at 6000 each* or *4 shirts total 6000*.\n"
                "Your customer, other items and due date are kept. Nothing changed or charged yet.",
            )
            return
        currency = data.get("currency", "NGN")
        if question["kind"] == "quantity_price":
            amount = fmt_money_full(Decimal(str(question["stated_amount"])), currency, convert=False)
            body = (
                f"Did you mean *{question['quantity']} {question['description']}* "
                f"for *{data.get('customer_name') or 'your customer'}*?\n"
                f"Is {amount} the total or the price of each item?\nNothing created or charged yet."
            )
            buttons = [
                {"id": "clarify_total", "title": f"{amount} total" if len(amount) <= 14 else "Use as total"},
                {"id": "clarify_each", "title": f"{amount} each" if len(amount) <= 15 else "Use as unit price"},
                {"id": "clarify_edit", "title": "Edit item"},
            ]
        elif question["kind"] == "confirm_amount":
            total_text = fmt_money_full(Decimal(str(data["amount"])), currency, convert=False)
            body = f"Please confirm the total: *{total_text}*.\nNothing created or charged yet."
            buttons = [
                {"id": "clarify_confirm", "title": "Confirm total"},
                {"id": "clarify_edit", "title": "Edit item"},
            ]
        else:
            body = (
                "I couldn't safely work out the price or quantity. "
                "Choose *Edit item*, or send the corrected invoice.\n"
                "Nothing created or charged yet."
            )
            buttons = [{"id": "clarify_edit", "title": "Edit item"}]
        token = self._clarification_token(data)
        for button in buttons:
            button["id"] = f"clarify_{token}_{button['id'].removeprefix('clarify_')}"
        if not self.client.send_interactive_buttons(sender, body, buttons):
            self.client.send_text(sender, body + "\nReply *total*, *each*, or *edit*. Type *cancel draft* to stop.")

    async def handle_clarification(self, sender: str, text: str) -> bool:
        draft = load_draft("clarification", sender)
        if draft is None:
            return False
        if draft["user_id"] != self._resolve_issuer_id(sender):
            self.client.send_text(sender, "This draft is not linked to your current account. Nothing was changed.")
            return True
        data = draft["data"]
        choice = text.strip().lower().removeprefix("clarify_")
        if text.strip().lower().startswith("clarify_"):
            token, _, action = choice.partition("_")
            if token != self._clarification_token(data) or action not in {"total", "each", "edit", "confirm"}:
                self.client.send_text(
                    sender, "That button belongs to an older question. Please use the latest choices."
                )
                self.send_clarification(sender, data)
                return True
            choice = action
        operation_key = data.get("source_message_key")
        if operation_key:
            existing = (
                self.db.query(models.Invoice)
                .filter(
                    models.Invoice.issuer_id == draft["user_id"],
                    models.Invoice.source_message_key == operation_key,
                )
                .one_or_none()
            )
            if existing is not None:
                self.resume_created_invoice(sender, existing)
                delete_draft("clarification", sender)
                return True
        if choice in {"cancel", "cancel draft"}:
            delete_draft("clarification", sender)
            self.client.send_text(sender, "Draft cancelled. No invoice created or fee charged.")
            return True
        if choice in {"edit", "edit item"}:
            question = data["clarification"]
            if question["kind"] == "multiple_items":
                question = question["items"][0]
            if question["kind"] == "quantity_price":
                data["_editing_line"] = True
                save_draft("clarification", sender, {"user_id": draft["user_id"], "data": data}, _PRICE_TTL)
                self.send_clarification(sender, data)
                return True
            from app.bot.onboarding_flow import start_guided_invoice

            start_guided_invoice(
                self.client,
                sender,
                draft["user_id"],
                customer_name=data.get("customer_name"),
                customer_phone=data.get("customer_phone"),
                description=self._best_description(data),
                lines=data.get("lines"),
                due_date=data.get("due_date"),
                db=self.db,
                currency=data.get("currency", "NGN"),
                owner_id=data.get("expected_owner_id"),
                customer_email=data.get("customer_email") or "",
            )
            delete_draft("clarification", sender)
            return True
        if re.match(r"^(?:invoice|bill|charge)\b", choice):
            from app.bot.nlp_service import NLPService

            parsed = NLPService().parse_text(text, caller_currency=data.get("currency", "NGN"))
            if parsed.intent == "create_invoice":
                corrected = dict(parsed.entities)
                for field_name in ("customer_name", "customer_phone", "customer_email"):
                    if not corrected.get(field_name) or corrected[field_name] == "Customer":
                        corrected[field_name] = data.get(field_name)
                service = build_invoice_service(self.db, user_id=draft["user_id"])
                invoice = await self._create_invoice(service, draft["user_id"], sender, corrected, {})
                if invoice is not None:
                    delete_draft("clarification", sender)
                return True
        question = data["clarification"]
        remaining_questions = []
        if question["kind"] == "multiple_items":
            remaining_questions = question["items"][1:]
            question = question["items"][0]
        edited_line = None
        if data.get("_editing_line"):
            from app.bot.nlp_service import NLPService

            edited = NLPService().parse_text(f"Invoice Draft, {text}", caller_currency=data.get("currency", "NGN"))
            edited_lines = edited.entities.get("lines") or []
            if (
                edited.intent != "create_invoice"
                or edited.entities.get("clarification")
                or len(edited_lines) != 1
                or edited_lines[0].get("unit_price") is None
                or edited.entities.get("amount", 0) <= 0
            ):
                self.send_clarification(sender, data)
                return True
            edited_line = edited_lines[0]
            data.pop("_editing_line")
        if question["kind"] == "quantity_price" and (choice in {"total", "each"} or edited_line is not None):
            quantity = int(question["quantity"])
            amount = Decimal(str(question["stated_amount"]))
            try:
                unit_price = resolve_unit_price(amount, quantity, "each" if choice == "each" else "total")
            except ValueError:
                if edited_line is not None:
                    unit_price = edited_line["unit_price"]
                else:
                    self.client.send_text(
                        sender,
                        "That total cannot be split evenly to two decimal places. "
                        "Choose *edit* to change the item, quantity or price. Nothing has been charged.",
                    )
                    return True
            lines = list(data["lines"])
            index = question.get("line_index", 0)
            lines[index] = edited_line or {
                **lines[index],
                "description": question["description"],
                "quantity": quantity,
                "unit_price": unit_price,
            }
            data["lines"] = lines
            if remaining_questions:
                data["clarification"] = (
                    remaining_questions[0]
                    if len(remaining_questions) == 1
                    else {"kind": "multiple_items", "items": remaining_questions}
                )
                save_draft("clarification", sender, {"user_id": draft["user_id"], "data": data}, _PRICE_TTL)
                self.send_clarification(sender, data)
                return True
            data["amount"] = sum(
                Decimal(str(line["unit_price"])) * line.get("quantity", 1)
                for line in lines
                if line.get("unit_price") is not None
            )
        elif question["kind"] == "confirm_amount" and choice in {"confirm", "confirm total", "yes"}:
            data["amount_confirmed"] = True
        else:
            self.send_clarification(sender, data)
            return True
        data.pop("clarification")
        service = build_invoice_service(self.db, user_id=draft["user_id"])
        invoice = await self._create_invoice(service, draft["user_id"], sender, data, {})
        if invoice is not None:
            delete_draft("clarification", sender)
        return True

    def resume_created_invoice(self, sender: str, invoice: models.Invoice) -> None:
        """Recover notification work without replaying a financial operation."""
        set_invoice_key(invoice.source_message_key)
        data = {"customer_phone": invoice.customer.phone if invoice.customer else None}
        service = build_invoice_service(self.db, user_id=invoice.issuer_id)
        with invoice_delivery_context(invoice.id):
            pending = self._notify_customer(invoice, data, invoice.issuer_id) if data["customer_phone"] else False
        with reply_purpose("invoice.receipt"):
            self._notify_business(
                sender,
                invoice,
                service,
                invoice.issuer_id,
                whatsapp_pending=pending,
                no_contact_info=not data["customer_phone"],
            )

    def _enforce_quota(self, invoice_service, issuer_id: int, sender: str) -> bool:
        """Check invoice balance before creating invoice. Returns (can_create, balance)."""
        try:
            quota_check = invoice_service.check_invoice_quota(issuer_id)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to check quota: %s", exc)
            raise

        # Don't show warning here - we'll show remaining count AFTER successful creation
        # This prevents confusing UX when invoice creation succeeds

        if quota_check.get("can_create"):
            return True

        # Wallet is empty — offer a one-tap top-up, or the storefront (where the
        # customer pays online, so no wallet is needed).
        balance_naira = quota_check.get("wallet_balance_naira", 0)
        topup_from = quota_check.get("topup_from", 1250)
        body = (
            "🚫 *Your invoice wallet is empty.*\n\n"
            f"Balance: *₦{balance_naira:,.0f}*\n\n"
            f"Top up (from ₦{topup_from:,}) to keep creating invoices — or share "
            "your storefront so customers order and pay you online (no wallet "
            "needed).\n\n"
            "What would you like to do?"
        )
        sent_buttons = False
        try:
            send_buttons = getattr(self.client, "send_interactive_buttons", None)
            if callable(send_buttons):
                sent_buttons = bool(
                    send_buttons(
                        sender,
                        body,
                        [
                            {"id": "quota_topup", "title": "💳 Top up"},
                            {"id": "quota_store", "title": "🛒 My storefront"},
                            {"id": "quota_later", "title": "⏰ Later"},
                        ],
                    )
                )
        except Exception:
            logger.exception("failed to send wallet top-up buttons")
            sent_buttons = False
        if not sent_buttons:
            self.client.send_text(
                sender,
                body + "\n\n• *Top up:* suoops.com/dashboard/billing/purchase\n"
                "• *Storefront:* suoops.com/dashboard/settings",
            )
        return False

    async def _create_invoice(
        self,
        invoice_service,
        issuer_id: int,
        sender: str,
        data: dict[str, Any],
        payload: dict[str, Any],
    ) -> models.Invoice | None:
        from app.api.dependencies import get_data_owner_id
        from app.services.invoice_service import build_invoice_service

        actor_id = issuer_id
        owner_id = get_data_owner_id(actor_id, self.db)
        expected_owner = data.get("expected_owner_id", owner_id)
        if expected_owner != owner_id:
            self.client.send_text(sender, "Your business account changed. Cancel this draft before starting again.")
            return None
        if owner_id != issuer_id:
            invoice_service = build_invoice_service(self.db, user_id=owner_id)
        source_key = data.get("source_message_key") or current_message_key()
        if source_key is None and data.get("clarification"):
            source_key = secrets.token_hex(32)
        set_invoice_key(source_key)
        data = dict(data)
        data["expected_owner_id"] = owner_id
        if source_key:
            existing = (
                self.db.query(models.Invoice)
                .filter(
                    models.Invoice.issuer_id == owner_id,
                    models.Invoice.source_message_key == source_key,
                )
                .one_or_none()
            )
            if existing is not None:
                self.resume_created_invoice(sender, existing)
                return existing
        if data.get("amount") is not None:
            data["amount"] = Decimal(str(data["amount"]))
        if source_key:
            data["source_message_key"] = source_key
        if data.get("clarification"):
            save_draft("clarification", sender, {"user_id": issuer_id, "data": data}, _PRICE_TTL)
            self.send_clarification(sender, data)
            return
        # ── Resolve prices from inventory for quantity-only items ──
        amount = data.get("amount", 0)
        lines = data.get("lines", [])
        needs_price = any(line.get("unit_price") is None for line in lines)

        has_named_items = any(
            (line.get("description") or "").strip().lower() not in {"", "item", "service"} for line in lines
        )
        if needs_price and lines and has_named_items:
            resolved = self._resolve_prices_from_inventory(
                issuer_id,
                lines,
                sender,
                data=data,
            )
            if resolved is None:
                return  # error already sent to user
            data["lines"] = resolved
            amount = sum(Decimal(str(line["unit_price"])) * line.get("quantity", 1) for line in resolved)
            data["amount"] = amount

        # ── Guard: reject zero / trivially-small amounts early ──
        amount = data.get("amount", 0)
        if not amount or amount <= 0:
            # Try to start a guided slot-fill flow with whatever we
            # already extracted (name, phone). That's friendlier than
            # dumping a rigid format guide and forcing the user to start
            # over.
            from app.bot.onboarding_flow import start_guided_invoice

            start_guided_invoice(
                self.client,
                sender,
                issuer_id,
                customer_name=data.get("customer_name") or None,
                customer_phone=data.get("customer_phone") or None,
                description=self._best_description(data),
                db=self.db,
                currency=data.get("currency", "NGN"),
                owner_id=owner_id,
                customer_email=data.get("customer_email") or "",
            )
            return

        inv_currency = data.get("currency", "NGN")
        if inv_currency != "NGN":
            self.client.send_text(sender, "Please enter the invoice amount in naira. Your buyer chooses how to pay.")
            return
        min_amount = 1 if inv_currency == "USD" else 100
        if amount < min_amount:
            if inv_currency == "USD":
                self.client.send_text(
                    sender,
                    f"⚠️ Amount ${amount:,.2f} seems too low.\n\n"
                    "Minimum invoice amount is $1.\n"
                    "Did you mean a larger number?\n\n"
                    "💡 *TIP:* Type *naira* to switch back to Naira",
                )
            else:
                currency = get_user_currency(self.db, owner_id)
                self.client.send_text(
                    sender,
                    f"⚠️ Amount {fmt_money(amount, currency)} seems too low.\n\n"
                    "Minimum invoice amount is ₦100.\n"
                    "Did you mean a larger number?\n\n"
                    "💡 *TIP:* Amount should be a number (e.g. 5000 or 5,000)",
                )
            return

        # ── Guard: missing customer name ──
        customer_name = data.get("customer_name", "")
        if not customer_name or customer_name == "Customer":
            from app.bot.onboarding_flow import start_guided_invoice

            start_guided_invoice(
                self.client,
                sender,
                issuer_id,
                customer_phone=data.get("customer_phone"),
                description=self._best_description(data),
                amount=float(amount),
                lines=data.get("lines"),
                due_date=data.get("due_date"),
                db=self.db,
                currency=inv_currency,
                owner_id=owner_id,
                customer_email=data.get("customer_email") or "",
            )
            return

        # Check for potentially malformed amounts BEFORE creating invoice
        lines = data.get("lines", [])

        # Detect suspicious patterns that suggest parsing errors
        # Thresholds are currency-aware (USD amounts are much smaller than NGN)
        is_suspicious = False
        suspicious_reason = ""

        low_multi = 5 if inv_currency == "USD" else 500
        low_single_lo = 1 if inv_currency == "USD" else 100
        low_single_hi = 10 if inv_currency == "USD" else 1000
        high_cap = 50_000 if inv_currency == "USD" else 5_000_000

        # 1. Very small amount with multiple line items could mean parsing issues
        if amount < low_multi and len(lines) >= 2:
            is_suspicious = True
            suspicious_reason = "very small total with multiple items"

        # 2. Amount that looks like a partial number
        if low_single_lo <= amount < low_single_hi and len(lines) == 1:
            # Could be intentional or parsing error - just log
            logger.info(
                "Small invoice amount %s%s - may be intentional or parsing issue",
                "$" if inv_currency == "USD" else "₦",
                amount,
            )

        # 3. Suspiciously large amounts (possible concatenation error)
        if amount > high_cap:
            is_suspicious = True
            suspicious_reason = "unusually large amount"

        if is_suspicious and not data.get("amount_confirmed"):
            logger.warning(
                "Suspicious invoice amount %s%s (%s) - raw data: %s",
                "$" if inv_currency == "USD" else "₦",
                amount,
                suspicious_reason,
                data,
            )
            data["clarification"] = {"kind": "confirm_amount"}
            save_draft("clarification", sender, {"user_id": issuer_id, "data": data}, _PRICE_TTL)
            self.send_clarification(sender, data)
            return

        if not self._enforce_quota(invoice_service, owner_id, sender):
            return None
        try:
            if isinstance(data.get("due_date"), str):
                due_date = dt.datetime.fromisoformat(data["due_date"])
                data["due_date"] = due_date.replace(tzinfo=due_date.tzinfo or dt.timezone.utc)
            data["channel"] = "whatsapp"
            invoice = invoice_service.create_invoice(
                issuer_id=owner_id, data=data, created_by_user_id=actor_id,
            )
        except InvoiceBalanceExhaustedError as exc:
            # Invoice balance exhausted - caught by exception type
            logger.warning("Invoice balance exhausted for user %s: %s", issuer_id, exc)
            self.client.send_text(
                sender,
                "🚫 *Your invoice wallet is too low.*\n\n"
                "Top up to keep creating invoices:\n"
                "• ₦1,250 · ₦5,000 · ₦20,000\n\n"
                "Or share your storefront so customers order & pay you online.\n\n"
                "Top up: suoops.com/dashboard/billing/purchase",
            )
            return
        except MissingBankDetailsError:
            logger.warning("Missing bank details for user %s", issuer_id)
            self.client.send_text(
                sender,
                "🏦 *Please add your bank details first!*\n\n"
                "Your invoice message is correct ✅ but I need your bank "
                "account info to include on the invoice.\n\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "📱 *How to add:*\n"
                "━━━━━━━━━━━━━━━━━━━━━\n\n"
                "1. Go to suoops.com/dashboard/settings\n"
                "2. Add your *Bank Name*\n"
                "3. Add your *Account Number*\n"
                "4. Add your *Account Name*\n\n"
                "Once done, come back and send your invoice again! 🚀",
            )
            return
        except Exception:
            self.db.rollback()
            logger.exception("Invoice creation failed; this is not a formatting error")
            raise

        # Send notifications via all channels (Email only - WhatsApp handled separately by _notify_customer)
        customer_email = data.get("customer_email")
        customer_phone = data.get("customer_phone")

        # Track if there's no contact info at all
        no_contact_info = not customer_email and not customer_phone

        # Only send email notification here - WhatsApp is handled by _notify_customer to avoid duplicates
        results = {"email": False, "whatsapp": False}
        if customer_email:
            try:
                from app.services.notification.service import NotificationService

                service = NotificationService()
                results["email"] = await service.send_invoice_email(invoice, customer_email, invoice.pdf_url)
            except Exception as exc:
                logger.error("Failed to send invoice email: %s", exc)

        with invoice_delivery_context(invoice.id):
            whatsapp_pending = self._notify_customer(invoice, data, owner_id) if customer_phone else False
        with reply_purpose("invoice.receipt"):
            self._notify_business(
                sender, invoice, invoice_service, owner_id, customer_email, results, whatsapp_pending, no_contact_info
            )
        return invoice

    def _notify_business(
        self,
        sender: str,
        invoice,
        invoice_service,
        issuer_id: int,
        customer_email: str | None = None,
        notification_results: dict[str, bool] | None = None,
        whatsapp_pending: bool = False,
        no_contact_info: bool = False,
    ) -> None:
        customer_name = getattr(invoice.customer, "name", "N/A") if invoice.customer else "N/A"

        # Unified status label: ``pending`` and ``awaiting_confirmation``
        # both mean "not paid yet" from the business user's perspective.
        # Showing two different labels for what is functionally the same
        # state confuses users (see whatsapp transcript review 2026-05).
        if invoice.status == "paid":
            status_display = "Paid"
        elif invoice.status in ("pending", "awaiting_confirmation"):
            status_display = "Awaiting Payment"
        else:
            status_display = invoice.status.replace("_", " ").title()

        # Short, human-friendly invoice reference for chat display.
        # The full ID (``INV-<32 hex>``) stays in the dashboard URL and
        # the PDF caption so deep links remain stable.
        full_id = invoice.invoice_id or ""
        if full_id.startswith("INV-") or full_id.startswith("EXP-"):
            short_id = f"{full_id[:4]}{full_id[4:10]}"
        else:
            short_id = full_id[:10] or full_id

        # Get the business's wallet balance (Naira) for a post-creation nudge.
        wallet_naira = None
        quota_check = None
        try:
            quota_check = invoice_service.check_invoice_quota(issuer_id)
            wallet_naira = quota_check.get("wallet_balance_naira", 0)
        except Exception:
            pass

        # Format due date for display
        due_display = ""
        if invoice.due_date:
            due_display = f"📅 Due: {invoice.due_date.strftime('%d %b %Y')}\n"

        # Display amount in the invoice's own currency
        inv_currency = getattr(invoice, "currency", "NGN") or "NGN"

        business_message = (
            f"✅ Invoice *{short_id}* created!\n\n"
            f"💰 Amount: {fmt_money_full(invoice.amount, inv_currency, convert=False)}\n"
            f"👤 Customer: {customer_name}\n"
            f"{due_display}"
            f"📊 Status: {status_display}\n"
        )

        # Show the wallet balance
        if wallet_naira is not None:
            icon = "📉" if wallet_naira < 500 else "👛"
            business_message += f"{icon} Wallet: ₦{wallet_naira:,.0f}\n"

        source_key = current_message_key()
        customer_phone = getattr(invoice.customer, "phone", None) if invoice.customer else None
        if customer_phone:
            delivery_status = customer_delivery_status(source_key) if source_key else "Delivery not confirmed."
            business_message += f"\n📱 Customer WhatsApp: {delivery_status}"
        if customer_email:
            email_accepted = notification_results and notification_results.get("email")
            business_message += "\n📧 Email accepted for delivery." if email_accepted else "\n📧 Email not confirmed."
        if no_contact_info:
            business_message += "\nNo customer contact supplied. Share the invoice link below."

        # Append low-wallet nudge to the same message (saves an API call)
        if wallet_naira is not None and wallet_naira < 500:
            business_message += (
                f"\n⚠️ Wallet low: ₦{wallet_naira:,.0f}.\n" "💳 Top up → suoops.com/dashboard/billing/purchase"
            )

        business_message += (
            f"\n\nView or share: {settings.FRONTEND_URL.rstrip('/')}/dashboard/invoices/{invoice.invoice_id}"
        )

        self.client.send_text(sender, business_message)

    def _notify_customer(self, invoice, data: dict[str, Any], issuer_id: int) -> bool:
        """
        Notify customer about their invoice via WhatsApp.

        ALWAYS uses template messages when configured because we cannot know
        server-side whether Meta's 24-hour messaging window is open.  Regular
        (non-template) messages silently fail with error 131047 when the
        window is closed.

        Returns True when a template was sent, False otherwise.
        """
        customer_phone = data.get("customer_phone")
        logger.info(
            "[NOTIFY] customer_phone from data: %s, invoice: %s", mask_phone(customer_phone), invoice.invoice_id
        )
        if not customer_phone:
            logger.warning("No customer phone for invoice %s", invoice.invoice_id)
            return False

        # Log opt-in status for debugging (but don't branch on it)
        customer = getattr(invoice, "customer", None)
        if customer:
            logger.info(
                "[NOTIFY] Customer check: id=%s, phone=%s, whatsapp_opted_in=%s",
                getattr(customer, "id", "?"),
                getattr(customer, "phone", "?"),
                getattr(customer, "whatsapp_opted_in", False),
            )
        else:
            logger.warning("[NOTIFY] No customer object on invoice %s", invoice.invoice_id)

        # Always prefer template messages -- they work outside the 24-hour
        # messaging window.  The template opens a new window so the PDF
        # document sent right after will also be delivered.
        has_template = bool(
            getattr(settings, "WHATSAPP_TEMPLATE_INVOICE_PAYMENT", None)
            or getattr(settings, "WHATSAPP_TEMPLATE_INVOICE", None)
        )

        if has_template:
            logger.info(
                "[NOTIFY] Sending template to customer %s for invoice %s",
                customer_phone,
                invoice.invoice_id,
            )
            pdf_delivered = self._send_template_only(invoice, customer_phone, issuer_id)
            if pdf_delivered:
                # The PDF rode along with the template (document header), so the
                # customer already has everything — nothing is pending a reply.
                self.db.commit()
                return False
            invoice.whatsapp_delivery_pending = True
            self.db.commit()
            return True

        # No templates configured -- fall back to regular messages (best effort).
        logger.warning(
            "[NOTIFY] No WhatsApp templates configured. "
            "Falling back to regular message for customer %s (invoice %s). "
            "Set WHATSAPP_TEMPLATE_INVOICE_PAYMENT or WHATSAPP_TEMPLATE_INVOICE env vars.",
            customer_phone,
            invoice.invoice_id,
        )
        self._send_full_invoice(invoice, customer_phone, issuer_id)
        return False

    def _send_template_only(self, invoice, customer_phone: str, issuer_id: int) -> bool:
        """Send the invoice template to the customer.

        Returns True when the invoice PDF was delivered inline with the template
        (the ``invoice_with_payment`` template carries the PDF in a document
        header), so the caller can skip the "reply to get your PDF" pending state.
        Returns False when only a basic text template was sent.
        """
        customer_name = getattr(invoice.customer, "name", "valued customer") if invoice.customer else "valued customer"
        amount_text = fmt_money_full(invoice.amount, getattr(invoice, "currency", "NGN") or "NGN", convert=False)
        items_text = self._build_items_text(invoice)

        frontend_url = getattr(settings, "FRONTEND_URL", "https://suoops.com")
        payment_link = f"{frontend_url.rstrip('/')}/pay/{invoice.invoice_id}"

        # Preferred: the invoice_with_payment template, which carries the PDF in a
        # DOCUMENT header (delivered even to first-time customers) and a short body
        # with no bank number — the customer pays via the link.
        payment_template = getattr(settings, "WHATSAPP_TEMPLATE_INVOICE_PAYMENT", None)
        pdf_url = invoice.pdf_url if (invoice.pdf_url or "").startswith("http") else None
        if payment_template and pdf_url:
            issuer = self._load_issuer(issuer_id)
            business_name = getattr(issuer, "business_name", None) or getattr(issuer, "name", None) or "your business"
            if self._send_invoice_doc_template(
                customer_phone,
                customer_name,
                business_name,
                getattr(invoice, "display_number", None) or invoice.invoice_id,
                amount_text,
                items_text,
                payment_link,
                pdf_url,
                payment_template,
            ):
                logger.info(
                    "[TEMPLATE] Sent invoice_with_payment (PDF attached) to %s for invoice %s",
                    customer_phone,
                    invoice.invoice_id,
                )
                return True
            logger.warning(
                "[TEMPLATE] invoice_with_payment failed for %s, falling back to basic template",
                customer_phone,
            )

        # Fallback: basic text template (no PDF header). The PDF is delivered when
        # the customer replies.
        fallback_template = getattr(settings, "WHATSAPP_TEMPLATE_INVOICE", None)
        if not fallback_template:
            # No basic template configured: best-effort deliver the details + PDF
            # directly so the customer isn't left with nothing (this reaches
            # opted-in / in-window customers; first-timers get it when they reply).
            logger.info(
                "[TEMPLATE] No basic template; sending full invoice + PDF directly to %s " "for invoice %s",
                customer_phone,
                invoice.invoice_id,
            )
            try:
                self._send_full_invoice(invoice, customer_phone, issuer_id)
            except Exception as exc:  # pragma: no cover - best effort
                logger.error("[TEMPLATE] Direct full-invoice send failed: %s", exc)
            return False

        items_with_cta = f"{items_text}. Reply 'Hi' to get payment details"
        logger.info(
            "[TEMPLATE] Sending basic template to %s for invoice %s",
            customer_phone,
            invoice.invoice_id,
        )
        template_sent = self._send_template(
            customer_phone,
            invoice.invoice_id,
            customer_name,
            amount_text,
            items_with_cta,
        )
        if not template_sent:
            logger.error(
                "[TEMPLATE] Failed to send basic template to %s for invoice %s.",
                customer_phone,
                invoice.invoice_id,
            )
        # A text template was sent (or failed): the PDF is not delivered inline,
        # so it still waits for the customer's reply.
        return False

    def _send_invoice_doc_template(
        self,
        customer_phone: str,
        customer_name: str,
        business_name: str,
        invoice_id: str,
        amount_text: str,
        items_text: str,
        payment_link: str,
        pdf_url: str,
        template_name: str,
    ) -> bool:
        """Send the short invoice template with the PDF as a document header.

        Body params (6): customer_name, business_name, invoice_id, amount, items,
        payment_link. No bank number — the customer pays via the link.
        """
        components = [
            {
                "type": "header",
                "parameters": [
                    {
                        "type": "document",
                        "document": {
                            "link": pdf_url,
                            "filename": f"Invoice-{invoice_id}.pdf",
                        },
                    }
                ],
            },
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": customer_name},
                    {"type": "text", "text": business_name},
                    {"type": "text", "text": invoice_id},
                    {"type": "text", "text": amount_text},
                    {"type": "text", "text": items_text},
                    {"type": "text", "text": payment_link},
                ],
            },
        ]
        return self.client.send_template(
            customer_phone,
            template_name=template_name,
            language=getattr(settings, "WHATSAPP_TEMPLATE_LANGUAGE", "en"),
            components=components,
        )

    def _send_full_invoice(self, invoice, customer_phone: str, issuer_id: int) -> None:
        """Send full invoice with payment details to opted-in customers.

        Sends only 2 messages:
        1. Payment link with bank details
        2. Invoice PDF document
        """
        issuer = self._load_issuer(issuer_id)
        amount_text = fmt_money_full(invoice.amount, getattr(invoice, "currency", "NGN") or "NGN", convert=False)

        logger.info(
            "[NOTIFY] Sending full invoice to %s for invoice %s", mask_phone(customer_phone), invoice.invoice_id
        )

        # Message 1: Payment link with bank details
        payment_link = self._build_payment_link_message(invoice, issuer)
        self.client.send_text(customer_phone, payment_link)

        # Message 2: Invoice PDF document
        if invoice.pdf_url and invoice.pdf_url.startswith("http"):
            self.client.send_document(
                customer_phone,
                invoice.pdf_url,
                f"Invoice-{getattr(invoice, 'display_number', None) or invoice.invoice_id}.pdf",
                f"Invoice {invoice.invoice_id} - {amount_text}",
            )

        # Clear pending flag if it was set
        if invoice.whatsapp_delivery_pending:
            invoice.whatsapp_delivery_pending = False
            self.db.commit()

    def handle_customer_optin(self, customer_phone: str) -> bool:
        """
        Handle when a customer replies to opt-in for WhatsApp messages.
        Marks customer as opted-in and sends payment details for recent invoices.

        Returns True if the sender is a customer with recent invoices.
        """

        from app.models import models
        from app.utils.phone import get_phone_variants

        # Normalize phone number for lookup - handle all Nigerian formats
        candidates = get_phone_variants(customer_phone)

        logger.info("[OPTIN] Looking up customer with phone %s", mask_phone(customer_phone))

        # Find ALL customers matching any phone format (might have duplicates from before normalization)
        customers = self.db.query(models.Customer).filter(models.Customer.phone.in_(list(candidates))).all()

        if not customers:
            logger.info("[OPTIN] No customer found for phone %s", mask_phone(customer_phone))
            return False

        # Get all customer IDs
        customer_ids = [c.id for c in customers]
        logger.info(
            "[OPTIN] Found %d customer record(s) for phone %s: %s",
            len(customers),
            customer_phone,
            customer_ids,
        )

        # Mark all matching customers as opted in
        for customer in customers:
            if not customer.whatsapp_opted_in:
                customer.whatsapp_opted_in = True
        self.db.commit()
        logger.info("[OPTIN] Customer(s) %s opted in to WhatsApp", customer_phone)

        # Check if this phone also belongs to a registered business (issuer)
        # We'll exclude invoices where they're BOTH the issuer and customer (self-invoices/tests)
        issuer_id = self._resolve_issuer_id(customer_phone)

        # Find invoices with whatsapp_delivery_pending=True - these are the ones just sent
        # via template that the customer is replying "OK" to
        recent_invoices_query = self.db.query(models.Invoice).filter(
            models.Invoice.customer_id.in_(customer_ids),
            models.Invoice.status.in_(["pending", "awaiting_confirmation", "paid"]),
            models.Invoice.whatsapp_delivery_pending == True,  # noqa: E712
        )

        # Exclude self-invoices: where the issuer is the same person messaging
        if issuer_id is not None:
            recent_invoices_query = recent_invoices_query.filter(models.Invoice.issuer_id != issuer_id)
            logger.info("[OPTIN] Excluding self-invoices for issuer_id=%s", issuer_id)

        recent_invoices = (
            recent_invoices_query.order_by(models.Invoice.created_at.desc())
            .limit(1)  # Only the most recent invoice awaiting PDF delivery
            .all()
        )

        if not recent_invoices:
            logger.info("[OPTIN] No invoices awaiting PDF reply for customer %s", mask_phone(customer_phone))

            # issuer_id already resolved above
            if issuer_id is not None:
                # They're a registered business - let the greeting handler deal with them
                # Return False so the adapter can send the appropriate business greeting
                logger.info("[OPTIN] User is a business with no pending invoices, deferring to greeting")
                return False
            else:
                # Just a customer with no pending invoices
                self.client.send_text(
                    customer_phone,
                    "👋 Thanks for your message!\n\n"
                    "No pending invoices right now. You'll get a notification here when a "
                    "business sends you one.",
                )
            return True

        # Send the invoice PDF - customer already has payment details from template
        invoice = recent_invoices[0]  # We only query 1 now
        amount_text = fmt_money_full(invoice.amount, getattr(invoice, "currency", "NGN") or "NGN", convert=False)

        logger.info("[OPTIN] Sending PDF for invoice %s", invoice.invoice_id)

        queued_pdf = False
        if invoice.pdf_url and invoice.pdf_url.startswith("http"):
            tip_suffix = (
                "\n\n💡 You're also a registered business! Type *help* to create your own invoices."
                if issuer_id is not None
                else ""
            )
            with invoice_delivery_context(invoice.id):
                queued_pdf = self.client.send_document(
                    customer_phone,
                    invoice.pdf_url,
                    f"Invoice-{getattr(invoice, 'display_number', None) or invoice.invoice_id}.pdf",
                    f"📄 Here's your invoice ({amount_text}){tip_suffix}",
                )
        if not queued_pdf:
            logger.warning("Invoice %s PDF was not queued after customer reply", invoice.invoice_id)
            payment_link = f"{settings.FRONTEND_URL.rstrip('/')}/pay/{invoice.invoice_id}"
            self.client.send_text(
                customer_phone,
                f"The PDF for invoice {invoice.invoice_id} is not available to send yet.\n\n"
                f"View your saved invoice here: {payment_link}\n"
                "You can reply again later for the PDF.",
            )
            return True

        # A queued PDF ends the reply wait; provider receipts confirm delivery separately.
        invoice.whatsapp_delivery_pending = False
        self.db.commit()

        # Check for OTHER unpaid invoices from any business
        other_pending = (
            self.db.query(models.Invoice)
            .filter(
                models.Invoice.customer_id.in_(customer_ids),
                models.Invoice.id != invoice.id,
                models.Invoice.status.in_(["pending", "awaiting_confirmation"]),
                models.Invoice.invoice_type == "revenue",
            )
            .all()
        )
        if other_pending:
            total = sum(float(inv.amount) for inv in other_pending)
            count = len(other_pending)
            s = "s" if count != 1 else ""
            self.client.send_text(
                customer_phone,
                f"📌 By the way, you also have *{count} other invoice{s}* "
                f"pending — totalling *₦{total:,.0f}*.\n\n"
                f"Reply *paid* when you've made payment.",
            )

        return True

    def handle_customer_paid(self, customer_phone: str) -> bool:
        """
        Handle when a customer replies 'PAID' to confirm payment.
        Changes invoice status to awaiting_confirmation and notifies business.

        Returns True if handled (even if no invoice found - to prevent other processors).
        """

        from app.models import models
        from app.services.invoice_service import build_invoice_service
        from app.utils.phone import get_phone_variants

        # Normalize phone number for lookup - build all possible formats
        candidates = get_phone_variants(customer_phone)

        logger.info("[PAID] Looking for customer with phone %s", mask_phone(customer_phone))

        # Find ALL customers matching any phone format (might have duplicates)
        customers = self.db.query(models.Customer).filter(models.Customer.phone.in_(list(candidates))).all()

        if not customers:
            logger.info("[PAID] No customer found for phone %s", mask_phone(customer_phone))
            # Send helpful message and return True to prevent other processors
            self.client.send_text(
                customer_phone,
                "ℹ️ I couldn't find any invoices associated with your number.\n\n"
                "If you received an invoice, please use the payment link provided, "
                "or contact the business directly.",
            )
            return True  # Return True to stop other processors

        # Get all customer IDs
        customer_ids = [c.id for c in customers]

        # Find the most recent pending invoice for ANY of these customers
        pending_invoice = (
            self.db.query(models.Invoice)
            .filter(
                models.Invoice.customer_id.in_(customer_ids),
                models.Invoice.status == "pending",
            )
            .order_by(models.Invoice.created_at.desc())
            .first()
        )

        if not pending_invoice:
            # Check if they have an awaiting_confirmation invoice already
            awaiting = (
                self.db.query(models.Invoice)
                .filter(
                    models.Invoice.customer_id.in_(customer_ids),
                    models.Invoice.status == "awaiting_confirmation",
                )
                .order_by(models.Invoice.created_at.desc())
                .first()
            )

            if awaiting:
                self.client.send_text(
                    customer_phone,
                    f"✅ Your payment for invoice {awaiting.invoice_id} is already being verified.\n\n"
                    "The business will confirm and send your receipt shortly.",
                )
                return True

            self.client.send_text(
                customer_phone,
                "ℹ️ You don't have any pending invoices at the moment.\n\n"
                "If you just made a payment, please wait for the business to send an invoice.",
            )
            return True

        # Use the invoice service to confirm transfer (same as clicking the button)
        status_component = build_invoice_service(self.db)
        try:
            status_component.confirm_transfer(pending_invoice.invoice_id)
            currency = getattr(pending_invoice, "currency", "NGN") or "NGN"
            amount_text = fmt_money_full(
                pending_invoice.amount,
                currency,
                convert=False,
            )

            self.client.send_text(
                customer_phone,
                f"✅ Thank you! Your payment confirmation for invoice {pending_invoice.invoice_id} "
                f"({amount_text}) "
                "has been sent to the business.\n\n"
                "📧 You'll receive your receipt once they verify the payment.",
            )
            logger.info(
                "[PAID] Customer %s confirmed payment for invoice %s",
                customer_phone,
                pending_invoice.invoice_id,
            )
            return True

        except HTTPException as exc:
            self.db.rollback()
            self.client.send_text(customer_phone, f"❌ {exc.detail}")
            return True
        except Exception as exc:
            logger.error("[PAID] Failed to confirm transfer: %s", exc)
            self.client.send_text(
                customer_phone,
                (
                    "❌ Sorry, there was an error processing your payment confirmation. "
                    "Please try again or contact the business."
                ),
            )
            return True

    def _load_issuer(self, issuer_id: int):
        from app.models import models

        return self.db.query(models.User).filter(models.User.id == issuer_id).one_or_none()

    def _build_items_text(self, invoice) -> str:
        """Build a text summary of invoice line items for WhatsApp template."""
        if not invoice.lines:
            # Fallback if no lines - use customer name or generic
            customer_name = getattr(invoice.customer, "name", "Service") if invoice.customer else "Service"
            return f"Service for {customer_name}"

        # Build items list (limit to avoid WhatsApp character limits)
        items = []
        for line in invoice.lines[:3]:  # Max 3 items to keep message short
            desc = line.description[:30] if len(line.description) > 30 else line.description
            if line.quantity > 1:
                items.append(f"{line.quantity}x {desc}")
            else:
                items.append(desc)

        if len(invoice.lines) > 3:
            items.append(f"...and {len(invoice.lines) - 3} more")

        return ", ".join(items)

    def _build_payment_link_message(self, invoice, issuer) -> str:
        """Build a customer message linking to the live invoice."""
        frontend_url = getattr(settings, "FRONTEND_URL", "https://suoops.com")
        payment_link = f"{frontend_url.rstrip('/')}/pay/{invoice.invoice_id}"
        amount_text = fmt_money_full(invoice.amount, getattr(invoice, "currency", "NGN") or "NGN", convert=False)
        biz_name = getattr(issuer, "business_name", None) or getattr(issuer, "name", "your vendor")

        # Build a line-items summary (max 3 lines)
        items_summary = ""
        inv_lines = getattr(invoice, "lines", None) or []
        if inv_lines:
            summaries = [f"  • {line.description}" for line in inv_lines[:3]]
            if len(inv_lines) > 3:
                summaries.append(f"  … and {len(inv_lines) - 3} more")
            items_summary = "\n".join(summaries)

        message = f"📄 *Invoice from {biz_name}*\nAmount: *{amount_text}*"
        if items_summary:
            message += f"\n\n📋 Items:\n{items_summary}"
        action = "View invoice & pay" if invoice.status == "pending" else "View invoice status"
        message += f"\n\n🔗 {action}:\n{payment_link}"
        message += "\n\n_Powered by SuoOps_"

        return message

    def _send_template(
        self,
        customer_phone: str,
        invoice_id: str,
        customer_name: str,
        amount_text: str,
        items_text: str,
    ) -> bool:
        template_name = getattr(settings, "WHATSAPP_TEMPLATE_INVOICE", None)
        logger.info(
            "[TEMPLATE] template_name=%s, language=%s",
            template_name,
            getattr(settings, "WHATSAPP_TEMPLATE_LANGUAGE", "en_US"),
        )
        if not template_name:
            logger.warning("[TEMPLATE] No template configured, skipping")
            return False

        components = [
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": customer_name},
                    {"type": "text", "text": invoice_id},
                    {"type": "text", "text": amount_text},
                    {"type": "text", "text": items_text},
                ],
            }
        ]

        return self.client.send_template(
            customer_phone,
            template_name=template_name,
            language=getattr(settings, "WHATSAPP_TEMPLATE_LANGUAGE", "en"),
            components=components,
        )

    # ── Inventory price resolution ──────────────────────────────────

    def _resolve_prices_from_inventory(
        self,
        issuer_id: int,
        lines: list[dict[str, Any]],
        sender: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | None:
        """Resolve unit prices for quantity-only line items from inventory.

        Returns the resolved lines list on success, or *None* if resolution
        failed (an error/prompt is sent to the user in that case).

        When *data* is provided and there is no product catalog (or no
        matches at all), the bot starts a conversational price-gathering
        session instead of simply blocking.
        """
        from decimal import Decimal

        from app.api.dependencies import get_data_owner_id
        from app.bot.product_invoice_flow import _fuzzy_match_product
        from app.services.inventory.product_service import ProductService

        owner_id = get_data_owner_id(issuer_id, self.db)
        try:
            product_svc = ProductService(self.db, owner_id)
            products, _ = product_svc.list_products(page=1, page_size=50)
        except Exception:
            logger.warning("Could not load products for user %s", issuer_id)
            products = []

        if not products:
            # No inventory — ask user for prices conversationally
            if data is not None:
                self._start_pending_price_session(sender, issuer_id, lines, data)
            else:
                item_names = ", ".join(line.get("description", "item") for line in lines)
                self.client.send_text(
                    sender,
                    f"❌ I see quantities for *{item_names}* but no prices.\n\n"
                    "Include prices like:\n"
                    "   `Invoice Tonye 08012345678, 5000 wig, 3000 shoe`",
                )
            return None

        product_cache: list[tuple[str, Any]] = [(p.name.lower(), p) for p in products]

        resolved: list[dict[str, Any]] = []
        unmatched: list[str] = []

        for line in lines:
            desc = (line.get("description") or "").lower().strip()
            qty = line.get("quantity", 1)

            match = _fuzzy_match_product(desc, product_cache)
            if match and match.selling_price:
                resolved.append(
                    {
                        "description": match.name,
                        "quantity": qty,
                        "unit_price": Decimal(str(match.selling_price)),
                        "product_id": match.id,
                    }
                )
            else:
                unmatched.append(line.get("description", "item"))

        if unmatched:
            missing = ", ".join(unmatched)
            currency = get_user_currency(self.db, issuer_id)

            # If SOME matched, show what we found
            if resolved:
                found = ", ".join(
                    f"{r['quantity']}x {r['description']} ({fmt_money(r['unit_price'], currency, convert=False)})"
                    for r in resolved
                )
                self.client.send_text(
                    sender,
                    f"⚠️ I found some items but not all:\n"
                    f"✅ {found}\n"
                    f"❌ Not found: *{missing}*\n\n"
                    "💡 *Fix:* Add prices for the missing items:\n"
                    f"  `Invoice ..., 5000 {unmatched[0].lower()}`\n\n"
                    "Or type *products* to add them to your catalog.",
                )
            else:
                # Nothing matched — ask for prices conversationally
                if data is not None:
                    self._start_pending_price_session(sender, issuer_id, lines, data)
                else:
                    self.client.send_text(
                        sender,
                        f"❌ I couldn't find *{missing}* in your product catalog.\n\n"
                        "Include prices like:\n"
                        "   `Invoice Tonye 08012345678, 5000 wig, 3000 shoe`",
                    )
            return None

        return resolved

    # ── Conversational price gathering ──────────────────────────────

    def _start_pending_price_session(
        self,
        sender: str,
        issuer_id: int,
        lines: list[dict[str, Any]],
        data: dict[str, Any],
    ) -> None:
        """Store a pending-price session and prompt user for prices."""
        session = PendingPriceSession(
            user_id=issuer_id,
            lines=[
                {
                    "description": line.get("description", "item"),
                    "quantity": line.get("quantity", 1),
                }
                for line in lines
            ],
            data={k: v for k, v in data.items() if k not in ("lines", "amount")},
        )
        save_pending_price_session(sender, session)
        self.send_price_prompt(sender, session)

    def send_price_prompt(self, sender: str, session: PendingPriceSession) -> None:
        items_list = "\n".join(
            f"  {i + 1}. {line['description'].title()} (×{line['quantity']})" for i, line in enumerate(session.lines)
        )
        customer = session.data.get("customer_name", "your customer")
        n = len(session.lines)
        example = ", ".join(["5000"] * n)

        self.client.send_text(
            sender,
            f"📝 *Invoice for {customer}*\n\n"
            f"I see {n} item{'s' if n > 1 else ''} but need prices:\n"
            f"{items_list}\n\n"
            f"💰 *Reply with the price per item:*\n"
            f"  e.g. `{example}`\n\n"
            f"Type *cancel* to start over.",
        )

    async def handle_price_reply(self, sender: str, text: str) -> bool:
        """Handle a price reply for pending quantity-only items.

        Returns *True* if the message was handled, *False* if there is
        no active pending-price session.
        """
        session = get_pending_price_session(sender)
        if not session:
            return False

        prices = self._parse_price_reply(text, session.lines)
        if prices is None:
            n = len(session.lines)
            items_list = "\n".join(
                f"  {i + 1}. {line['description'].title()} (×{line['quantity']})"
                for i, line in enumerate(session.lines)
            )
            self.client.send_text(
                sender,
                f"🤔 I couldn't read the prices.\n\n"
                f"Items:\n{items_list}\n\n"
                f"Reply with {n} price{'s' if n > 1 else ''} separated by commas:\n"
                f"  e.g. `{', '.join(['5000'] * n)}`\n\n"
                f"Type *cancel* to start over.",
            )
            return True

        from decimal import Decimal

        resolved_lines: list[dict[str, Any]] = []
        total = Decimal("0")
        for line, price in zip(session.lines, prices):
            unit_price = Decimal(str(price))
            qty = line.get("quantity", 1)
            resolved_lines.append(
                {
                    "description": line["description"],
                    "quantity": qty,
                    "unit_price": unit_price,
                }
            )
            total += unit_price * qty

        # Rebuild the full data dict
        data: dict[str, Any] = dict(session.data)
        data["lines"] = resolved_lines
        data["amount"] = total

        issuer_id = session.user_id
        invoice_service = build_invoice_service(self.db, user_id=issuer_id)
        invoice = await self._create_invoice(invoice_service, issuer_id, sender, data, {})
        if invoice is not None:
            clear_pending_price_session(sender)

        return True

    @staticmethod
    def _parse_price_reply(text: str, lines: list[dict[str, Any]]) -> list[float] | None:
        """Extract prices from a user's reply.

        Handles:
          • ``5000, 3000, 2000``       (comma-separated)
          • ``5,000  3,000  2,000``    (thousand-formatted, space-sep)
          • ``5000 wig, 3000 shoe``    (price + item name)
          • ``5000``                   (single item)

        Returns a list matching the order of *lines*, or *None*.
        """
        text = text.strip()
        n = len(lines)

        # Normalise thousand-separator commas: "5,000" → "5000"
        cleaned = re.sub(r"(\d),(\d{3})(?!\d)", r"\1\2", text)
        cleaned = re.sub(r"(\d),(\d{3})(?!\d)", r"\1\2", cleaned)  # e.g. 1,000,000

        raw_numbers = re.findall(r"\d+(?:\.\d+)?", cleaned)
        numbers = [float(x) for x in raw_numbers]

        # Exact count → positional mapping
        if len(numbers) == n:
            return numbers

        # More numbers than items → try matching by item name
        if len(numbers) > n:
            parts = re.split(r"[,\n]", cleaned)
            matched: list[float] = []
            for line in lines:
                desc = (line.get("description") or "").lower().strip()
                for part in parts:
                    part_lower = part.lower().strip()
                    part_nums = re.findall(r"\d+(?:\.\d+)?", part)
                    if part_nums and desc in part_lower:
                        matched.append(float(part_nums[0]))
                        break
            if len(matched) == n:
                return matched

        # Single item, at least one number
        if n == 1 and numbers:
            return [numbers[0]]

        return None

    @staticmethod
    def _phone_set_recently(user) -> bool:
        """Whether the account's phone was saved (or the account created) in the last 24h."""
        from app.services.otp_service import PHONE_CLAIM_WINDOW_SECONDS, phone_claimed_recently

        if phone_claimed_recently(user.id, user.phone):
            return True
        created = user.created_at
        if created is None:
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=dt.UTC)
        return dt.datetime.now(dt.UTC) - created <= dt.timedelta(seconds=PHONE_CLAIM_WINDOW_SECONDS)

    def _resolve_issuer_id(self, sender_phone: str | None) -> int | None:
        from app.models import models
        from app.utils.phone import get_phone_variants

        if not sender_phone:
            return None

        candidates = get_phone_variants(sender_phone)
        if not candidates:
            return None

        logger.info("[RESOLVE_ISSUER] Looking for user with phone %s", mask_phone(sender_phone))

        # First try verified phones
        user = (
            self.db.query(models.User)
            .filter(
                models.User.phone.in_(list(candidates)),
                models.User.phone_verified.is_(True),
            )
            .first()
        )

        if user:
            logger.info("Resolved WhatsApp %s → User ID %s", mask_phone(sender_phone), user.id)
            return user.id

        # Auto-verify: an account claimed this number recently and it is now messaging
        # from it — WhatsApp guarantees the sender's number, so this proves ownership.
        # A number claimed long ago is not bound (it must be re-saved first), and when
        # several accounts claim it we can't tell whose it is, so none is bound: the
        # owner proves it with a code from the dashboard instead.
        from app.services.phone_claims import confirm_phone, recent_claimants

        claimants = {u.id: u for u in recent_claimants(self.db, candidates)}
        legacy = (
            self.db.query(models.User)
            .filter(
                models.User.phone.in_(list(candidates)),
                models.User.phone_verified.is_(False),
            )
            .all()
        )
        for unverified_user in legacy:
            if self._phone_set_recently(unverified_user):
                claimants.setdefault(unverified_user.id, unverified_user)
            else:
                logger.info("Not auto-verifying stale phone claim for user %s", unverified_user.id)
        if len(claimants) == 1:
            (claimant,) = claimants.values()
            phone = claimant.pending_phone if claimant.pending_phone in candidates else claimant.phone
            try:
                confirm_phone(self.db, claimant, phone)
                self.db.commit()
            except Exception:  # noqa: BLE001 - e.g. a concurrent verification took the number
                self.db.rollback()
                logger.exception("Could not auto-verify phone for user %s", claimant.id)
                return None
            logger.info(
                "Auto-verified phone for user %s (sender: %s)",
                claimant.id,
                mask_phone(sender_phone),
            )
            return claimant.id
        if claimants:
            logger.warning(
                "Not auto-verifying %s: claimed by %d accounts", mask_phone(sender_phone), len(claimants),
            )

        logger.warning("No user found for WhatsApp number: %s", mask_phone(sender_phone))
        return None
