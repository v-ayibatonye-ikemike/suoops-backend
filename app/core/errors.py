import logging
import uuid

from fastapi import Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from app.core.exceptions import SuoOpsException
from app.core.security import TokenValidationError, decode_token

logger = logging.getLogger("app.errors")
OPERATIONAL_PREFIXES = ("/public", "/auth", "/webhooks", "/admin", "/health", "/metrics", "/support/admin")


def _capture(request: Request, correlation_id: str) -> str | None:
    # Only verified dashboard identities qualify. Never auto-ticket public
    # traffic, webhooks, auth failures or the reporter itself.
    path = request.url.path
    if path.startswith(("/support", *OPERATIONAL_PREFIXES)):
        return None
    authorization = request.headers.get("authorization", "")
    if not authorization.lower().startswith("bearer "):
        return None
    try:
        from app.services.support_incidents import capture_incident

        payload = decode_token(authorization.split(" ", 1)[1])
        user_id = int(payload["sub"])
    except (TokenValidationError, KeyError, TypeError, ValueError):
        logger.debug("Skipping automatic support capture without a valid customer identity")
        return None
    # Do not store request paths: resource IDs and customer slugs can be private.
    return capture_incident(
        user_id=user_id, source="api_error", location=f"/dashboard/{path.strip('/').split('/')[0]}",
        correlation_id=correlation_id,
    )


def register_error_handlers(app):
    async def server_error(request: Request, correlation_id: str | None = None, status_code: int = 500):
        correlation_id = correlation_id or uuid.uuid4().hex
        reference = await run_in_threadpool(_capture, request, correlation_id)
        return JSONResponse(status_code=status_code, content={
            "detail": "Something went wrong. Check the result before retrying; no payment is confirmed here.",
            "cid": correlation_id, "support_reference": reference,
            "support_url": "/dashboard/support",
            "reporting_status": "recorded" if reference else "unavailable",
        })

    @app.exception_handler(SuoOpsException)
    async def application_error(request: Request, exc: SuoOpsException):
        if exc.status_code < 500 or request.url.path.startswith(OPERATIONAL_PREFIXES):
            return JSONResponse(status_code=exc.status_code, content=exc.to_dict())
        correlation_id = uuid.uuid4().hex
        logger.error("Application server failure cid=%s code=%s", correlation_id, exc.code)
        return await server_error(request, correlation_id, status_code=exc.status_code)

    from app.services.otp_service import OTPRateLimitError

    @app.exception_handler(OTPRateLimitError)
    async def otp_rate_limited(request: Request, exc: OTPRateLimitError):
        return JSONResponse(status_code=429, content={"detail": str(exc)})

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        # Preserve deliberate public checkout/operational error contracts.
        # They are not signed-in dashboard incidents and must not open tickets.
        if exc.status_code < 500 or request.url.path.startswith(OPERATIONAL_PREFIXES):
            return await http_exception_handler(request, exc)
        correlation_id = uuid.uuid4().hex
        logger.error("Server HTTP failure cid=%s status=%s", correlation_id, exc.status_code)
        return await server_error(request, correlation_id, status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def unhandled_exception(request: Request, exc: Exception):  # noqa: BLE001
        correlation_id = uuid.uuid4().hex
        logger.exception(
            "Unhandled error cid=%s route=%s method=%s",
            correlation_id, getattr(request.scope.get("route"), "path", "unknown"), request.method,
        )
        return await server_error(request, correlation_id)

    return app
