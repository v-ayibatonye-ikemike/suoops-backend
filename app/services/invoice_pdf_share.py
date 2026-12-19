import hashlib
import logging
import re
import secrets

from fastapi import HTTPException
from redis.exceptions import RedisError

from app.db.redis_client import get_redis_client
from app.models.models import Invoice
from app.utils.invoice_delivery import invoice_has_contact

logger = logging.getLogger(__name__)
SHARE_TTL = 7 * 24 * 60 * 60


def can_share(invoice: Invoice) -> bool:
    return (
        invoice.invoice_type == "revenue"
        and invoice.status in {"pending", "awaiting_confirmation"}
        and invoice.channel not in {"storefront", "quick_sale"}
        and bool(invoice.pdf_url)
        and not invoice_has_contact(invoice)
    )


def _key(token: str) -> str:
    return "invoice-pdf-share:" + hashlib.sha256(token.encode()).hexdigest()


def create_token(invoice_id: str) -> str:
    token = secrets.token_urlsafe(16)
    try:
        if get_redis_client().set(_key(token), invoice_id, ex=SHARE_TTL, nx=True):
            return token
    except (RedisError, RuntimeError):
        logger.exception("Could not store invoice PDF share")
    else:
        logger.error("Invoice PDF share token collision")
    raise HTTPException(status_code=503, detail="Could not create the PDF link. Try again.")


def resolve_token(token: str) -> str | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{22}", token):
        return None
    try:
        return get_redis_client().get(_key(token))
    except (RedisError, RuntimeError) as exc:
        logger.exception("Could not retrieve invoice PDF share")
        raise HTTPException(status_code=503, detail="PDF links are temporarily unavailable.") from exc
