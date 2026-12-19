"""Shared, atomic paid-sale entry for dashboard and WhatsApp."""

from app.models.models import Invoice
from app.models.schemas.invoice import QuickSaleCreate
from app.services.invoice_service import InvoiceService


def record_quick_sale(
    service: InvoiceService, owner_id: int, actor_id: int, data: QuickSaleCreate, *, quoted_fee_kobo: int | None = None,
) -> Invoice:
    return service.create_invoice(
        issuer_id=owner_id,
        data={
            "amount": data.amount,
            "currency": data.currency,
            "invoice_type": "revenue",
            "channel": "quick_sale",
            "quoted_fee_kobo": quoted_fee_kobo,
            "payment_method": data.payment_method,
            "customer_name": (data.customer_name or "").strip() or "Walk-in Customer",
            "source_message_key": f"quick-sale:{data.operation_id}" if data.operation_id else None,
            "lines": [line.model_dump() for line in data.lines] if data.lines is not None else [{
                "description": (data.description or "").strip() or "Walk-in sale",
                "quantity": 1, "unit_price": data.amount,
            }],
        },
        async_pdf=True,
        created_by_user_id=actor_id,
        settle_paid=True,
    )
