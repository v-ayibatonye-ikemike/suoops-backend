from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
from typing import Any

from redis.exceptions import RedisError
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id
from app.bot.business_workflows import KIND as BUSINESS_ACTION_KIND
from app.bot.business_workflows import BusinessWorkflows
from app.bot.conversation_commands import command_text, match_command
from app.bot.conversation_window import mark_conversation_active
from app.bot.draft_store import DraftStorageError, delete_draft, get_draft_message_key, load_draft
from app.bot.expense_intent_processor import ExpenseIntentProcessor
from app.bot.invoice_intent_processor import (
    InvoiceIntentProcessor,
    clear_pending_price_session,
    get_pending_price_session,
)
from app.bot.message_delivery import (
    current_invoice_key,
    current_message_key,
    customer_delivery_status,
    mark_processing_failed,
)
from app.bot.message_extractor import extract_message
from app.bot.nlp_service import NLPService
from app.bot.onboarding_flow import (
    clear_onboarding,
    get_onboarding_session,
    handle_onboarding_reply,
    send_current_prompt,
)
from app.bot.product_invoice_flow import ProductInvoiceFlow, clear_cart, get_cart
from app.bot.support_handler import SupportHandler
from app.bot.voice_message_processor import VoiceMessageProcessor
from app.bot.whatsapp_client import WhatsAppClient
from app.core.config import settings
from app.models import models
from app.services.ai.copilot import CommerceCopilotService
from app.services.analytics_service import (
    calculate_cash_position,
    calculate_customer_metrics,
    calculate_invoice_metrics,
    calculate_revenue_metrics,
    get_conversion_rate,
    get_date_range,
    revenue_invoice_filters,
)
from app.services.invoice_service import build_invoice_service
from app.services.merchant_retention import record_delivery, record_response, set_consent, whatsapp_event_time
from app.services.support_incidents import lock_support_identity
from app.services.support_tickets import NO_CONTACT_EMAIL, persist_new_ticket
from app.utils.currency_fmt import fmt_money, get_user_currency
from app.utils.phone import get_phone_variants

logger = logging.getLogger(__name__)

__all__ = ["WhatsAppClient", "WhatsAppHandler"]

_GREETINGS = {
    "hi",
    "hello",
    "hey",
    "good morning",
    "good afternoon",
    "good evening",
    "start",
    "yo",
    "sup",
    "what's up",
    "whats up",
    "howdy",
    "hiya",
}


class WhatsAppHandler:
    """Route incoming WhatsApp messages to the appropriate processors."""

    def __init__(self, client: WhatsAppClient, nlp: NLPService, db: Session):
        self.client = client
        self.db = db
        self.nlp = nlp
        self._speech_service = None

        self.invoice_processor = InvoiceIntentProcessor(db=db, client=client)
        self.expense_processor = ExpenseIntentProcessor(db=db, client=client)
        self.support_handler = SupportHandler(db=db, client=client)
        self.product_flow = ProductInvoiceFlow(db=db, client=client)
        self.business_flow = BusinessWorkflows(
            db, client, lambda sender: self.invoice_processor._resolve_issuer_id(sender),
        )
        self.voice_processor = VoiceMessageProcessor(
            client=client,
            nlp=nlp,
            invoice_processor=self.invoice_processor,
            speech_service_factory=self._get_speech_service,
            text_handler=self._handle_text_message,
        )

    def _handle_read_command(self, sender: str, text: str) -> bool:
        routes = (
            ({"orders"}, self._send_order_status),
            ({"status"}, self._send_quick_status),
            ({"owed"}, self._send_owed_list),
            ({"report"}, self._send_analytics),
            ({"help"}, self._send_help_guide),
            ({"full guide"}, self._send_full_help_guide),
            ({"account"}, self._send_account_status),
            ({"wallet"}, self._send_wallet),
            ({"storefront"}, self._send_storefront_link),
            ({"tax report"}, self._send_tax_report),
            (_GREETINGS, self._send_business_greeting),
        )
        for commands, respond in routes:
            if text not in commands:
                continue
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is None:
                if text in _GREETINGS or text in {"help", "menu", "guide", "how", "instructions", "commands"}:
                    return False
                self.client.send_text(sender, "Link your WhatsApp number to your business at suoops.com to view this.")
                return True
            if text not in _GREETINGS or not self.invoice_processor.handle_customer_optin(sender):
                respond(sender, issuer_id)
            return True
        return False

    def _send_draft_guidance(self, sender: str) -> bool:
        from app.bot.business_workflows import current_action

        business = current_action(sender)
        if business and business.result is None:
            return self.business_flow.resume(sender)
        onboarding = get_onboarding_session(sender)
        cart = get_cart(sender)
        pending = get_pending_price_session(sender)
        active = onboarding or cart or pending
        if active is None:
            return False
        actor_id = self.invoice_processor._resolve_issuer_id(sender)
        if actor_id is None or active.user_id != actor_id:
            self.client.send_text(
                sender,
                "This draft belongs to a different business account. Type *cancel draft* before starting again.",
            )
            return True

        if onboarding:
            send_current_prompt(self.client, sender, onboarding)
        elif cart:
            summary = cart.cart_summary_fmt(get_user_currency(self.db, actor_id)) if cart.items else ""
            next_step = (
                "Reply with items and quantities, e.g. `2 wig, 1 shoe`. Type *products* to browse or *search wig*."
                if cart.step == "awaiting_items"
                else "Reply with the customer's name and phone, e.g. `Joy 08012345678`, to create this invoice. "
                "Type *more* to add items."
            )
            self.client.send_text(
                sender,
                f"*Your product invoice draft*\n{summary}\n\n{next_step}\n*cancel draft* discards this draft.",
            )
        elif pending:
            self.invoice_processor.send_price_prompt(sender, pending)
        return True

    def _resume_applied_draft(self, sender: str, message_key: str) -> bool:
        if get_draft_message_key(BUSINESS_ACTION_KIND, sender) == message_key:
            return self.business_flow.resume(sender)
        onboarding = get_onboarding_session(sender)
        cart = get_cart(sender)
        if onboarding and onboarding.last_message_key == message_key:
            clarification = load_draft("clarification", sender)
            if clarification and clarification["user_id"] == onboarding.user_id:
                delete_draft("clarification", sender)
            return self._send_draft_guidance(sender)
        if cart and cart.last_message_key == message_key:
            return self._send_draft_guidance(sender)
        if get_draft_message_key("prices", sender) == message_key:
            return self._send_draft_guidance(sender)
        if get_draft_message_key("clarification", sender) == message_key:
            draft = load_draft("clarification", sender)
            if draft and draft["user_id"] == self.invoice_processor._resolve_issuer_id(sender):
                self.invoice_processor.send_clarification(sender, draft["data"])
                return True
        return False

    def _clear_completed_drafts(self, sender: str, issuer_id: int) -> None:
        onboarding = get_onboarding_session(sender)
        cart = get_cart(sender)
        prices = get_pending_price_session(sender)
        if onboarding and onboarding.user_id == issuer_id:
            clear_onboarding(sender)
        if cart and cart.user_id == issuer_id:
            clear_cart(sender)
        if prices and prices.user_id == issuer_id:
            clear_pending_price_session(sender)
        clarification = load_draft("clarification", sender)
        if clarification and clarification["user_id"] == issuer_id:
            delete_draft("clarification", sender)

    def _send_order_status(self, sender: str, issuer_id: int) -> None:
        from urllib.parse import quote

        from app.services.escrow_service import order_next_step

        issuer_id = get_data_owner_id(issuer_id, self.db)
        rows = (
            self.db.query(models.StorefrontOrderEscrow, models.Invoice.invoice_id)
            .join(models.Invoice, models.Invoice.id == models.StorefrontOrderEscrow.invoice_id)
            .filter(
                models.StorefrontOrderEscrow.seller_id == issuer_id,
                models.Invoice.issuer_id == issuer_id,
                models.StorefrontOrderEscrow.status.in_(["held", "disputed", "refund_pending"]),
            )
            .order_by(models.StorefrontOrderEscrow.created_at.desc(), models.StorefrontOrderEscrow.id.desc())
            .limit(10)
            .all()
        )
        if not rows:
            self.client.send_text(sender, "You have no active paid storefront orders to fulfil or review.")
            return
        frontend = settings.FRONTEND_URL.rstrip("/")
        lines = ["*Your active storefront orders* (up to 10)", ""]
        for escrow, invoice_id in rows:
            lines.extend(
                [
                    f"*{invoice_id}*",
                    order_next_step(escrow),
                    f"{frontend}/dashboard/invoices/{quote(invoice_id, safe='')}",
                    "",
                ]
            )
        lines.append(
            "Open an order to take the next step. Courier booking needs your ready confirmation and package photo. "
            "Nothing was changed by this status check."
        )
        self.client.send_text(sender, "\n".join(lines))

    def _check_inventory_access(self, sender: str) -> bool:
        """Check if the sender has PRO plan access for inventory/product features.

        Returns True if access is granted, False if blocked (sends upsell message).
        """
        issuer_id = self.invoice_processor._resolve_issuer_id(sender)
        if issuer_id is None:
            self.client.send_text(
                sender,
                "❌ Your WhatsApp number isn't linked to a business account.\n"
                "Register at suoops.com to start invoicing!",
            )
            return False

        user = self.db.query(models.User).filter(models.User.id == issuer_id).first()
        if not user:
            return False
        return True

    async def handle_incoming(self, payload: dict[str, Any]) -> None:
        """Handle incoming WhatsApp webhook payload with robust error handling."""
        sender = None  # Initialise early so the except block can safely check it
        try:
            for entry in payload.get("entry", []):
                for change in entry.get("changes", []):
                    for receipt in change.get("value", {}).get("statuses", []):
                        if receipt.get("id") and receipt.get("status") in {"delivered", "read", "failed"}:
                            event_time = whatsapp_event_time(receipt.get("timestamp"))
                            if event_time:
                                record_delivery(self.db, receipt["id"], receipt["status"], event_time)
            message = extract_message(payload)
            if not message:
                # Status webhooks (sent/delivered/read) are normal — not errors
                logger.debug("Non-message webhook payload (status update): %s", payload)
                return

            sender = message.get("from")
            if not sender:
                logger.warning("Missing sender in message of type %s", message.get("type"))
                return
            source_key = current_invoice_key()
            if source_key:
                existing = (
                    self.db.query(models.Invoice)
                    .filter(
                        models.Invoice.source_message_key == source_key,
                    )
                    .one_or_none()
                )
                if existing is not None:
                    actor_id = self.invoice_processor._resolve_issuer_id(sender)
                    if actor_id is None or get_data_owner_id(actor_id, self.db) != existing.issuer_id:
                        raise ValueError("WhatsApp invoice operation ownership mismatch")
                    self.invoice_processor.resume_created_invoice(sender, existing)
                    self._clear_completed_drafts(sender, actor_id)
                    return
                if self._resume_applied_draft(sender, source_key):
                    return

            # Track 24-hour conversation window for outbound messaging
            mark_conversation_active(sender)
            merchant = (
                self.db.query(models.User)
                .filter(
                    models.User.phone.in_(get_phone_variants(sender)),
                )
                .order_by(models.User.phone_verified.desc())
                .first()
            )
            if merchant and message.get("timestamp"):
                event_time = whatsapp_event_time(message["timestamp"])
            else:
                event_time = None
            if merchant and event_time:
                record_response(
                    self.db,
                    merchant.id,
                    event_time,
                    message.get("context_id"),
                )

            msg_type = message.get("type", "text")

            # Show "typing…" + read-receipt for slower message types so
            # the user knows we're working on it. Best-effort.
            wa_msg_id = message.get("message_id")
            if wa_msg_id:
                try:
                    show_typing = msg_type in ("audio", "image")
                    self.client.mark_read(wa_msg_id, typing=show_typing)
                except Exception:
                    logger.debug("mark_read failed", exc_info=True)

            if msg_type in ("location", "unsupported"):
                from app.services.order_ops import rider_whatsapp_location

                reply = rider_whatsapp_location(self.db, sender, message)
                if reply:
                    self.client.send_text(sender, reply)
                    return

            if msg_type == "text":
                await self._handle_text_message(sender, message)
                return

            if msg_type == "interactive":
                # Handle button clicks
                await self._handle_interactive_message(sender, message)
                return

            if msg_type == "audio":
                media_id = message.get("audio_id")
                if media_id:
                    await self.voice_processor.process(sender, media_id, message)
                return

            if msg_type == "image":
                # Handle image messages (receipts)
                await self._handle_image_message(sender, message)
                return

            self.client.send_text(
                sender,
                "Sorry, I only support text messages, voice notes, and images.",
            )
        except (OperationalError, RedisError, DraftStorageError):
            self.db.rollback()
            raise
        except Exception as exc:
            self.db.rollback()
            mark_processing_failed()
            logger.exception("Error handling WhatsApp message: %s", exc)
            # Try to notify user of error - but don't fail if this also errors
            try:
                ticket_ref = self._auto_create_support_ticket(sender)
                if sender:
                    source_key = current_message_key()
                    existing = (
                        self.db.query(models.Invoice)
                        .filter(
                            models.Invoice.source_message_key == source_key,
                        )
                        .one_or_none()
                        if source_key
                        else None
                    )
                    if existing:
                        self._clear_completed_drafts(sender, existing.issuer_id)
                        self.client.send_text(
                            sender,
                            f"Invoice *{existing.invoice_id}* was created, but notification needs attention.\n"
                            "Do not recreate it. View it in your dashboard; delivery is not confirmed.",
                        )
                        return
                    if ticket_ref:
                        self.client.send_text(
                            sender,
                            f"⚠️ Something went wrong on our side.\n\n"
                            f"🆘 We've logged it as ticket *{ticket_ref}* — "
                            "our team will look into it. "
                            "Check your invoice list before submitting again, or email support@suoops.com.",
                        )
                    else:
                        self.client.send_text(
                            sender,
                            "⚠️ Something went wrong on our side, not with your message format.\n"
                            "Check your invoice list before submitting again.\n\n"
                            "If this keeps happening, contact support@suoops.com",
                        )
            except Exception:
                logger.exception("Failed to send error message to user")

    def _auto_create_support_ticket(
        self,
        sender: str | None,
    ) -> str | None:
        """Open a support ticket for a bot-side failure so the team can
        triage. Returns a short reference like 'BOT-123', or None on
        failure (so the caller falls back to the generic message).
        Best-effort: never raises.
        """
        if not sender:
            return None
        try:
            from app.models.support_models import (
                SupportTicket,
                TicketCategory,
                TicketPriority,
            )

            source_key = current_message_key()
            fingerprint = None
            if source_key:
                identity = f"support-whatsapp-error:{source_key}"
                fingerprint = hashlib.sha256(identity.encode()).hexdigest()
                lock_support_identity(self.db, identity)
                existing = self.db.query(SupportTicket.id).filter(
                    SupportTicket.fingerprint == fingerprint,
                ).first()
                if existing:
                    self.db.commit()
                    return f"BOT-{existing.id}"

            user = None
            try:
                issuer_id = self.invoice_processor._resolve_issuer_id(sender)
                if issuer_id:
                    user = self.db.query(models.User).filter(models.User.id == issuer_id).first()
            except Exception:
                user = None

            email = (getattr(user, "email", None) or "").strip() or NO_CONTACT_EMAIL
            name = getattr(user, "business_name", None) or getattr(user, "name", None) or "WhatsApp customer"
            ticket = SupportTicket(
                name=name,
                email=email,
                subject="WhatsApp bot error (auto-logged)",
                message="An unexpected WhatsApp bot error occurred. Check invoice status before retrying.",
                fingerprint=fingerprint,
                category=TicketCategory.TECHNICAL,
                priority=TicketPriority.HIGH,
            )
            ticket_id = persist_new_ticket(self.db, ticket, reference_prefix="BOT-", automated=True)
            return f"BOT-{ticket_id}"
        except Exception:
            logger.exception("auto-ticket creation failed")
            try:
                self.db.rollback()
            except Exception:
                pass
            return None

    async def _handle_text_message(self, sender: str, message: dict[str, Any]) -> None:
        """Handle text messages with comprehensive error handling."""
        text = message.get("text", "").strip()
        if not text:
            logger.info("Received empty text message from %s", sender)
            return

        text_lower = command_text(text)
        command = match_command(text)
        from app.services.storefront_orders import handle_buyer_message

        # Storefront buyers link their order by sending its tracking code, or ask with TRACK.
        if (order_reply := handle_buyer_message(self.db, sender, text)) is not None:
            self.client.send_text(sender, order_reply)
            return
        if text_lower in {"delivery", "delivery status", "did it send", "was it sent", "invoice delivery"}:
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is None:
                self.client.send_text(sender, "Link this WhatsApp number to your business account first.")
                return
            invoice = (
                self.db.query(models.Invoice)
                .filter(
                    models.Invoice.issuer_id == issuer_id,
                    models.Invoice.source_message_key.isnot(None),
                )
                .order_by(models.Invoice.created_at.desc(), models.Invoice.id.desc())
                .first()
            )
            if invoice is None:
                self.client.send_text(sender, "No WhatsApp-created invoice was found for this business.")
                return
            self.client.send_text(
                sender,
                f"Invoice *{invoice.invoice_id}* is created.\n"
                f"Customer WhatsApp: {customer_delivery_status(invoice.source_message_key)}\n"
                f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/invoices/{invoice.invoice_id}",
            )
            return
        if text_lower in {"stop", "stop nudges", "unsubscribe", "start nudges"}:
            merchant = (
                self.db.query(models.User)
                .filter(
                    models.User.phone.in_(get_phone_variants(sender)),
                )
                .order_by(models.User.phone_verified.desc())
                .first()
            )
            if merchant:
                try:
                    set_consent(
                        self.db,
                        merchant.id,
                        text_lower == "start nudges",
                        "whatsapp",
                        dt.datetime.now(dt.timezone.utc),
                    )
                except ValueError as exc:
                    self.client.send_text(sender, str(exc))
                    return
                self.client.send_text(
                    sender,
                    "Business nudges enabled (at most once a week). Reply STOP to opt out."
                    if text_lower == "start nudges"
                    else "Business nudges stopped. Requested help and transaction updates remain available.",
                )
                return

        if self.business_flow.try_handle(sender, text):
            return

        if self._handle_read_command(sender, command or text_lower):
            return

        selection = re.fullmatch(r"(\d{1,2})(?:\s+(paid|remind|cancel|void))?", text_lower)
        if selection:
            from app.bot.owed_list_session import get_owed_list

            if selection.group(2) or get_owed_list(sender):
                self._maybe_handle_owed_list_reply(sender, text_lower)
                return

        if command == "continue":
            clarification = load_draft("clarification", sender)
            if clarification:
                await self.invoice_processor.handle_clarification(sender, "")
                return
            if not self._send_draft_guidance(sender):
                self.client.send_text(
                    sender,
                    "You have no active draft here. It may have expired or already been completed.\n"
                    "Type *invoice* to start step by step, or *products* to invoice from stock.",
                )
            return
        if command == "cancel draft":
            delete_draft(BUSINESS_ACTION_KIND, sender)
            clear_onboarding(sender)
            clear_cart(sender)
            clear_pending_price_session(sender)
            delete_draft("clarification", sender)
            self.client.send_text(
                sender,
                "Drafts cleared. Your existing invoices, purchases, stock and expenses have not been changed.\n"
                "Type *invoice* to start again or *help* for options.",
            )
            return
        if command in {"support", "setup"} and self.support_handler.try_handle(sender, command):
            return
        if await self.invoice_processor.handle_clarification(sender, text):
            return
        if command == "invoice actions":
            self.client.send_text(
                sender,
                "Which invoice do you mean? Type *owed* to see outstanding invoices, then use its number "
                "with *paid*, *remind*, or *cancel*, e.g. *1 remind*.\nNo existing invoice has been changed.",
            )
            return

        onboarding = get_onboarding_session(sender)
        cart_session = get_cart(sender)
        pending_price = get_pending_price_session(sender)
        active_draft = onboarding or cart_session or pending_price

        if command == "invoice" or (active_draft and text_lower.startswith("invoice ")):
            if active_draft:
                self.client.send_text(
                    sender,
                    "You already have an unfinished invoice. Type *continue* to resume, "
                    "or *cancel draft* before starting another one. Nothing has been replaced.",
                )
            else:
                issuer_id = self.invoice_processor._resolve_issuer_id(sender)
                if issuer_id is None:
                    self.client.send_text(sender, "Link your WhatsApp number at suoops.com to create an invoice.")
                else:
                    from app.bot.onboarding_flow import start_guided_invoice

                    start_guided_invoice(
                        self.client,
                        sender,
                        issuer_id,
                        db=self.db,
                        currency=get_user_currency(self.db, issuer_id),
                    )
            return

        search_match = re.fullmatch(r"(?:search|find)\s+(.+)", text, re.IGNORECASE)
        if command == "products" or search_match:
            if onboarding or pending_price:
                self.client.send_text(
                    sender,
                    "Your current invoice draft is still open. Type *continue* to finish it or "
                    "*cancel draft* before browsing products for another invoice.",
                )
                return
            if self._check_inventory_access(sender):
                issuer_id = self.invoice_processor._resolve_issuer_id(sender)
                if issuer_id is not None:
                    if search_match:
                        self.product_flow.handle_search(sender, issuer_id, search_match[1].strip())
                    else:
                        self.product_flow.start_browsing(sender, issuer_id)
            return

        if len(text) <= 500 and {"add", "create", "register", "upload"} & set(text_lower.split()):
            from app.models.schemas.web_assistant import WebAssistantQuestion
            from app.services.ai.web_assistant import WebAssistantService

            actor_id = self.invoice_processor._resolve_issuer_id(sender)
            if actor_id is not None:
                answer = await WebAssistantService(self.db).ask(
                    WebAssistantQuestion(message=text, allow_ai=False),
                    actor_user_id=actor_id,
                    data_owner_id=get_data_owner_id(actor_id, self.db),
                )
                if answer.auto_action_id in {"new_product", "new_service"}:
                    action = answer.actions[0]
                    if action.kind == "navigate":
                        notice = f"{answer.notice}\n\n" if answer.notice else ""
                        self.client.send_text(
                            sender,
                            (
                                f"{notice}*{action.title}*\n{action.description}\n\n"
                                f"{settings.FRONTEND_URL.rstrip('/')}{action.href}\n\nNothing has been saved."
                            ),
                        )
                        return
                if not answer.actions and "owner or team admin" in answer.message:
                    self.client.send_text(sender, answer.message)
                    return

        # Explicit Copilot commands supersede any stale multi-message flow so a
        # merchant can always ask for a briefing or grounded business fact.
        copilot_prefixes = ("copilot", "ask suoops")
        copilot_briefing_keywords = {
            "summary",
            "briefing",
            "daily briefing",
            "today's priorities",
            "todays priorities",
            "what should i do today",
        }
        if text_lower in copilot_briefing_keywords or any(
            text_lower == prefix or text_lower.startswith(f"{prefix} ") for prefix in copilot_prefixes
        ):
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is None:
                self.client.send_text(
                    sender,
                    "❌ Your WhatsApp number isn't linked to a business account.\n"
                    "Register at suoops.com to use Commerce Copilot.",
                )
                return
            await self._send_copilot_response(sender, issuer_id, text)
            return

        if (not active_draft or text_lower not in {"✅", "❌", "👍"}) and self._handle_conversational(
            sender, text_lower
        ):
            return
        is_question = bool(
            re.match(
                r"^(?:how|what|why|where|when|who|can you|could you|is it|does|do you|help me)\b",
                text_lower,
            )
        )
        is_negated = bool(re.match(r"^(?:(?:please|i|we)\s+)*(?:don't|dont|do not|never)\b", text_lower))
        if is_question or is_negated:
            if self.support_handler.try_handle(sender, text):
                return
            self.client.send_text(
                sender,
                "I haven't changed or submitted anything. Type *help* to choose a task, "
                "*continue* for your draft's next step, or *support* for help.\n"
                "For business facts, ask *Copilot*, e.g. `Copilot what is low on stock?`.",
            )
            return

        # ── Guided onboarding flow (new users creating first invoice) ──
        if onboarding:
            if onboarding.user_id != self.invoice_processor._resolve_issuer_id(sender):
                self._send_draft_guidance(sender)
                return
            # Let user break out of onboarding with explicit commands
            if text_lower in {"help", "menu", "invoice"} or text_lower.startswith("invoice "):
                clear_onboarding(sender)
                # Fall through to normal processing
            else:
                invoice_data = handle_onboarding_reply(
                    onboarding,
                    self.client,
                    sender,
                    text,
                    db=self.db,
                )
                if invoice_data:
                    await self._finalize_onboarded_invoice(sender, invoice_data)
                return

        # Check if customer is confirming payment
        paid_keywords = {"paid", "i paid", "i've paid", "ive paid", "payment done", "sent", "transferred", "done"}
        if text_lower in paid_keywords:
            if self.invoice_processor.handle_customer_paid(sender):
                logger.info("Handled payment confirmation from customer %s", sender)
                return

        # ── Inline edit by reply ─────────────────────────────────
        # If the user is *replying* to one of our messages (context_id
        # set) and the text looks like an amount tweak ("make it 5000",
        # "actually 8,000"), patch their most recent pending invoice.
        if message.get("context_id"):
            try:
                from app.bot.inline_edit import try_handle_inline_edit

                issuer_id = self.invoice_processor._resolve_issuer_id(sender)
                if try_handle_inline_edit(
                    self.db,
                    self.client,
                    sender,
                    text,
                    issuer_id=issuer_id,
                ):
                    return
            except Exception:
                logger.exception("inline edit handler failed")

        # Separate help vs greeting for different responses
        help_keywords = {"help", "menu", "guide", "how", "instructions", "commands"}
        optin_keywords = {"ok", "yes", "sure", "yea", "yeah", "yep", "👍", "okay"}

        is_help = text_lower in help_keywords
        is_greeting = text_lower in _GREETINGS
        is_optin = text_lower in optin_keywords

        # ── "I want to create an invoice" intent (no actual data yet) ──
        # Catch loose phrases users send when they click a "Create on
        # WhatsApp" link or just open the chat. Instead of failing the
        # NLP and showing a red "couldn't find amount" error, we kick
        # off a guided slot-fill flow with whatever we can extract.
        intent_phrases = (
            # invoice synonyms
            "create an invoice",
            "create invoice",
            "make an invoice",
            "make invoice",
            "send an invoice",
            "send invoice",
            "new invoice",
            "i want to invoice",
            "want to invoice",
            "want to create an invoice",
            "want to make an invoice",
            "how do i create an invoice",
            "how to create an invoice",
            "how to invoice",
            "raise an invoice",
            "raise invoice",
            "issue an invoice",
            "issue invoice",
            "generate invoice",
            # bill / charge synonyms
            "bill someone",
            "i want to bill",
            "want to bill",
            "bill a customer",
            "charge someone",
            "i want to charge",
            "want to charge",
            "send a bill",
            "send bill",
        )
        # Only treat as "intent" if there's no digit/amount in the message
        has_digit = any(ch.isdigit() for ch in text)
        if not has_digit and any(p in text_lower for p in intent_phrases):
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is not None:
                # Start guided slot-fill — friendlier than a format dump.
                from app.bot.onboarding_flow import start_guided_invoice

                user_currency = get_user_currency(self.db, issuer_id)
                start_guided_invoice(
                    self.client,
                    sender,
                    issuer_id,
                    db=self.db,
                    currency=user_currency,
                )
            else:
                # Not a registered business — gentle nudge to sign up.
                self.client.send_text(
                    sender,
                    "👋 Hey! I'd love to help you invoice on WhatsApp.\n\n"
                    "First, register free at *suoops.com* — takes 30 seconds. "
                    "Then come back and I'll walk you through your first invoice.",
                )
            return
        # ── End intent-phrase shortcut ─────────────────────────────

        # ── Conversational responses ─────────────────────────────
        if self._handle_conversational(sender, text_lower):
            return

        # ── Product browsing flow ───────────────────────────────────
        # Check if user has an active cart session (mid-flow)
        if cart_session:
            if not self._check_inventory_access(sender):
                return
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if cart_session.user_id != issuer_id:
                clear_cart(sender)
                self.client.send_text(sender, "Your business account changed. Type *products* to start a new draft.")
                return
            # User is mid-flow: handle items text or customer details
            if cart_session.step == "awaiting_items":
                self.product_flow.handle_items_reply(sender, text)
                return
            if cart_session.step == "awaiting_customer":
                invoice_data = self.product_flow.handle_customer_reply(sender, text)
                if invoice_data:
                    # Create the invoice using the existing processor
                    issuer_id = self.invoice_processor._resolve_issuer_id(sender)
                    if issuer_id:
                        invoice_service = build_invoice_service(self.db, user_id=issuer_id)
                        invoice = await self.invoice_processor._create_invoice(
                            invoice_service, issuer_id, sender, invoice_data, {}
                        )
                        if invoice is not None:
                            clear_cart(sender)
                return

        # ── Pending-price session (qty-only items needing prices) ──
        if pending_price:
            if pending_price.user_id != self.invoice_processor._resolve_issuer_id(sender):
                self._send_draft_guidance(sender)
                return
            # Let user cancel or start a new invoice
            if text_lower in {"cancel", "stop", "nevermind", "no"}:
                clear_pending_price_session(sender)
                self.client.send_text(sender, "✅ Invoice cancelled.")
                return
            # If user typed a brand-new invoice command, clear old session
            if text_lower.startswith("invoice"):
                clear_pending_price_session(sender)
                # fall through → NLP will handle the new invoice
            else:
                handled = await self.invoice_processor.handle_price_reply(
                    sender,
                    text,
                )
                if handled:
                    return
        # ── End pending-price ──────────────────────────────────────

        # Check if text triggers product browsing.
        if ProductInvoiceFlow.is_trigger(text_lower):
            if not self._check_inventory_access(sender):
                return
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is not None:
                self.product_flow.start_browsing(sender, issuer_id)
                return
            else:
                self.client.send_text(
                    sender,
                    "❌ Your WhatsApp number isn't linked to a business account.\n"
                    "Register at suoops.com to start invoicing!",
                )
                return

        # Check if user is searching products: "search wig" / "find shoe".
        search_match = text_lower.startswith("search ") or text_lower.startswith("find ")
        if search_match:
            if not self._check_inventory_access(sender):
                return
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is not None:
                query = text[len(text_lower.split()[0]) + 1 :].strip()
                if query:
                    self.product_flow.handle_search(sender, issuer_id, query)
                    return
        # ── End product browsing flow ──────────────────────────────

        # ── Owed-list reply: "1", "1 paid", "1 remind", "1 cancel" ──
        # Only treats short numeric leads as a row selection if there's
        # an active owed-list session for this sender.
        if self._maybe_handle_owed_list_reply(sender, text_lower):
            return

        # ── Undo last invoice (5-minute window) ────────────────────
        undo_keywords = {
            "undo",
            "undo last",
            "undo invoice",
            "cancel last",
            "cancel last invoice",
            "delete last",
            "delete last invoice",
        }
        if text_lower in undo_keywords:
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is not None:
                self._handle_undo_last_invoice(sender, issuer_id)
            else:
                self.client.send_text(
                    sender,
                    "❌ Your WhatsApp number isn't linked to a business account.\n"
                    "Register at suoops.com to start invoicing!",
                )
            return
        # ── End undo ───────────────────────────────────────────────

        # ── Tax report download ───────────────────────────────────
        tax_keywords = {"tax report", "tax", "my tax", "download tax", "tax pdf"}
        if text_lower in tax_keywords:
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is not None:
                self._send_tax_report(sender, issuer_id)
            else:
                self.client.send_text(
                    sender,
                    "❌ Your WhatsApp number isn't linked to a business account.\n"
                    "Register at suoops.com to start invoicing!",
                )
            return
        # ── End tax report ────────────────────────────────────────

        # ── Currency toggle (USD / Naira) ─────────────────────────
        currency_keywords = {
            "currency",
            "usd",
            "dollar",
            "dollars",
            "naira",
            "ngn",
            "show usd",
            "show naira",
            "show dollars",
        }
        if text_lower in currency_keywords:
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is not None:
                self._toggle_currency(sender, issuer_id, text_lower)
            else:
                self.client.send_text(
                    sender,
                    "❌ Your WhatsApp number isn't linked to a business account.\n"
                    "Register at suoops.com to start invoicing!",
                )
            return
        # ── End currency toggle ───────────────────────────────────

        # Handle explicit help command - give concise guide
        if is_help:
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is not None:
                self._send_help_guide(sender, issuer_id)
            else:
                self.client.send_text(
                    sender,
                    "📖 *SuoOps Help*\n\n"
                    "I help businesses send invoices via WhatsApp.\n\n"
                    "📥 *Received an invoice?*\n"
                    "Reply 'Hi' to get payment details.\n\n"
                    "📤 *Want to send invoices?*\n"
                    "Register free at suoops.com\n\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    "🚀 Type *get started* for setup guide\n"
                    "❓ *Ask me anything* — pricing, how it works, etc.\n"
                    "🆘 Type *support* to reach our team",
                )
            return

        # CUSTOMER OPT-IN CHECK FIRST: A person can be BOTH a business AND a customer
        # who received an invoice. Check for pending invoices first!
        if is_greeting or is_optin:
            # Try to handle as customer opt-in (send pending invoices)
            # This works for both pure customers AND business users who also received invoices
            if self.invoice_processor.handle_customer_optin(sender):
                logger.info("Handled opt-in from customer %s", sender)
                return  # Successfully handled, don't process further

        # If they're a registered business with NO pending customer invoices,
        # show business welcome (short version for greetings)
        if is_greeting or is_optin:
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is not None:
                # This is a registered business - send contextual greeting
                self._send_business_greeting(sender, issuer_id)
                return
            else:
                # Not a business and not a found customer - warm intro
                self.client.send_text(
                    sender,
                    "👋 Hey there! I'm SuoOps — your WhatsApp invoice assistant.\n\n"
                    "I help Nigerian businesses create and send professional invoices "
                    "right from WhatsApp. 🇳🇬\n\n"
                    "📥 *Got an invoice?* I'll send you the payment details.\n\n"
                    "📤 *Run a business?* Register free at suoops.com and "
                    "start invoicing in seconds!\n\n"
                    "Just ask me anything — I'm here to help 😊",
                )
                return

        # Look up the caller's preferred currency so the NLP
        # automatically uses the right amount-size heuristics
        # (e.g. 1-digit amounts for USD, 3-digit for NGN).
        caller_currency = "NGN"
        issuer_id_for_currency = self.invoice_processor._resolve_issuer_id(sender)
        if issuer_id_for_currency is not None:
            user_row = self.db.query(models.User).filter(models.User.id == issuer_id_for_currency).first()
            if user_row:
                caller_currency = getattr(user_row, "preferred_currency", "NGN") or "NGN"

        parse = self.nlp.parse_text(text, is_speech=bool(message.get("is_speech")), caller_currency=caller_currency)

        # Check if user is trying to create an invoice but format is wrong
        # NLP will return "unknown" intent if the keyword is missing or format is too off
        if parse.intent == "unknown" and any(kw in text_lower for kw in ("invoice", "bill", "charge")):
            issuer_id = self.invoice_processor._resolve_issuer_id(sender)
            if issuer_id is not None:
                # Drop into a guided slot-fill instead of dumping the
                # rigid format guide.
                from app.bot.onboarding_flow import start_guided_invoice

                start_guided_invoice(
                    self.client,
                    sender,
                    issuer_id,
                    db=self.db,
                    currency=caller_currency,
                )
                return

        # Try expense processor first (checks if expense-related)
        expense_handled = False
        try:
            expense_handled = await self.expense_processor.handle(sender, parse, message)
        except Exception as exc:
            logger.exception("Error in expense processor: %s", exc)
            self.client.send_text(
                sender,
                "⚠️ Something went wrong recording your expense. Please try again.",
            )
            expense_handled = True  # Error message sent, don't double-fire

        if expense_handled:
            return

        # Only try invoice processor if expense processor didn't handle it
        if parse.intent == "create_invoice":
            try:
                await self.invoice_processor.handle(sender, parse, message)
            except Exception as exc:
                self.db.rollback()
                mark_processing_failed()
                logger.exception("Error in invoice processor: %s", exc)
                raise
            return

        # ── Support FAQ, onboarding & escalation ─────────────────
        try:
            support_handled = self.support_handler.try_handle(sender, text)
            if support_handled:
                return
        except Exception as exc:
            logger.exception("Error in support handler: %s", exc)
        # ── End support ───────────────────────────────────────────

        if len(text) >= 10:
            from app.workers.tasks.feedback_tasks import is_feedback_pending

            if is_feedback_pending(sender) and self._save_feedback(sender, text):
                return

        # If we get here with an unknown intent, send a friendly nudge
        issuer_id = self.invoice_processor._resolve_issuer_id(sender)
        if issuer_id is not None:
            nudge = (
                "Hmm, I didn't quite catch that 😅\n\n"
                "Here's what I can help with:\n\n"
                "📝 *Invoice:* `Invoice Joy 5000 wig`\n"
                "💸 *Expense:* `Expense: 5000 transport`\n"
                "📊 *Report:* Type *report*\n"
                "📊 *Tax report:* Type *tax report*\n"
            )
            nudge += "📦 *Inventory:* Type *products*\n"
            nudge += "👛 *Wallet:* Type *wallet*\n"
            nudge += "🛒 *Storefront:* Type *storefront*\n"
            nudge += (
                "💱 *Currency:* Type *usd* or *naira*\n"
                "🚀 *Setup:* Type *setup*\n\n"
                "❓ Or just ask me a question!\n"
                'e.g. "how do I get paid?" or "what\'s the fee?"'
            )
            self.client.send_text(sender, nudge)
        else:
            self.client.send_text(
                sender,
                "I'm not sure I understood that 😊\n\n"
                "I'm SuoOps — I help businesses send invoices via WhatsApp.\n\n"
                "📤 *Want to send invoices?* Register free at suoops.com\n"
                "📥 *Got an invoice?* Just reply *Hi*\n\n"
                'Ask me anything — e.g. "how to register" or "pricing"',
            )

    def _send_business_greeting(self, sender: str, issuer_id: int) -> None:
        """Send a warm, contextual greeting to a returning business user.

        Kept intentionally short — the previous version was a wall of
        text. We surface the one number that matters (unpaid total) and
        the two highest-leverage actions; everything else is one tap
        away via *help*.
        """
        import datetime as _dt

        user = self.db.query(models.User).filter(models.User.id == issuer_id).first()
        name = getattr(user, "name", None) or getattr(user, "business_name", None) or ""

        # Time-of-day greeting (WAT = UTC+1)
        hour = (_dt.datetime.now(_dt.timezone.utc).hour + 1) % 24
        if hour < 12:
            time_greeting = "Good morning"
        elif hour < 17:
            time_greeting = "Good afternoon"
        else:
            time_greeting = "Good evening"

        first_name = name.split()[0].title() if name else None
        if first_name:
            lines = [f"👋 {time_greeting}, {first_name}!"]
        else:
            lines = [f"👋 {time_greeting}!"]

        cash = calculate_cash_position(self.db, get_data_owner_id(issuer_id, self.db))
        pending_count = cash["outstanding_count"]
        currency = get_user_currency(self.db, issuer_id)
        lines.append("")
        if pending_count > 0:
            money = fmt_money(cash["total_outstanding"], currency, decimals=currency == "USD")
            s = "s" if pending_count != 1 else ""
            lines.append(f"💰 Outstanding: {money} across {pending_count} invoice{s}.")
        else:
            lines.append("✅ No outstanding customer invoices.")
        lines.append("All dates · unpaid storefront checkouts excluded.")
        if cash["awaiting_confirmation_count"]:
            lines.append(f"🔔 {cash['awaiting_confirmation_count']} awaiting payment confirmation.")

        lines.append("")
        lines.append("Quick actions:")
        lines.append("📝 New invoice → reply *invoice*")
        lines.append("📊 See your numbers → reply *report*")
        lines.append("💰 Follow up invoices → reply *owed*")
        lines.append("📦 Process orders → reply *orders*")
        lines.append("❓ Anything else → reply *help*")

        self.client.send_text(sender, "\n".join(lines))

    async def _finalize_onboarded_invoice(
        self,
        sender: str,
        invoice_data: dict[str, Any],
    ) -> None:
        """Shared completion path used by both the text reply and the
        interactive ✅ Send button at the review step.
        """
        issuer_id = self.invoice_processor._resolve_issuer_id(sender)
        if not issuer_id:
            return
        invoice_service = build_invoice_service(self.db, user_id=issuer_id)
        invoice = await self.invoice_processor._create_invoice(
            invoice_service,
            issuer_id,
            sender,
            invoice_data,
            {},
        )
        if invoice is not None:
            clear_onboarding(sender)

    def _send_quick_status(self, sender: str, issuer_id: int) -> None:
        """Send a quick invoice status summary — available to all users for free."""
        cash = calculate_cash_position(self.db, get_data_owner_id(issuer_id, self.db))
        currency = get_user_currency(self.db, issuer_id)

        def money(key: str) -> str:
            return fmt_money(cash[key], currency, decimals=currency == "USD")

        self.client.send_text(
            sender,
            (
                f"📊 *Your Dashboard Snapshot ({currency})*\n\n"
                f"💰 Cash in today (WAT): {money('cash_collected_today')}\n"
                f"⏳ Outstanding (all dates): {money('total_outstanding')} — {cash['outstanding_count']} invoices\n"
                f"🔴 Overdue: {money('total_overdue')} — {cash['overdue_count']} invoices\n"
                f"📅 Expected in 7 days: {money('expected_inflow_7_days')}\n"
                f"🔔 Awaiting confirmation: {cash['awaiting_confirmation_count']}\n"
                f"✅ Paid invoices (all dates): {cash['paid_count']}\n\n"
                "Unpaid storefront checkouts are excluded. "
                "Reply *owed* to review invoices or *orders* for fulfilment.\n"
                f"{settings.FRONTEND_URL.rstrip('/')}/dashboard"
            ),
        )

    async def _send_copilot_response(self, sender: str, issuer_id: int, text: str) -> None:
        """Send only verified, tenant-scoped commerce facts over WhatsApp."""
        data_owner_id = get_data_owner_id(issuer_id, self.db)
        service = CommerceCopilotService(self.db)
        normalized = " ".join(text.strip().split())
        lowered = normalized.lower()
        question = normalized
        for prefix in ("ask suoops", "copilot"):
            if lowered.startswith(f"{prefix} "):
                question = normalized[len(prefix) :].strip()
                break

        is_briefing = lowered in {
            "summary",
            "copilot",
            "briefing",
            "daily briefing",
            "today's priorities",
            "todays priorities",
            "what should i do today",
        }
        if is_briefing:
            result = await service.daily_briefing(
                actor_user_id=issuer_id,
                data_owner_id=data_owner_id,
            )
            lines = [
                "✨ *SuoOps Commerce Copilot*",
                "",
                f"*{result['headline']}*",
                result["summary"],
            ]
            if result["actions"]:
                lines.extend(["", "*Recommended next steps:*"])
                for index, action in enumerate(result["actions"], start=1):
                    lines.append(f"{index}. {action['title']}")
            lines.extend(["", "Review everything: suoops.com/dashboard"])
            if result["generation_notice"]:
                lines.extend(["", f"ℹ️ {result['generation_notice']}"])
            self.client.send_text(sender, "\n".join(lines))
            return

        result = service.answer_question(question, data_owner_id=data_owner_id)
        lines = ["✨ *SuoOps Commerce Copilot*", "", result["answer"]]
        if result["evidence"]:
            lines.extend(["", f"Based on: {', '.join(result['evidence'])}."])
        lines.extend(["", "Ask another question with *Copilot ...*"])
        self.client.send_text(sender, "\n".join(lines))

    def _send_wallet(self, sender: str, issuer_id: int) -> None:
        """Show the prepaid invoice wallet balance + a top-up link."""
        user = self.db.query(models.User).filter(models.User.id == issuer_id).first()
        if not user:
            return
        wallet_naira = int(getattr(user, "wallet_balance_kobo", 0) or 0) // 100
        msg = (
            "👛 *Your invoice wallet*\n\n"
            f"Balance: *₦{wallet_naira:,}*\n\n"
            "Manual invoices and Quick Sale: 0.2% (max ₦200) at creation, 0.1% (max ₦100) "
            "after 15 paid sales this month, flat ₦50 after 30. Minimum ₦50. "
            "Full pricing: https://suoops.com/terms\n\n"
        )
        if wallet_naira < 500:
            msg += "⚠️ Running low — "
        msg += "💳 Top up: suoops.com/dashboard/billing/purchase"
        self.client.send_text(sender, msg)

    def _send_storefront_link(self, sender: str, issuer_id: int) -> None:
        """Share the business's storefront link, or explain how to enable it."""
        user = self.db.query(models.User).filter(models.User.id == issuer_id).first()
        if not user:
            return
        frontend = getattr(settings, "FRONTEND_URL", "https://suoops.com").rstrip("/")
        if getattr(user, "storefront_enabled", False) and getattr(user, "storefront_slug", None):
            link = f"{frontend}/store/{user.storefront_slug}"
            self.client.send_text(
                sender,
                "🛒 *Your storefront* · Preview. Full rollout planned for January 2027.\n\n"
                f"Share this link so customers order & pay you online:\n{link}\n\n"
                "Customers pay a small 3% fee (minimum ₦50) at checkout — you keep your full price, nothing upfront.",
            )
        else:
            self.client.send_text(
                sender,
                "🛒 *Set up your storefront* · Preview. Full rollout planned for January 2027.\n\n"
                "Let customers browse your products, order, and pay you online. "
                "Customers pay a small fee at checkout — you keep your full price, nothing upfront.\n\n"
                "Enable it here: suoops.com/dashboard/settings",
            )

    # ── "Who owes me money?" ────────────────────────────────────
    def _send_owed_list(self, sender: str, issuer_id: int) -> None:
        """Send a numbered list of unpaid invoices and remember the
        ordering in Redis so the user can reply '1 paid' / '1 remind'.
        """
        import datetime as _dt

        from sqlalchemy.orm import joinedload

        from app.bot.owed_list_session import clear_owed_list, save_owed_list
        from app.models.models import Invoice

        data_owner_id = get_data_owner_id(issuer_id, self.db)
        invoices = (
            self.db.query(Invoice)
            .options(joinedload(Invoice.customer))
            .filter(
                *revenue_invoice_filters(data_owner_id),
                Invoice.status.in_(["pending", "awaiting_confirmation"]),
            )
            .order_by(Invoice.created_at.desc())
            .limit(10)
            .all()
        )

        if not invoices:
            clear_owed_list(sender)
            self.client.send_text(
                sender,
                "✅ No outstanding customer invoices. Unpaid storefront checkouts are excluded.",
            )
            return

        currency = get_user_currency(self.db, issuer_id)
        now = _dt.datetime.now(_dt.timezone.utc)
        cash = calculate_cash_position(self.db, data_owner_id)
        total = fmt_money(cash["total_outstanding"], currency, decimals=currency == "USD")
        saved = save_owed_list(sender, [inv.invoice_id for inv in invoices])
        if not saved:
            self.client.send_text(
                sender,
                "I couldn't prepare safe numbered actions right now. No invoices were changed. "
                f"Please retry *owed* or open {settings.FRONTEND_URL.rstrip('/')}/dashboard/invoices",
            )
            return
        lines: list[str] = [
            f"💰 *Who owes you*\nOutstanding (all dates): {total}",
            f"Showing {len(invoices)} of {cash['outstanding_count']} invoices. Unpaid checkouts excluded.\n",
        ]
        for idx, inv in enumerate(invoices, start=1):
            cname = (inv.customer.name if inv.customer else None) or "Customer"
            money = fmt_money(inv.amount, inv.currency or currency, decimals=True, convert=False)
            created_at = inv.created_at
            if created_at and created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=_dt.timezone.utc)
            days = (now - created_at).days if created_at else 0
            age = ""
            if inv.due_date:
                due = inv.due_date if inv.due_date.tzinfo else inv.due_date.replace(tzinfo=_dt.timezone.utc)
                overdue_days = (now - due).days
                if overdue_days > 0:
                    age = f" ⚠️ {overdue_days}d overdue"
            elif days > 0:
                age = f" ({days}d)"
            lines.append(f"{idx}. {cname} — {money}{age}")
            lines.append(f"   {inv.invoice_id} · {inv.status.replace('_', ' ')}")

        lines.append("")
        lines.append("Reply with a number to view details — this does not change payment status.")
        lines.append("• `1 paid` — record payment only after you verify money was received")
        lines.append("• `1 remind` — nudge the customer")
        lines.append("• `1 cancel` — void the invoice")

        self.client.send_text(sender, "\n".join(lines))

    def _maybe_handle_owed_list_reply(self, sender: str, text_lower: str) -> bool:
        """Parse '1', '1 paid', '1 remind', '1 cancel' against an active
        owed-list session. Returns True if the message was handled.
        """
        import re as _re

        from app.bot.owed_list_session import get_owed_list

        m = _re.match(r"^\s*(\d{1,2})(?:\s+(paid|remind|cancel|void))?\s*$", text_lower)
        if not m:
            return False
        invoice_ids = get_owed_list(sender)
        if not invoice_ids:
            self.client.send_text(sender, "That invoice list expired or is unavailable. Reply *owed* to refresh it.")
            return True
        idx = int(m.group(1)) - 1
        action = (m.group(2) or "view").lower()
        if idx < 0 or idx >= len(invoice_ids):
            self.client.send_text(
                sender,
                "That number isn't on the list. Reply *owed* to refresh the list.",
            )
            return True
        invoice_id = invoice_ids[idx]
        issuer_id = self.invoice_processor._resolve_issuer_id(sender)
        if issuer_id is None:
            self.client.send_text(sender, "Link your WhatsApp number to your business before accessing invoices.")
            return True

        data_owner_id = get_data_owner_id(issuer_id, self.db)
        invoice = (
            self.db.query(models.Invoice)
            .filter(
                *revenue_invoice_filters(data_owner_id),
                models.Invoice.invoice_id == invoice_id,
                models.Invoice.status.in_(["pending", "awaiting_confirmation"]),
            )
            .first()
        )
        if invoice is None:
            self.client.send_text(
                sender,
                "This invoice is no longer outstanding in your workspace. Reply *owed* to refresh.",
            )
            return True
        if action == "view":
            from urllib.parse import quote

            amount = fmt_money(invoice.amount, invoice.currency or "NGN", decimals=True, convert=False)
            self.client.send_text(
                sender,
                (
                    f"*{invoice.invoice_id}*\n{amount} · {invoice.status.replace('_', ' ')}\n"
                    f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/invoices/{quote(invoice.invoice_id, safe='')}\n\n"
                    f"No changes made. Reply '{idx + 1} paid' only after verifying receipt of the money."
                ),
            )
            return True
        if issuer_id != data_owner_id:
            self.client.send_text(
                sender,
                "Your team role is read-only. Ask the business owner or admin to change invoices.",
            )
            return True

        if action in {"paid"}:
            self._owed_action_mark_paid(sender, issuer_id, invoice_id)
        elif action == "remind":
            self._owed_action_remind(sender, issuer_id, invoice_id)
        elif action in {"cancel", "void"}:
            self._owed_action_cancel(sender, issuer_id, invoice_id)
        return True

    def _owed_action_mark_paid(self, sender: str, issuer_id: int, invoice_id: str) -> None:
        try:
            invoice_service = build_invoice_service(self.db, user_id=issuer_id)
            invoice_service.update_status(
                issuer_id,
                invoice_id,
                "paid",
                updated_by_user_id=issuer_id,
            )
            self.client.send_text(
                sender,
                f"✅ Marked *{invoice_id}* as paid. Receipt is on its way to the customer.",
            )
        except Exception as exc:
            logger.exception("owed-list mark-paid failed for %s", invoice_id)
            self.client.send_text(
                sender,
                f"⚠️ Couldn't mark that invoice as paid: {exc}",
            )

    def _owed_action_cancel(self, sender: str, issuer_id: int, invoice_id: str) -> None:
        try:
            invoice_service = build_invoice_service(self.db, user_id=issuer_id)
            invoice_service.update_status(
                issuer_id,
                invoice_id,
                "cancelled",
                updated_by_user_id=issuer_id,
            )
            self.client.send_text(
                sender,
                f"❌ Invoice *{invoice_id}* cancelled.",
            )
        except Exception as exc:
            logger.exception("owed-list cancel failed for %s", invoice_id)
            self.client.send_text(
                sender,
                f"⚠️ Couldn't cancel that invoice: {exc}",
            )

    def _owed_action_remind(self, sender: str, issuer_id: int, invoice_id: str) -> None:
        from sqlalchemy.orm import joinedload

        from app.models.models import Invoice

        invoice = (
            self.db.query(Invoice)
            .options(joinedload(Invoice.customer), joinedload(Invoice.issuer))
            .filter(
                Invoice.issuer_id == issuer_id,
                Invoice.invoice_id == invoice_id,
            )
            .first()
        )
        if not invoice or not invoice.customer:
            self.client.send_text(sender, "⚠️ Couldn't find that invoice.")
            return
        if not invoice.customer.phone:
            self.client.send_text(
                sender,
                f"⚠️ {invoice.customer.name or 'That customer'} has no phone on file. "
                "Add it at suoops.com/dashboard/customers and try again.",
            )
            return
        try:
            from app.workers.tasks.messaging_tasks import (
                _send_customer_whatsapp_reminder,
            )

            tier = "customer_manual"
            business_name = invoice.issuer.business_name or invoice.issuer.name
            ok = _send_customer_whatsapp_reminder(
                invoice,
                invoice.customer,
                invoice.issuer,
                tier,
                business_name,
            )
        except Exception:
            logger.exception("owed-list remind failed for %s", invoice_id)
            ok = False
        if ok:
            cname = invoice.customer.name or "your customer"
            self.client.send_text(
                sender,
                f"📨 Reminder sent to *{cname}* for invoice *{invoice_id}*.",
            )
        else:
            self.client.send_text(
                sender,
                "⚠️ Couldn't send the reminder right now. The customer may need "
                "to message you first to open the WhatsApp window.",
            )

    # ── Account / "me" status ──────────────────────────────────
    def _send_account_status(self, sender: str, issuer_id: int) -> None:
        """One-screen account snapshot: verified, bank, currency, plan, quota."""
        user = self.db.query(models.User).filter(models.User.id == issuer_id).first()
        if not user:
            return
        biz = user.business_name or user.name or "Your business"
        verified = "✅ Verified" if getattr(user, "phone_verified", False) else "⚠️ Phone unverified"
        bank_name = user.bank_name or user.payout_bank_name or None
        acct = user.account_number or user.payout_account_number or None
        if bank_name and acct:
            masked = f"****{acct[-4:]}" if len(acct) >= 4 else acct
            bank_line = f"🏦 {bank_name} {masked}"
        else:
            bank_line = "🏦 No bank set — add one at suoops.com/dashboard/settings"
        currency = (getattr(user, "preferred_currency", "NGN") or "NGN").upper()
        wallet_naira = int(getattr(user, "wallet_balance_kobo", 0) or 0) // 100

        lines = [
            f"📋 *{biz}*",
            "",
            verified,
            bank_line,
            f"🌍 Currency: *{currency}*",
            f"👛 Wallet: *₦{wallet_naira:,}*",
        ]
        if wallet_naira < 500:
            lines.append("")
            lines.append("⚠️ Wallet low — top up at suoops.com/dashboard/billing/purchase")
        self.client.send_text(sender, "\n".join(lines))

    # ── Undo last invoice (5-minute window) ────────────────────
    def _handle_undo_last_invoice(self, sender: str, issuer_id: int) -> None:
        import datetime as _dt

        from sqlalchemy.orm import joinedload

        from app.models.models import Invoice

        cutoff = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=5)
        invoice = (
            self.db.query(Invoice)
            .options(joinedload(Invoice.customer))
            .filter(
                Invoice.issuer_id == issuer_id,
                Invoice.invoice_type == "revenue",
                Invoice.status.in_(["pending", "awaiting_confirmation"]),
                Invoice.created_at >= cutoff,
            )
            .order_by(Invoice.created_at.desc())
            .first()
        )
        if not invoice:
            self.client.send_text(
                sender,
                "Nothing to undo — the *undo* shortcut only works within 5 minutes "
                "of creating an invoice.\n\nTo cancel an older one, type *owed* "
                "and reply with `<n> cancel`.",
            )
            return
        try:
            invoice_service = build_invoice_service(self.db, user_id=issuer_id)
            invoice_service.update_status(
                issuer_id,
                invoice.invoice_id,
                "cancelled",
                updated_by_user_id=issuer_id,
            )
        except Exception as exc:
            logger.exception("undo-last failed")
            self.client.send_text(sender, f"⚠️ Couldn't undo that invoice: {exc}")
            return
        cname = (invoice.customer.name if invoice.customer else None) or "your customer"
        money = fmt_money(
            float(invoice.amount),
            invoice.currency or get_user_currency(self.db, issuer_id),
            convert=False,
        )
        self.client.send_text(
            sender,
            f"↩️ Undone — invoice *{invoice.invoice_id}* ({cname}, {money}) is cancelled.",
        )

    def _save_feedback(self, sender: str, text: str) -> bool:
        """Save a feedback reply as a testimonial and thank the user.

        Returns True if feedback was captured, False otherwise.
        """
        from app.workers.tasks.feedback_tasks import clear_feedback_pending

        issuer_id = self.invoice_processor._resolve_issuer_id(sender)
        if issuer_id is None:
            return False

        # Check they don't already have one
        existing = self.db.query(models.Testimonial).filter(models.Testimonial.user_id == issuer_id).first()
        if existing:
            clear_feedback_pending(sender)
            return False

        testimonial = models.Testimonial(
            user_id=issuer_id,
            text=text[:500],
            rating=5,
        )
        self.db.add(testimonial)
        self.db.commit()
        clear_feedback_pending(sender)

        self.client.send_text(
            sender,
            "🙏 *Thank you for your feedback!*\n\n"
            "Your words mean a lot to us. We may feature your review "
            "on our website to help other businesses discover SuoOps.\n\n"
            "Keep growing! 💪",
        )
        logger.info("Feedback captured from user %d via WhatsApp", issuer_id)
        return True

    def _handle_conversational(self, sender: str, text_lower: str) -> bool:
        """Handle conversational/social messages naturally.

        Returns True if a response was sent, False to continue processing.
        """
        # ── Thank-you ──
        thank_phrases = {
            "thanks",
            "thank you",
            "thank u",
            "thanx",
            "thx",
            "thanks a lot",
            "thanks so much",
            "much appreciated",
            "appreciate it",
            "cheers",
            "awesome thanks",
            "okay thanks",
            "ok thanks",
            "alright thanks",
            "great thanks",
            "cool thanks",
            "wonderful",
        }
        if text_lower in thank_phrases:
            self.client.send_text(
                sender, "You're welcome! 😊\n\n" "Let me know if you need anything else — I'm always here."
            )
            return True

        # ── Goodbye ──
        bye_phrases = {
            "bye",
            "goodbye",
            "good bye",
            "good night",
            "goodnight",
            "later",
            "see you",
            "see ya",
            "talk later",
            "gotta go",
            "bye bye",
            "take care",
            "night",
            "nighty night",
        }
        if text_lower in bye_phrases:
            self.client.send_text(
                sender, "Goodbye! 👋 Have a great one.\n\n" "I'm here whenever you need me — just send a message!"
            )
            return True

        # ── How are you / smalltalk ──
        smalltalk_phrases = {
            "how are you",
            "how are u",
            "how you dey",
            "how far",
            "how body",
            "how e dey go",
            "what's good",
            "how's it going",
            "how is it going",
            "how do you do",
            "how's your day",
        }
        if text_lower in smalltalk_phrases:
            self.client.send_text(
                sender,
                "I'm doing great, thanks for asking! 😄\n\n"
                "Ready to help with invoices, expenses, or anything else.\n"
                "What can I do for you today?",
            )
            return True

        # ── Positive feedback ──
        positive_phrases = {
            "nice",
            "cool",
            "great",
            "awesome",
            "perfect",
            "amazing",
            "love it",
            "fantastic",
            "brilliant",
            "sweet",
            "dope",
            "lit",
            "fire",
            "legit",
            "well done",
            "good job",
            "excellent",
        }
        if text_lower in positive_phrases:
            self.client.send_text(sender, "Glad to hear that! 🎉\n\n" "Need anything else? Just ask!")
            return True

        # ── Laughter ──
        laugh_phrases = {"lol", "haha", "hahaha", "😂", "🤣", "😁", "😄", "lmao"}
        if text_lower in laugh_phrases:
            self.client.send_text(sender, "😄 Glad I could bring a smile!\n\n" "Anything I can help with?")
            return True

        # ── Emoji-only messages ──
        if all(not c.isalnum() and not c.isspace() for c in text_lower) and len(text_lower.strip()) > 0:
            # Pure emoji/symbol message
            self.client.send_text(sender, "😊 Nice!\n\nAnything I can help you with?")
            return True

        # ── "Who are you" / identity ──
        identity_phrases = {
            "who are you",
            "what are you",
            "are you a bot",
            "are you real",
            "are you human",
            "is this a bot",
            "what is this",
            "what's this number",
        }
        if text_lower in identity_phrases:
            self.client.send_text(
                sender,
                "I'm *SuoOps* 🇳🇬 — your AI-powered invoice assistant!\n\n"
                "I help you create invoices, track expenses, and manage "
                "your business — all from WhatsApp.\n\n"
                "Type *help* to see everything I can do.",
            )
            return True

        return False

    def _send_analytics(self, sender: str, issuer_id: int) -> None:
        """Send business analytics snapshot via WhatsApp."""

        try:
            period = "30d"
            start_date, end_date = get_date_range(period)
            conversion_rate = get_conversion_rate("NGN")
            data_owner_id = get_data_owner_id(issuer_id, self.db)

            revenue = calculate_revenue_metrics(self.db, data_owner_id, start_date, end_date, conversion_rate)
            invoices = calculate_invoice_metrics(self.db, data_owner_id, start_date, end_date)
            customers = calculate_customer_metrics(self.db, data_owner_id, start_date, end_date)
            cash = calculate_cash_position(self.db, data_owner_id)

            # Resolve user's preferred display currency
            currency = get_user_currency(self.db, issuer_id)

            def fmt(amount: float) -> str:
                return fmt_money(amount, currency, decimals=currency == "USD")

            # Build growth indicator
            growth = revenue.growth_rate
            if growth > 0:
                growth_icon = "📈"
                growth_text = f"+{growth:.0f}%"
            elif growth < 0:
                growth_icon = "📉"
                growth_text = f"{growth:.0f}%"
            else:
                growth_icon = "➡️"
                growth_text = "0%"

            # Collection rate
            collection = (invoices.paid_invoices / invoices.total_invoices * 100) if invoices.total_invoices > 0 else 0

            msg = (
                f"📊 *Your Business Report ({currency})*\n"
                f"💰 Cash in today (WAT): {fmt(cash['cash_collected_today'])}\n"
                f"⏳ Outstanding (all dates): {fmt(cash['total_outstanding'])}\n"
                f"🔴 Overdue (all dates): {fmt(cash['total_overdue'])}\n\n"
                f"*Invoices created {start_date:%d %b}–{end_date:%d %b %Y}*\n"
                "━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"{growth_icon} *Revenue {growth_text} vs prev*\n"
                f"💰 Total: {fmt(revenue.total_revenue)}\n"
                f"✅ Collected: {fmt(revenue.paid_revenue)}\n"
                f"⏳ Pending: {fmt(revenue.pending_revenue)}\n"
                f"🔴 Overdue: {fmt(revenue.overdue_revenue)}\n\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "📄 *Invoices*\n"
                "━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"📋 Total: {invoices.total_invoices}\n"
                f"✅ Paid: {invoices.paid_invoices}\n"
                f"⏳ Pending: {invoices.pending_invoices}\n"
            )

            if invoices.awaiting_confirmation:
                msg += f"🔔 Awaiting: {invoices.awaiting_confirmation}\n"
            if invoices.overdue_invoices if hasattr(invoices, "overdue_invoices") else 0:
                msg += f"🔴 Overdue: {invoices.overdue_invoices}\n"

            msg += (
                f"📊 Collection: {collection:.0f}%\n\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "👥 *Customers*\n"
                "━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"👥 Total: {customers.total_customers}\n"
                f"🆕 Active this month: {customers.active_customers}\n"
                f"🔄 Repeat rate: {customers.repeat_customer_rate:.0f}%\n\n"
            )

            if revenue.average_invoice_value:
                msg += f"💵 Avg invoice: {fmt(revenue.average_invoice_value)}\n\n"

            msg += "━━━━━━━━━━━━━━━━━━━━━\n" "💡 Full analytics at suoops.com/dashboard/analytics"

            self.client.send_text(sender, msg)

            # Mobile-optimized visual cash snapshot (non-fatal if it fails)
            try:
                self._send_cash_snapshot_image(sender, data_owner_id, currency)
            except Exception as img_err:  # noqa: BLE001
                logger.warning("Cash snapshot image failed for user %s: %s", issuer_id, img_err)

        except Exception as exc:
            logger.exception("Error generating analytics for user %s: %s", issuer_id, exc)
            self.client.send_text(
                sender,
                "⚠️ Couldn't generate your report right now. "
                "Try again or view full analytics at suoops.com/dashboard/analytics",
            )

    def _send_cash_snapshot_image(self, sender: str, issuer_id: int, currency: str) -> None:
        """Render the cash-first dashboard as a mobile image and send via WhatsApp."""
        from app.services.cash_dashboard_image import build_cash_snapshot_png

        cash = calculate_cash_position(self.db, issuer_id)
        user = self.db.query(models.User).filter(models.User.id == issuer_id).first()
        business = getattr(user, "business_name", None) or getattr(user, "name", None) or "Your Business"

        png = build_cash_snapshot_png(cash, str(business), currency)
        media_id = self.client.upload_media(png, "image/png", "cash-snapshot.png")
        if media_id:
            self.client.send_image(sender, media_id, caption="💰 Your cash snapshot")

    def _send_tax_report(self, sender: str, issuer_id: int) -> None:
        """Generate and send the latest monthly tax report PDF via WhatsApp."""
        import datetime as dt

        try:
            now = dt.datetime.now(dt.timezone.utc)
            year = now.year
            month = now.month

            # Try current month first, fall back to previous month
            from app.models.tax_models import MonthlyTaxReport

            report = (
                self.db.query(MonthlyTaxReport)
                .filter(
                    MonthlyTaxReport.user_id == issuer_id,
                    MonthlyTaxReport.period_type == "month",
                )
                .order_by(MonthlyTaxReport.generated_at.desc())
                .first()
            )

            # If no report exists, generate one for the current month
            if not report:
                from app.services.tax_reporting_service import TaxReportingService

                try:
                    service = TaxReportingService(self.db)
                    report = service.generate_report(
                        user_id=issuer_id,
                        period_type="month",
                        year=year,
                        month=month,
                        basis="paid",
                    )
                    self.db.commit()
                except Exception as gen_err:
                    logger.warning("Failed to generate tax report for user %s: %s", issuer_id, gen_err)

            if not report:
                self.client.send_text(
                    sender,
                    "📊 No tax report data found yet.\n\n"
                    "Create some invoices first, then type *tax report* "
                    "to get your tax summary!",
                )
                return

            # Generate PDF if not already present
            if not report.pdf_url:
                try:
                    from app.services.pdf_service import PDFService
                    from app.services.tax_reporting.computations import (
                        compute_expenses_by_date_range,
                        compute_revenue_by_date_range,
                    )
                    from app.storage.s3_client import S3Client

                    total_revenue = float(
                        compute_revenue_by_date_range(self.db, issuer_id, report.start_date, report.end_date, "paid")
                    )
                    total_expenses = float(
                        compute_expenses_by_date_range(self.db, issuer_id, report.start_date, report.end_date)
                    )

                    pdf_service = PDFService(S3Client())
                    pdf_url = pdf_service.generate_monthly_tax_report_pdf(
                        report,
                        basis="paid",
                        total_revenue=total_revenue,
                        total_expenses=total_expenses,
                    )

                    from app.services.tax_reporting_service import TaxReportingService

                    TaxReportingService(self.db).attach_report_pdf(report, pdf_url)
                    report.pdf_url = pdf_url
                    self.db.commit()
                except Exception as pdf_err:
                    logger.warning("Failed to generate tax PDF for user %s: %s", issuer_id, pdf_err)

            # Build period label
            if report.start_date:
                period_label = report.start_date.strftime("%B %Y")
            else:
                period_label = f"{report.year}-{report.month:02d}" if report.month else str(report.year)

            # Format amounts in user's preferred currency
            currency = get_user_currency(self.db, issuer_id)

            def fmt(val) -> str:
                return fmt_money(float(val or 0), currency, compact=True)

            profit = float(report.assessable_profit or 0)
            levy = float(report.levy_amount or 0)
            vat = float(report.vat_collected or 0)

            msg = (
                f"📊 *Tax Report — {period_label}*\n"
                "━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"💰 Assessable Profit: {fmt(profit)}\n"
                f"📋 Dev Levy: {fmt(levy)}\n"
                f"{report.income_summary}\n"
            )

            if vat > 0:
                msg += f"💵 VAT Collected: {fmt(vat)}\n"

            msg += "\nBased on recorded period profit only. Not a tax bill.\n"

            # Send text summary first
            self.client.send_text(sender, msg)

            # Send PDF if available — upload directly to WhatsApp (S3 presigned
            # URLs are blocked by WhatsApp servers → 403 Forbidden)
            if report.pdf_url:
                from app.storage.s3_client import S3Client as _S3

                _s3 = _S3()
                s3_key = _s3.extract_key_from_url(report.pdf_url)
                pdf_bytes = _s3.download_bytes(s3_key) if s3_key else None

                if pdf_bytes:
                    filename = f"TaxReport_{period_label.replace(' ', '_')}.pdf"
                    media_id = self.client.upload_media(pdf_bytes, "application/pdf", filename)
                    if media_id:
                        self.client.send_document(
                            sender,
                            media_id,
                            filename,
                            f"📄 Tax Report — {period_label}",
                        )
                    else:
                        self.client.send_text(
                            sender, "💡 Couldn't attach PDF right now. " "Download it at suoops.com/dashboard/tax"
                        )
                else:
                    self.client.send_text(
                        sender, "💡 PDF not available right now. " "Download it at suoops.com/dashboard/tax"
                    )
            else:
                self.client.send_text(
                    sender, "💡 PDF not available right now. " "Download it at suoops.com/dashboard/tax"
                )

        except Exception as exc:
            logger.exception("Error sending tax report for user %s: %s", issuer_id, exc)
            self.client.send_text(
                sender,
                "⚠️ Couldn't generate your tax report right now. " "Try again or download at suoops.com/dashboard/tax",
            )

    def _toggle_currency(self, sender: str, issuer_id: int, text_lower: str) -> None:
        """Toggle or display the user's preferred currency (NGN / USD)."""
        from app.services.exchange_rate import get_ngn_usd_rate

        user = self.db.query(models.User).filter(models.User.id == issuer_id).first()
        if not user:
            return

        current = getattr(user, "preferred_currency", "NGN") or "NGN"

        # Explicit switch requests
        usd_words = {"usd", "dollar", "dollars", "show usd", "show dollars"}
        ngn_words = {"naira", "ngn", "show naira"}

        if text_lower in usd_words:
            new = "USD"
        elif text_lower in ngn_words:
            new = "NGN"
        else:
            # "currency" → toggle to the opposite
            new = "USD" if current == "NGN" else "NGN"

        user.preferred_currency = new  # type: ignore[assignment]
        self.db.commit()

        # Build confirmation
        rate = get_ngn_usd_rate()
        if new == "USD":
            self.client.send_text(
                sender,
                "💱 *Currency set to USD* 🇺🇸\n\n"
                f"Live rate: ₦{rate:,.0f} = $1\n"
                "All amounts will now show in dollars.\n\n"
                "Type *naira* to switch back.",
            )
        else:
            self.client.send_text(
                sender,
                "💱 *Currency set to Naira* 🇳🇬\n\n"
                "All amounts will show in ₦.\n\n"
                "Type *usd* to switch to dollars.",
            )

    def _send_help_guide(self, sender: str, issuer_id: int) -> None:
        if self._send_draft_guidance(sender):
            return
        self.client.send_text(
            sender,
            "*What would you like to do?*\n\n"
            "*invoice* - create an invoice step by step\n"
            "*products* - invoice from your stock\n"
            "*business* - purchases, suppliers, receiving, expenses, customers and paid sales\n"
            "*add product* - open the guided product form\n"
            "*owed* - see unpaid invoices and choose a follow-up\n"
            "*status* - cash today and outstanding balances\n"
            "*orders* - paid store orders and next steps\n"
            "*storefront* - get your store link\n"
            "*wallet* - check your invoicing wallet\n"
            "*report* - business figures; *summary* - business priorities\n\n"
            'You can say "Who hasn\'t paid me?" or "Show me my balance".\n'
            "*continue* resumes a draft; *cancel draft* discards it without changing existing invoices.\n"
            "*full guide* - all invoice and expense examples\n"
            "*support* - reach our team",
        )

    def _send_full_help_guide(self, sender: str, issuer_id: int) -> None:
        """Send comprehensive help guide to a business user."""
        help_message = (
            "📖 *SuoOps Invoice Guide*\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "📝 *CREATE AN INVOICE*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "`Invoice [Name] [Phone] [Amount] [Item], [Amount] [Item]`\n\n"
            "*Single Item:*\n"
            "• `Invoice Joy 08012345678 12000 wig`\n"
            "• `Invoice Mike 25000 consulting`\n\n"
            "*Multiple Items:*\n"
            "• `Invoice Ada 08012345678 11000 Design, 10000 Printing, 1000 Delivery`\n"
            "• `Invoice Blessing 5000 braids, 2000 gel, 500 pins`\n\n"
        )

        # Inventory is free — always show the inventory section.
        help_message += (
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "📦 *INVOICE FROM INVENTORY*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "• Type *products* — browse & pick from your stock\n"
            "• Type *business* — purchases, receiving, expense links, customer search and paid sales\n"
            "• Type *orders* — paid storefront orders and what to do next\n"
            "• Type *search wig* — find a specific product\n"
            "• Select items, set quantities, send invoice!\n\n"
        )

        help_message += (
            "⚠️ *IMPORTANT:*\n"
            "• Put amount BEFORE item name (11000 Design ✅, NOT Design 11000 ❌)\n"
            "• Commas in numbers are fine (11,000 ✅ or 11000 ✅)\n"
            "• Separate items with commas\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "📅 *SET A DUE DATE (Optional)*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "Add due date to any invoice:\n"
            "• `Invoice Joy 5000 wig tomorrow`\n"
            "• `Invoice Joy 5000 wig due in 7 days`\n"
            "• `Invoice Joy 5000 wig due friday`\n"
            "• `Invoice Joy 5000 wig due march 5`\n\n"
            "💡 If you don't set one, it defaults to 3 days.\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "📱 *WHAT HAPPENS NEXT*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "1️⃣ Customer gets WhatsApp notification\n"
            "2️⃣ They reply 'Hi' → get payment details + PDF\n"
            "3️⃣ They pay & tap 'I've Paid' → you're notified!\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "💸 *TRACK EXPENSES*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "• `Expense: ₦5,000 for transport`\n"
            "• `Spent 3000 naira on data`\n"
            "• Send a photo of your receipt 📸\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "📊 *BUSINESS REPORT*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "Type *report* — get revenue, invoices & customer stats\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "🏛️ *TAX REPORT*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "Type *tax report* — get your tax summary + PDF\n\n"
            "👛 Type *wallet* — check your balance & top up\n"
            "🛒 Type *storefront* — get your store link (customers pay online)\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "💱 *CURRENCY DISPLAY*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "Type *usd* — show amounts in US Dollars\n"
            "Type *naira* — switch back to Naira (₦)\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 *TIPS*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "• Set up bank details in your dashboard first\n"
            "• Share the payment link if customer doesn't reply\n"
            "• Track all invoices at suoops.com/dashboard\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "🆘 *SUPPORT & QUESTIONS*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "❓ *Ask me anything:*\n"
            '  "how to get paid", "pricing", "verify my number"\n\n'
            "🚀 Type *setup* — check your account status\n"
            "🆘 Type *support* — reach our team\n"
            "🌐 Visit support.suoops.com for more help"
        )
        self.client.send_text(sender, help_message)

    async def _handle_interactive_message(self, sender: str, message: dict[str, Any]) -> None:
        """Handle interactive button clicks and list selections from WhatsApp."""
        button_id = message.get("button_id", "")
        # List replies come through as list_reply_id / list_reply_title
        list_reply_id = message.get("list_reply_id", "")

        interactive_id = button_id or list_reply_id
        if interactive_id.startswith("clarify_"):
            if not await self.invoice_processor.handle_clarification(sender, interactive_id):
                self.client.send_text(
                    sender,
                    "That draft has expired or was completed. Type *invoice* to start a new one.",
                )
            return

        logger.info(
            "[INTERACTIVE] From %s: button_id=%s, list_reply_id=%s",
            sender,
            button_id,
            list_reply_id,
        )

        # ── Guided invoice review buttons ──────────────────────────
        if button_id.startswith("onb_"):
            from app.bot.onboarding_flow import (
                get_onboarding_session,
                handle_onboarding_reply,
            )

            session = get_onboarding_session(sender)
            if session:
                if session.user_id != self.invoice_processor._resolve_issuer_id(sender):
                    self._send_draft_guidance(sender)
                    return
                invoice_data = handle_onboarding_reply(
                    session,
                    self.client,
                    sender,
                    button_id,
                    db=self.db,
                )
                if invoice_data:
                    await self._finalize_onboarded_invoice(sender, invoice_data)
                return
            self.client.send_text(
                sender,
                "That draft has expired or was completed. Type *invoice* to start a new one.",
            )
            return
        # ── End onboarding review buttons ──────────────────────────

        # ── Quota cap upgrade buttons ──────────────────────────────
        if button_id in ("quota_topup", "quota_store", "quota_later"):
            if button_id == "quota_topup":
                self.client.send_text(
                    sender,
                    "💳 Top up your invoice wallet: suoops.com/dashboard/billing/purchase",
                )
            elif button_id == "quota_store":
                self.client.send_text(
                    sender,
                    "🛍️ Set up your storefront so customers order & pay you online: " "suoops.com/dashboard/settings",
                )
            else:
                self.client.send_text(sender, "👍 No problem — I'll be here.")
            return
        # ── End quota buttons ──────────────────────────────────────

        # ── Product flow: cart action buttons ──────────────────────
        if button_id == "cart_add_more":
            self.product_flow.handle_add_more(sender)
            return

        if button_id == "cart_clear":
            self.product_flow.handle_clear_cart(sender)
            return
        # ── End product flow ───────────────────────────────────────

        # Handle "I've Paid" button click
        if button_id == "confirm_paid" or button_id.startswith("paid_"):
            if self.invoice_processor.handle_customer_paid(sender):
                logger.info("Handled payment confirmation button from customer %s", sender)
                return

        # Handle other buttons as opt-in (Hi, Get Details, etc.)
        if button_id in ("opt_in", "get_details", "hi"):
            if self.invoice_processor.handle_customer_optin(sender):
                logger.info("Handled opt-in button from customer %s", sender)
                return

        logger.warning("[INTERACTIVE] Unhandled: id=%s", interactive_id)

    async def _handle_image_message(self, sender: str, message: dict[str, Any]) -> None:
        """Handle image messages (receipt photos)"""
        draft = load_draft("business_action", sender)
        if draft and draft.get("result") is None:
            self.business_flow.resume(sender)
            return
        parse = {}  # Empty parse for images
        await self.expense_processor.handle(sender, parse, message)

    @property
    def speech_service(self):
        return self._get_speech_service()

    def _get_speech_service(self):
        if self._speech_service is None:
            from app.services.speech_service import SpeechService

            self._speech_service = SpeechService()
        return self._speech_service

    def handle_webhook(self, payload: dict[str, Any]) -> None:
        """Synchronous convenience wrapper for legacy callers."""
        import asyncio

        asyncio.run(self.handle_incoming(payload))
