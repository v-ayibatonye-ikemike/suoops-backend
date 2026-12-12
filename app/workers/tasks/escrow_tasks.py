"""Escrow release worker.

Periodically pays out storefront-order holds whose buyer-protection window has
elapsed with no dispute — Transferring the seller their share (gross − 3%). Each
release is idempotent (deterministic Paystack reference), and a failed release
simply stays 'held' and retries on the next run.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from celery import Task
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from app.db.session import session_scope
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="escrow.book_courier", ignore_result=True, acks_late=True, reject_on_worker_lost=True)
def book_courier(escrow_id: int, invoice_id: str) -> None:
    from app.api.routes_storefront import _book_courier_pickup

    _book_courier_pickup(escrow_id, invoice_id)


def enqueue_courier_booking(escrow_id: int, invoice_id: str) -> bool:
    try:
        book_courier.delay(escrow_id, invoice_id)
    except (OperationalError, RedisError, OSError):
        logger.exception("Courier queue unavailable for %s; persisted request awaits recovery", invoice_id)
        return False
    return True


@celery_app.task(name="escrow.recover_courier_bookings", ignore_result=True)
def recover_courier_bookings() -> dict[str, int]:
    """Recover unclaimed requests, never repeat a potentially submitted booking."""
    from app.models.models import Invoice, StorefrontOrderEscrow

    now = dt.datetime.now(dt.timezone.utc)
    with session_scope() as db:
        unknown = db.query(StorefrontOrderEscrow).filter(
            StorefrontOrderEscrow.delivery_status == "booking_in_progress",
            StorefrontOrderEscrow.delivery_status_at < now - dt.timedelta(minutes=10),
            StorefrontOrderEscrow.shipbubble_order_id.is_(None),
        ).update(
            {"delivery_status": "booking_unknown", "delivery_status_at": now},
            synchronize_session=False,
        )
        db.commit()
        if unknown:
            logger.error("%s interrupted courier bookings require reconciliation", unknown)
        pending = (
            db.query(StorefrontOrderEscrow.id, Invoice.invoice_id)
            .join(Invoice, Invoice.id == StorefrontOrderEscrow.invoice_id)
            .filter(
                StorefrontOrderEscrow.status == "held",
                StorefrontOrderEscrow.held_for_review.is_(False),
                StorefrontOrderEscrow.confirmed_at.is_(None),
                StorefrontOrderEscrow.requires_delivery.is_(True),
                StorefrontOrderEscrow.dispatch_proof_url.isnot(None),
                StorefrontOrderEscrow.delivery_status == "booking_pending",
                StorefrontOrderEscrow.delivery_status_at < now - dt.timedelta(minutes=1),
                StorefrontOrderEscrow.shipbubble_order_id.is_(None),
            )
            .order_by(StorefrontOrderEscrow.delivery_status_at)
            .limit(100)
            .all()
        )
    queued = sum(enqueue_courier_booking(escrow_id, invoice_id) for escrow_id, invoice_id in pending)
    return {"queued": queued, "queue_failed": len(pending) - queued, "unknown": unknown}


@celery_app.task(
    bind=True,
    name="escrow.release_due_orders",
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=2,
)
def release_due_escrow_orders(self: Task) -> dict[str, Any]:
    """Release all 'held' escrow orders whose window has elapsed."""
    from sqlalchemy import and_, or_

    from app.core.config import settings
    from app.models.models import StorefrontOrderEscrow, User
    from app.services.escrow_service import release_escrow

    released = failed = 0
    with session_scope() as db:
        now = dt.datetime.now(dt.timezone.utc)
        due = (
            db.query(StorefrontOrderEscrow)
            .join(User, StorefrontOrderEscrow.seller_id == User.id)
            .filter(
                StorefrontOrderEscrow.status == "held",
                # Never auto-release collusion/anomaly-flagged orders.
                StorefrontOrderEscrow.held_for_review.is_(False),
                # Skip sellers whose payouts are frozen (post bank-change cooldown).
                (User.payout_frozen_until.is_(None)) | (User.payout_frozen_until <= now),
                # Delivery-aware: a selected courier order must be DELIVERED (or
                # explicitly cleared) before payout — never pay for goods still in
                # transit just because the payment-time window elapsed.
                or_(
                    and_(
                        StorefrontOrderEscrow.shipbubble_order_id.is_(None),
                        StorefrontOrderEscrow.delivery_courier_id.is_(None),
                        StorefrontOrderEscrow.delivery_courier.is_(None),
                    ),
                    StorefrontOrderEscrow.courier_delivered_at.isnot(None),
                    StorefrontOrderEscrow.confirmed_at.isnot(None),
                    StorefrontOrderEscrow.release_approved_at.isnot(None),
                ),
                or_(
                    # Cleared (protection window elapsed OR buyer confirmed early)
                    # AND settled (T+1 cadence) → pay the seller out. The settle_at
                    # gate keeps payouts on a next-morning settlement, never same
                    # day, funded by settled collections rather than float.
                    and_(
                        or_(
                            and_(
                                StorefrontOrderEscrow.release_due_at.isnot(None),
                                StorefrontOrderEscrow.release_due_at <= now,
                            ),
                            StorefrontOrderEscrow.confirmed_at.isnot(None),
                            StorefrontOrderEscrow.release_approved_at.isnot(None),
                        ),
                        or_(
                            StorefrontOrderEscrow.settle_at.is_(None),  # legacy rows
                            StorefrontOrderEscrow.settle_at <= now,
                        ),
                    ),
                    # OR a payout was already initiated (e.g. an admin release) and
                    # is in flight — reconcile/confirm it now, don't wait.
                    StorefrontOrderEscrow.transfer_reference.isnot(None),
                ),
            )
            .limit(200)
            .all()
        )
        if settings.ESCROW_BATCH_PAYOUTS:
            # Consolidate each seller's due orders into ONE payout per rail — the
            # seller sees a single credit and we pay one transfer fee. Orders must
            # share a rail (funds sit in the collecting provider's balance), so we
            # group by (seller, payout rail) before releasing.
            from app.services.escrow_service import payout_rail_for, release_seller_batch

            groups: dict[tuple[int, str], list[StorefrontOrderEscrow]] = {}
            for escrow in due:
                try:
                    rail = payout_rail_for(db, escrow)
                except Exception:
                    failed += 1
                    logger.exception("Could not determine payout rail for escrow %s", escrow.id)
                    continue
                groups.setdefault((escrow.seller_id, rail), []).append(escrow)
            for (seller_id, rail), group in groups.items():
                try:
                    released += release_seller_batch(db, group, provider_name=rail, reason="window elapsed")
                except Exception as exc:  # noqa: BLE001 — keep going; retry next run
                    failed += len(group)
                    db.rollback()
                    logger.warning("Escrow batch release failed for seller %s: %s", seller_id, exc)
        else:
            for escrow in due:
                try:
                    if release_escrow(db, escrow, reason="window elapsed"):
                        released += 1
                except Exception as exc:  # noqa: BLE001 — keep going; retry next run
                    failed += 1
                    db.rollback()
                    logger.warning("Escrow release failed for %s: %s", escrow.id, exc)

        # Courier orders that never reported delivery within the SLA (their
        # release_due_at cap) → flag for admin review (lost parcel / courier
        # failure) instead of leaving them held forever or paying the seller.
        stuck = (
            db.query(StorefrontOrderEscrow)
            .filter(
                StorefrontOrderEscrow.status == "held",
                StorefrontOrderEscrow.held_for_review.is_(False),
                or_(
                    StorefrontOrderEscrow.shipbubble_order_id.isnot(None),
                    StorefrontOrderEscrow.delivery_courier_id.isnot(None),
                    StorefrontOrderEscrow.delivery_courier.isnot(None),
                ),
                StorefrontOrderEscrow.courier_delivered_at.is_(None),
                StorefrontOrderEscrow.confirmed_at.is_(None),
                StorefrontOrderEscrow.release_approved_at.is_(None),
                StorefrontOrderEscrow.release_due_at.isnot(None),
                StorefrontOrderEscrow.release_due_at <= now,
            )
            .limit(200)
            .all()
        )
        for e in stuck:
            e.held_for_review = True
            e.review_reason = (
                "courier not delivered within SLA" if e.shipbubble_order_id else "courier booking not confirmed"
            )
        if stuck:
            db.commit()
            logger.warning("Flagged %d undelivered courier orders for review", len(stuck))

    result = {"checked": released + failed, "released": released, "failed": failed}
    logger.info("Escrow release run: %s", result)
    return result


@celery_app.task(
    bind=True,
    name="escrow.cancel_stale_pending",
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=2,
)
def cancel_stale_pending_orders(self: Task) -> dict[str, Any]:
    """Cancel abandoned unpaid storefront orders.

    A 'pending' escrow means the buyer never paid (payment confirmation flips it
    to 'held'). Such rows cost the seller nothing, but left around they clutter
    order/admin views — so we cancel ones older than the configured TTL.
    """
    from app.core.config import settings
    from app.models.models import Invoice, StorefrontOrderEscrow

    canceled = 0
    with session_scope() as db:
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=settings.ESCROW_PENDING_ORDER_TTL_HOURS)
        rows = (
            db.query(StorefrontOrderEscrow)
            .join(Invoice, StorefrontOrderEscrow.invoice_id == Invoice.id)
            .filter(
                StorefrontOrderEscrow.status == "pending",
                StorefrontOrderEscrow.created_at < cutoff,
                Invoice.channel == "storefront",
                Invoice.status != "paid",
            )
            .limit(500)
            .populate_existing()
            .with_for_update(of=StorefrontOrderEscrow)
            .all()
        )
        for e in rows:
            e.status = "canceled"
            canceled += 1
        if canceled:
            db.commit()
    logger.info("Stale pending escrow cleanup: canceled %d", canceled)
    return {"canceled": canceled}
