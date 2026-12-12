"""Read-only readiness checks; never create a billable identity session."""

from app.services.payment_activation import refresh_live_identity_readiness
from app.workers.celery_app import celery_app


@celery_app.task(
    name="payments.refresh_identity_readiness", ignore_result=True,
    soft_time_limit=40, time_limit=50, expires=55,
)
def refresh_identity_readiness() -> dict[str, bool]:
    return {"ready": refresh_live_identity_readiness()}
