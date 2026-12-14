"""Private seller projections. Never attach these fields to a buyer invoice."""

from sqlalchemy import and_
from sqlalchemy.orm import Session

from app.models.models import Invoice
from app.models.models import StorefrontOrderEscrow as Escrow
from app.models.payment_models import PaymentTransaction

_FIELDS = ("gross_kobo", "processor_kobo", "platform_kobo", "credit_kobo", "net_kobo")


def international_fees(metadata: object, escrow: Escrow) -> dict[str, int] | None:
    """Read the charge-time snapshot, never today's prices or arbitrary metadata."""
    fees = metadata.get("international_fees") if isinstance(metadata, dict) else None
    if not escrow.charge_reference or not isinstance(fees, dict):
        return None
    if any(type(fees.get(key)) is not int or fees[key] < 0 for key in _FIELDS):
        return None
    gross, processor, platform, credit, net = (fees[key] for key in _FIELDS)
    if gross != escrow.gross_kobo or net != escrow.payout_kobo or net != gross - processor - platform + credit:
        return None
    return {key: fees[key] for key in _FIELDS}


def seller_settlements(db: Session, seller_id: int):
    return (
        db.query(Escrow, Invoice.invoice_id, PaymentTransaction.payment_metadata)
        .join(Invoice, Invoice.id == Escrow.invoice_id)
        .outerjoin(
            PaymentTransaction,
            and_(
                PaymentTransaction.reference == Escrow.charge_reference,
                PaymentTransaction.user_id == Escrow.seller_id,
            ),
        )
        .filter(Escrow.seller_id == seller_id, Invoice.issuer_id == seller_id)
    )


def settlement_item(escrow: Escrow, invoice_id: str, metadata: object) -> dict:
    item = {
        "invoice_id": invoice_id,
        "status": escrow.status,
        "gross_kobo": escrow.gross_kobo,
        "payout_kobo": escrow.payout_kobo,
        "created_at": escrow.created_at,
        "settle_at": escrow.settle_at,
        "released_at": escrow.released_at,
    }
    if fees := international_fees(metadata, escrow):
        item["international_fees"] = fees
    return item
