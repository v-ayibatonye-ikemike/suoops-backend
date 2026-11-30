"""Live, read-only product access. No order, payment or warehouse operations."""

import logging
import re
from typing import TypeVar

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ValidationError

from app.core.config import settings
from app.models.sourcing_schemas import DetailIn, DetailOut, SearchIn, SearchOut

logger = logging.getLogger(__name__)
ResponseModel = TypeVar("ResponseModel", bound=BaseModel)
_PRODUCT_PATHS = frozenset({"/v1/products/search", "/v1/products/detail"})


def configured() -> bool:
    key = settings.HIOBUY_API_KEY
    return bool(key and key.get_secret_value().startswith("hio_live_"))


def _client() -> httpx.Client:
    key = settings.HIOBUY_API_KEY
    if not configured() or key is None:
        raise HTTPException(503, "Live sourcing is not configured. Contact SuoOps support.")
    return httpx.Client(
        base_url="https://api.hiobuy.com",
        headers={"Authorization": f"Bearer {key.get_secret_value()}"},
        timeout=httpx.Timeout(25.0, connect=5.0),
        follow_redirects=False,
    )


def _post(path: str, payload: dict[str, object], model: type[ResponseModel]) -> ResponseModel:
    if path not in _PRODUCT_PATHS:
        raise ValueError("Only product search and detail are supported")
    try:
        with _client() as client:
            response = client.post(path, json={**payload, "language": "en", "response_format": "standard"})
    except httpx.TimeoutException:
        logger.warning("HioBuy product request timed out: %s", path)
        raise HTTPException(504, "Product lookup timed out. Please try again.")
    except httpx.RequestError:
        logger.warning("HioBuy product connection failed: %s", path)
        raise HTTPException(502, "Could not reach the sourcing provider. Please try again.")

    if not response.is_success:
        logger.warning("HioBuy product request rejected: path=%s status=%s", path, response.status_code)
        if response.status_code in {401, 403}:
            raise HTTPException(
                503,
                "Live marketplace access is not authorized. Ask the pilot administrator to check "
                "the HioBuy key permissions and marketplace authorization.",
            )
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "")
            headers = {"Retry-After": retry_after} if re.fullmatch(r"[0-9]{1,6}", retry_after) else None
            raise HTTPException(
                429, "HioBuy's request limit or trial quota has been reached. Try later or check the portal.", headers
            )
        if response.status_code == 404:
            raise HTTPException(404, "This product could not be found. Search again for a current listing.")
        if response.status_code == 422:
            raise HTTPException(422, "The marketplace could not provide this product or search. Try another listing.")
        raise HTTPException(502, "The sourcing provider could not complete this lookup. Please try again.")

    try:
        return model.model_validate_json(response.content)
    except ValidationError:
        logger.error("HioBuy returned an invalid product response: %s", path)
        raise HTTPException(502, "The sourcing provider returned an unexpected response. Contact SuoOps support.")


def search_products(query: SearchIn) -> SearchOut:
    return _post("/v1/products/search", query.model_dump(), SearchOut)


def product_detail(query: DetailIn) -> DetailOut:
    return _post("/v1/products/detail", query.model_dump(), DetailOut)
