from fastapi import APIRouter, HTTPException, Request

from app.api.dependencies import CurrentUserDep
from app.api.rate_limit import limiter
from app.models.schemas.invoice_interpretation import InvoiceInterpretIn, InvoiceInterpretOut
from app.services.invoice_interpretation import interpret_invoice

router = APIRouter()


@router.post("/interpret", response_model=InvoiceInterpretOut)
@limiter.limit("30/minute")
def interpret(request: Request, payload: InvoiceInterpretIn, current_user_id: CurrentUserDep) -> InvoiceInterpretOut:
    """Prepare a draft only: no persistence, delivery, quota use, or external AI."""
    try:
        return interpret_invoice(payload)
    except (ValueError, ArithmeticError) as exc:
        message = (
            str(exc) if isinstance(exc, ValueError)
            else "Please use smaller amounts with at most two decimal places."
        )
        raise HTTPException(status_code=422, detail=message) from exc
