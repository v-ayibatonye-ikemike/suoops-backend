import hmac

from fastapi import APIRouter, Header, HTTPException, Response

from app.core.config import settings

try:  # pragma: no cover
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

    _PROM_AVAILABLE = True
except Exception:  # noqa: BLE001
    _PROM_AVAILABLE = False

router = APIRouter()


def _authorize_metrics(authorization: str | None) -> None:
    token = settings.METRICS_TOKEN
    if not token:
        # No token configured: open in dev/test, hidden in production.
        if settings.ENV.lower() == "prod":
            raise HTTPException(status_code=404, detail="Not Found")
        return
    supplied = ""
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization.split(" ", 1)[1].strip()
    if not hmac.compare_digest(supplied.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"})


@router.get("/metrics")
def metrics_endpoint(authorization: str | None = Header(None)) -> Response:
    """
    Prometheus metrics endpoint.

    Requires ``Authorization: Bearer <METRICS_TOKEN>`` when ``METRICS_TOKEN`` is
    set. In production without a token the endpoint is not exposed (404).
    """
    _authorize_metrics(authorization)
    if not _PROM_AVAILABLE:
        return Response("prometheus client not installed", media_type="text/plain", status_code=503)
    # Native counters are incremented at event points; just expose registry.
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
