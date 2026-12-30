"""Inline edit by reply.

When a user replies to a bot message with an edit command like
"make it 5000" or "change amount to 8,000" about their most recent
*pending* invoice (created within the last 30 minutes), we explain that
issued invoices can't change: the fee was charged on the issued amount.
Corrections happen on the draft, before the invoice is created.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from app.models import models

logger = logging.getLogger(__name__)

EDIT_WINDOW_MINUTES = 30

# Matches: "make it 5000", "change amount to 5,000", "amount 5000",
# "5k instead", "actually 5000", "set amount to 5000".
_AMOUNT_EDIT_RE = re.compile(
    r"(?:make it|change (?:the )?amount to|amount(?: is)?|set amount to|actually|"
    r"correction|edit(?: amount)? to)\s*"
    r"(?:₦|n|\$|£|€)?\s*"
    r"(\d{1,3}(?:[,\s]?\d{3})*(?:\.\d+)?|\d+)\s*([km]?)\b",
    re.IGNORECASE,
)


def _parse_amount_edit(text: str) -> float | None:
    """Try to extract a new amount from an edit-style reply.
    Returns the number as a float, or None if no edit intent detected.
    """
    if not text:
        return None
    m = _AMOUNT_EDIT_RE.search(text)
    if not m:
        return None
    raw, suffix = m.group(1), (m.group(2) or "").lower()
    try:
        value = float(raw.replace(",", "").replace(" ", ""))
    except ValueError:
        return None
    if suffix == "k":
        value *= 1_000
    elif suffix == "m":
        value *= 1_000_000
    if value <= 0:
        return None
    return value


def try_handle_inline_edit(
    db,
    client,
    sender: str,
    text: str,
    *,
    issuer_id: int | None,
) -> bool:
    """Best-effort inline edit. Returns True if we handled the message
    (caller should stop processing), False otherwise.
    """
    if not issuer_id or not text:
        return False
    new_amount = _parse_amount_edit(text)
    if new_amount is None:
        return False

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=EDIT_WINDOW_MINUTES)
    invoice = (
        db.query(models.Invoice)
        .filter(
            models.Invoice.issuer_id == issuer_id,
            models.Invoice.invoice_type == "revenue",
            models.Invoice.status == "pending",
            models.Invoice.created_at >= cutoff,
        )
        .order_by(models.Invoice.created_at.desc())
        .first()
    )
    if not invoice:
        # Nothing recent to edit; let the normal flow handle the text.
        return False

    # An issued invoice is final: its fee was charged on this amount and the buyer already has it.
    # Changing the amount would let a seller collect more than the fee was charged on.
    client.send_text(
        sender,
        f"{invoice.invoice_id} is already issued, so its amount can't change. "
        "Cancel it and send a new invoice with the right amount. "
        "The fee for an issued invoice isn't refunded, so check the draft before you send.",
    )
    return True


__all__ = ["try_handle_inline_edit"]
