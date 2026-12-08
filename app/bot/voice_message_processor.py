from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.bot.invoice_intent_processor import InvoiceIntentProcessor
from app.bot.nlp_service import NLPService
from app.bot.whatsapp_client import WhatsAppClient
from app.core.config import settings
from app.models import models
from app.utils.currency_fmt import get_user_currency

logger = logging.getLogger(__name__)


class VoiceMessageProcessor:
    """Process WhatsApp voice notes by downloading, transcribing, and handling intents."""

    def __init__(
        self,
        client: WhatsAppClient,
        nlp: NLPService,
        invoice_processor: InvoiceIntentProcessor,
        speech_service_factory: Callable[[], Any],
        text_handler: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.client = client
        self.nlp = nlp
        self.invoice_processor = invoice_processor
        self._speech_service_factory = speech_service_factory
        self._text_handler = text_handler

    def _check_user_has_business_plan(self, sender: str) -> tuple[bool, models.User | None]:
        """
        Resolve the business user for a WhatsApp sender.

        Voice invoicing is free under the commission model, so access only
        requires a linked business account.

        Returns:
            (has_access: bool, user: User | None)
        """
        issuer_id = self.invoice_processor._resolve_issuer_id(sender)
        user = self.invoice_processor.db.get(models.User, issuer_id) if issuer_id is not None else None
        if not user:
            return False, None

        # Voice invoicing is free under the commission model.
        return True, user

    async def process(self, sender: str, media_id: str, payload: dict[str, Any]) -> None:
        try:
            # Check if voice feature is globally enabled
            if not settings.FEATURE_VOICE_ENABLED:
                self.client.send_text(
                    sender,
                    "🎙️ Voice invoices are currently unavailable.\n\n"
                    "Please send a text message instead:\n"
                    '"Invoice [Customer] [Amount] for [Description]"\n\n'
                    'Example: "Invoice Jane 50000 for logo design"',
                )
                return

            # Voice is free; we only need a linked business account.
            has_access, user = self._check_user_has_business_plan(sender)
            if not has_access or user is None:
                self.client.send_text(
                    sender,
                    "❌ Your WhatsApp number isn't linked to a business account.\n"
                    "Register at suoops.com to start invoicing!",
                )
                return

            media_url = await self.client.get_media_url(media_id)
            audio_bytes = await self.client.download_media(media_url)

            transcript = await self._speech_service_factory().transcribe_audio(audio_bytes)
            if not transcript or not transcript.strip():
                self.client.send_text(
                    sender,
                    "⚠️ Your voice message was too short or unclear.\n\n"
                    "Please try again and speak clearly:\n"
                    '"Invoice [Customer Name] [Amount] for [Description]"',
                )
                return

        except Exception as exc:  # noqa: BLE001
            logger.exception("[VOICE] Failed to process audio")
            error_msg = str(exc).lower()
            if "timeout" in error_msg or "connection" in error_msg:
                user_msg = (
                    "⚠️ The voice service is slow right now. " "Please try again in a moment or send a text message."
                )
            elif "too large" in error_msg or "size" in error_msg:
                user_msg = (
                    "⚠️ That voice message is too long.\n\n"
                    "Please keep it under 1 minute, or send a text message instead:\n"
                    "`Invoice Joy 08012345678, 5000 wig`"
                )
            else:
                user_msg = (
                    "❌ Sorry, I couldn't process that voice message.\n\n"
                    "Please try again or send a text message instead:\n"
                    "`Invoice Joy 08012345678, 5000 wig`"
                )
            self.client.send_text(sender, user_msg)
            return
        if self._text_handler:
            await self._text_handler(
                sender,
                {
                    **payload,
                    "type": "text",
                    "text": transcript,
                    "is_speech": True,
                },
            )
        else:
            parse = self.nlp.parse_text(
                transcript,
                is_speech=True,
                caller_currency=get_user_currency(self.invoice_processor.db, user.id),
            )
            await self.invoice_processor.handle(sender, parse, payload)
