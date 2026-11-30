"""Authenticated pilot access to live product discovery only."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.dependencies import CurrentUserDep
from app.api.rate_limit import limiter
from app.core.config import settings
from app.models.sourcing_schemas import DetailIn, DetailOut, SearchIn, SearchOut, SourcingStatus
from app.services import hiobuy

router = APIRouter(prefix="/sourcing", tags=["sourcing"])


def _pilot_enabled(user_id: int) -> bool:
    return settings.HIOBUY_ENABLED and user_id in settings.HIOBUY_PILOT_USER_IDS


def require_sourcing_access(user_id: CurrentUserDep) -> int:
    if not _pilot_enabled(user_id):
        raise HTTPException(403, "Live sourcing is not enabled for your account.")
    if not hiobuy.configured():
        raise HTTPException(503, "Live sourcing is not configured. Contact SuoOps support.")
    return user_id


PilotUser = Annotated[int, Depends(require_sourcing_access)]


@router.get("/status", response_model=SourcingStatus)
def sourcing_status(user_id: CurrentUserDep) -> SourcingStatus:
    available = _pilot_enabled(user_id) and hiobuy.configured()
    return SourcingStatus(
        available=available,
        message="Live product discovery is ready. Marketplace authorization is checked on each lookup."
        if available
        else "Live sourcing is not enabled or configured for your account. Contact the pilot administrator.",
    )


@router.post("/products/search", response_model=SearchOut)
@limiter.limit("10/minute")
def search_products(request: Request, query: SearchIn, user_id: PilotUser) -> SearchOut:
    return hiobuy.search_products(query)


@router.post("/products/detail", response_model=DetailOut)
@limiter.limit("20/minute")
def product_detail(request: Request, query: DetailIn, user_id: PilotUser) -> DetailOut:
    return hiobuy.product_detail(query)
