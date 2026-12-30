"""Production board: every active order, merchant delivery and group order on one board.

Cards are grouped by when they are due (Lagos days) and by stage:

    todo → in_progress → ready → done

An order's stage is its fulfilment status, so moving a card forward is the same
update the business already makes on its orders page (the buyer is told). Moving
back is a quiet correction. A delivery order has no separate "ready" step in its
lifecycle (the rider takes it from "being prepared" to "out for delivery"), so
"ready" on the board is stored on the card. Group orders keep their stage and
due date on the card. The morning digest is sent at most once per business per
Lagos day.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.models.group_order_models import GroupOrder
from app.models.models import Invoice, StorefrontRequest, User, utcnow
from app.models.ops_models import BoardCard, DeliveryCash, OpsSettings
from app.services import storefront_orders as orders

logger = logging.getLogger(__name__)

LAGOS = ZoneInfo("Africa/Lagos")
STAGES = ("todo", "in_progress", "ready", "done")
BUCKETS = ("overdue", "today", "tomorrow", "this_week", "later", "no_date")
DEFAULT_AT_RISK_DAYS = 2
MAX_AT_RISK_DAYS = 14
# Finished cards stay visible for a short while so a mistaken move is easy to undo.
DONE_VISIBLE_FOR = dt.timedelta(days=3)
# Requests nobody invoiced for this long are left to the orders inbox.
PENDING_VISIBLE_FOR = dt.timedelta(days=30)
STAGE_OF_STATUS = {None: "todo", "preparing": "in_progress", "ready": "ready", "out_for_delivery": "ready",
                   "completed": "done"}


class BoardError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ── Pure helpers ──────────────────────────────────────────────────────────────


def lagos_today(now: dt.datetime | None = None) -> dt.date:
    return (now or utcnow()).astimezone(LAGOS).date()


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def days_left(due: dt.datetime | None, today: dt.date) -> int | None:
    if due is None:
        return None
    return (_aware(due).astimezone(LAGOS).date() - today).days


def due_bucket(days: int | None, stage: str) -> str:
    """Which due-date group a card is in. Finished work is never overdue."""
    if days is None:
        return "no_date"
    if days < 0:
        return "later" if stage == "done" else "overdue"
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if days <= 6:
        return "this_week"
    return "later"


def is_at_risk(days: int | None, stage: str, threshold: int) -> bool:
    """Due within ``threshold`` days (today included) and nobody has started it."""
    return days is not None and stage == "todo" and 0 <= days <= threshold


def order_stage(row: StorefrontRequest, card: BoardCard | None) -> str:
    stage = STAGE_OF_STATUS.get(row.fulfilment_status, "todo")
    if stage == "in_progress" and card is not None and card.stage == "ready" and row.fulfilment_method == "delivery":
        return "ready"
    return stage


def payment_state(row: StorefrontRequest, invoice: Invoice | None) -> str:
    """paid | deposit_paid | part_paid | unpaid | not_invoiced | merchant."""
    if orders.is_merchant_job(row):
        return "merchant"
    if row.status != "invoiced" or invoice is None:
        return "not_invoiced"
    if orders.fully_paid(row, invoice):
        return "paid"
    if row.deposit_amount is not None and invoice.status == "paid":
        return "deposit_paid"
    if any(inv is not None and (inv.amount_paid or 0) > 0 for inv in (invoice, orders.balance_invoice(row))):
        return "part_paid"
    return "unpaid"


def order_moves(row: StorefrontRequest, invoice: Invoice | None, stage: str) -> list[str]:
    """Stages this card can move to from the board."""
    if row.status != "invoiced" or stage == "done":
        return []
    targets = {STAGE_OF_STATUS[status] for status in orders.next_statuses(row, invoice)}
    targets |= set(STAGES[: STAGES.index(stage)])
    return [s for s in STAGES if s in targets and s != stage]


# ── Settings ──────────────────────────────────────────────────────────────────


def get_settings(db: Session, owner_id: int) -> OpsSettings:
    """The business's settings (an unsaved default when it has none yet)."""
    row = db.get(OpsSettings, owner_id)
    return row or OpsSettings(
        user_id=owner_id, at_risk_days=DEFAULT_AT_RISK_DAYS, digest_enabled=True, delivery_code_default=False,
    )


def ensure_settings(db: Session, owner_id: int) -> OpsSettings:
    row = db.get(OpsSettings, owner_id)
    if row is not None:
        return row
    try:
        with db.begin_nested():
            row = OpsSettings(user_id=owner_id)
            db.add(row)
    except IntegrityError:
        row = db.get(OpsSettings, owner_id)
    return row


def settings_out(row: OpsSettings) -> dict:
    return {
        "at_risk_days": row.at_risk_days if row.at_risk_days is not None else DEFAULT_AT_RISK_DAYS,
        "digest_enabled": True if row.digest_enabled is None else bool(row.digest_enabled),
        "delivery_code_default": bool(row.delivery_code_default),
    }


# ── Team ──────────────────────────────────────────────────────────────────────


def team_people(db: Session, owner_id: int) -> list[dict]:
    """The owner and the members of the owner's team, who can be put on a job."""
    from app.models.team_models import Team, TeamMember

    owner = db.get(User, owner_id)
    people = [{"id": owner_id, "name": _person_name(owner), "role": "owner"}] if owner else []
    team = db.scalar(select(Team).where(Team.admin_user_id == owner_id))
    if team is not None:
        rows = (
            db.query(User, TeamMember.role)
            .join(TeamMember, TeamMember.user_id == User.id)
            .filter(TeamMember.team_id == team.id)
            .order_by(User.name)
            .all()
        )
        people += [
            {"id": user.id, "name": _person_name(user), "role": getattr(role, "value", str(role))}
            for user, role in rows if user.id != owner_id
        ]
    return people


def _person_name(user: User | None) -> str:
    if user is None:
        return "Someone"
    return (user.name or user.email or "Team member").split("@")[0][:60]


# ── Board ─────────────────────────────────────────────────────────────────────


@dataclass
class Assignee:
    filter: str | None  # None (everyone), "me", "unassigned" or a user id as text
    current_user_id: int

    def match(self, assignee_id: int | None) -> bool:
        if self.filter in (None, "", "all"):
            return True
        if self.filter == "unassigned":
            return assignee_id is None
        target = self.current_user_id if self.filter == "me" else _int(self.filter)
        return assignee_id is not None and assignee_id == target


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _cards(db: Session, owner_id: int) -> dict[tuple[str, int], BoardCard]:
    return {(card.kind, card.ref_id): card for card in db.query(BoardCard).filter_by(user_id=owner_id)}


def _stay_request_ids(db: Session, owner_id: int) -> set[int]:
    from app.models.stay_models import StayBooking

    rows = db.query(StayBooking.request_id).filter(
        StayBooking.user_id == owner_id, StayBooking.request_id.isnot(None),
    )
    return {request_id for (request_id,) in rows}


def board_orders(db: Session, owner_id: int, now: dt.datetime) -> list[StorefrontRequest]:
    req = StorefrontRequest
    rows = (
        db.query(req)
        .filter(
            req.user_id == owner_id,
            or_(
                and_(req.status == "invoiced", or_(
                    req.fulfilment_status.is_(None), req.fulfilment_status != "completed",
                    req.fulfilment_updated_at >= now - DONE_VISIBLE_FOR,
                )),
                and_(req.status == "pending", req.created_at >= now - PENDING_VISIBLE_FOR),
            ),
            req.fulfilment_status.is_distinct_from("cancelled"),  # cancelled / no-show bookings
        )
        .order_by(req.needed_by.is_(None), req.needed_by, req.id)
        .limit(500)
        .all()
    )
    stays = _stay_request_ids(db, owner_id)
    kept = []
    for row in rows:
        if row.id in stays:
            continue
        if row.status == "invoiced" and not orders.is_merchant_job(row):
            if row.invoice is None or row.invoice.status == "cancelled":
                continue
        kept.append(row)
    return kept


def _lines_summary(lines: Iterable[dict]) -> str:
    parts = [f"{line.get('quantity', 1)} × {line.get('description', '')}" for line in lines or []]
    text = ", ".join(parts)
    return text if len(text) <= 120 else text[:117] + "…"


def build_board(
    db: Session, owner_id: int, current_user_id: int, *, assignee: str | None = None, now: dt.datetime | None = None,
) -> dict:
    from app.services import group_orders

    now = now or utcnow()
    today = lagos_today(now)
    prefs = settings_out(get_settings(db, owner_id))
    threshold = prefs["at_risk_days"]
    cards = _cards(db, owner_id)
    people = {person["id"]: person for person in team_people(db, owner_id)}
    who = Assignee(assignee, current_user_id)
    rows = board_orders(db, owner_id, now)
    cash = {
        c.request_id: c for c in db.query(DeliveryCash).filter(
            DeliveryCash.user_id == owner_id, DeliveryCash.request_id.in_([r.id for r in rows] or [0]),
        )
    }
    keys = {k for c in cash.values() for k in (c.fee_invoice_key, c.cod_invoice_key) if k}
    billed = {
        key for key, status in db.query(Invoice.source_message_key, Invoice.status).filter(
            Invoice.issuer_id == owner_id, Invoice.source_message_key.in_(keys),
        ) if status != "cancelled"
    } if keys else set()
    items: list[dict] = []
    for row in rows:
        card = cards.get(("order", row.id))
        assignee_id = card.assignee_user_id if card else None
        if not who.match(assignee_id):
            continue
        invoice = row.invoice if row.status == "invoiced" else None
        stage = order_stage(row, card)
        days = days_left(row.needed_by, today)
        delivery_cash = cash.get(row.id)
        merchant_id = delivery_cash.merchant_id if delivery_cash else None
        # Every sale goes through a SuoOps invoice: an order request still needs one, and a
        # merchant job can't be dispatched until its fee is on the merchant's invoice.
        invoice_needed = None
        blocked = "Send the invoice first." if row.status == "pending" else None
        if row.status == "pending":
            invoice_needed = "order"
        elif orders.is_merchant_job(row) and merchant_id:
            if delivery_cash.fee_invoice_key not in billed:
                invoice_needed = "merchant_fee"
                blocked = "Invoice merchant before dispatch."
            elif delivery_cash.cod_amount is not None and delivery_cash.cod_invoice_key not in billed:
                blocked = "Send the receiver their invoice for the cash first."
        items.append({
            "key": f"order:{row.id}", "kind": "order", "id": row.id,
            "title": row.customer_name or f"Order #{row.id}",
            "summary": _lines_summary(row.lines),
            "amount": str(row.order_total or row.amount),
            "source": row.source or "store",
            "fulfilment_method": row.fulfilment_method,
            "status_label": orders.label(orders.stage(row, invoice), row.fulfilment_method),
            "due_at": _iso(row.needed_by), "days_left": days, "due_bucket": due_bucket(days, stage),
            "stage": stage, "at_risk": is_at_risk(days, stage, threshold),
            "overdue": days is not None and days < 0 and stage != "done",
            "payment": payment_state(row, invoice),
            "cod": bool(delivery_cash and delivery_cash.cod_amount is not None),
            "moves": order_moves(row, invoice, stage),
            "blocked_reason": blocked if stage != "done" or row.status == "pending" else None,
            "invoice_needed": invoice_needed, "merchant_id": merchant_id,
            "assignee": people.get(assignee_id) if assignee_id else None,
            "members": None,
        })
    groups = (
        db.query(GroupOrder)
        .filter(GroupOrder.user_id == owner_id)
        .order_by(GroupOrder.id.desc())
        .limit(100)
        .all()
    )
    for group in groups:
        card = cards.get(("group", group.id))
        stage = (card.stage if card and card.stage in STAGES else "todo")
        if stage == "done" and card is not None and _aware(card.updated_at) < now - DONE_VISIBLE_FOR:
            continue
        stats = {"joined": 0, "paid": 0, "quantity": 0}
        members = []
        for member in group.members:
            status = group_orders.member_status(member)
            if status in ("removed", "cancelled"):
                continue
            stats["joined"] += 1
            stats["quantity"] += member.quantity
            stats["paid"] += status == "paid"
            members.append({
                "name": member.name, "option": member.option or None, "quantity": member.quantity, "status": status,
            })
        if not stats["joined"] and group.status != "open":
            continue
        assignee_id = card.assignee_user_id if card else None
        if not who.match(assignee_id):
            continue
        due = card.due_at if card and card.due_at else group.deadline
        days = days_left(due, today)
        items.append({
            "key": f"group:{group.id}", "kind": "group", "id": group.id, "title": group.title,
            "summary": f"{stats['quantity']} ordered by {stats['joined']} people",
            "amount": None, "source": "group", "fulfilment_method": None,
            "status_label": "Open for orders" if group.status == "open" else "Closed",
            "due_at": _iso(due), "days_left": days, "due_bucket": due_bucket(days, stage),
            "stage": stage, "at_risk": is_at_risk(days, stage, threshold),
            "overdue": days is not None and days < 0 and stage != "done",
            "payment": "paid" if stats["joined"] and stats["paid"] == stats["joined"] else (
                "part_paid" if stats["paid"] else "unpaid"),
            "cod": False,
            "moves": [s for s in STAGES if s != stage],
            "blocked_reason": None, "invoice_needed": None, "merchant_id": None,
            "assignee": people.get(assignee_id) if assignee_id else None,
            "members": {**stats, "list": members[:200]},
        })
    items.sort(key=lambda item: (
        BUCKETS.index(item["due_bucket"]), item["days_left"] if item["days_left"] is not None else 9999, item["key"],
    ))
    counts = {bucket: 0 for bucket in BUCKETS}
    for item in items:
        counts[item["due_bucket"]] += 1
    return {
        "today": today.isoformat(), "settings": prefs, "items": items, "counts": counts,
        "at_risk": sum(item["at_risk"] for item in items), "people": list(people.values()),
    }


def _iso(value: dt.datetime | None) -> str | None:
    return _aware(value).isoformat() if value else None


def _card(db: Session, owner_id: int, kind: str, ref_id: int) -> BoardCard:
    card = db.query(BoardCard).filter_by(user_id=owner_id, kind=kind, ref_id=ref_id).with_for_update().one_or_none()
    if card is None:
        card = BoardCard(user_id=owner_id, kind=kind, ref_id=ref_id)
        db.add(card)
    return card


def _owned_order(db: Session, owner_id: int, ref_id: int) -> StorefrontRequest:
    row = db.query(StorefrontRequest).filter_by(id=ref_id, user_id=owner_id).with_for_update().one_or_none()
    if row is None or row.status not in ("pending", "invoiced"):
        raise BoardError(404, "Order not found.")
    return row


def _owned_group(db: Session, owner_id: int, ref_id: int) -> GroupOrder:
    group = db.query(GroupOrder).filter_by(id=ref_id, user_id=owner_id).one_or_none()
    if group is None:
        raise BoardError(404, "Group order not found.")
    return group


def move(db: Session, owner_id: int, kind: str, ref_id: int, target: str, background_tasks) -> dict:
    """Move a card. Forward moves on orders go through the normal order update."""
    from app.services import order_ops

    if target not in STAGES:
        raise BoardError(422, "Unknown stage.")
    if kind == "group":
        _owned_group(db, owner_id, ref_id)
        card = _card(db, owner_id, "group", ref_id)
        card.stage = target
        card.updated_at = utcnow()
        db.commit()
        return {"stage": target}
    if kind != "order":
        raise BoardError(404, "Not found.")
    row = _owned_order(db, owner_id, ref_id)
    if row.status == "pending":
        raise BoardError(409, "Send the invoice first.")
    invoice = row.invoice
    card = db.query(BoardCard).filter_by(user_id=owner_id, kind="order", ref_id=row.id).one_or_none()
    current = order_stage(row, card)
    if target == current:
        return {"stage": current}
    if target not in order_moves(row, invoice, current):
        raise BoardError(409, "This order can't move to that step. Refresh the board.")
    forward = STAGES.index(target) > STAGES.index(current)
    if target == "done":
        from app.services.cod import dispatch_block

        blocked = dispatch_block(db, row)
        if blocked:
            raise BoardError(409, blocked)
        cash = db.query(DeliveryCash).filter_by(request_id=row.id).one_or_none()
        if cash is not None and cash.cod_amount is not None and cash.collected_at is None:
            raise BoardError(409, "The rider hasn't confirmed the cash yet. Remove cash on delivery if it was paid "
                                  "another way.")
        order_ops.advance(db, row, invoice, "completed", background_tasks)
    elif target == "ready" and row.fulfilment_method == "delivery":
        # Packed and waiting for the rider; "out for delivery" stays the rider's (or seller's) step.
        if row.fulfilment_status is None:
            order_ops.advance(db, row, invoice, "preparing", background_tasks)
        _card(db, owner_id, "order", row.id).stage = "ready"
    elif forward:
        status = {"in_progress": "preparing", "ready": "ready"}[target]
        order_ops.advance(db, row, invoice, status, background_tasks)
        if card is not None:
            card.stage = None
    else:
        row.fulfilment_status = {"todo": None, "in_progress": "preparing"}[target]
        row.fulfilment_updated_at = utcnow()
        order_ops.clear_location(row)
        if card is not None:
            card.stage = None
    db.commit()
    db.refresh(row)
    return {"stage": order_stage(row, db.query(BoardCard).filter_by(user_id=owner_id, kind="order",
                                                                     ref_id=row.id).one_or_none())}


def assign(db: Session, owner_id: int, kind: str, ref_id: int, assignee_id: int | None) -> dict:
    if kind == "group":
        _owned_group(db, owner_id, ref_id)
    elif kind == "order":
        _owned_order(db, owner_id, ref_id)
    else:
        raise BoardError(404, "Not found.")
    people = {person["id"]: person for person in team_people(db, owner_id)}
    if assignee_id is not None and assignee_id not in people:
        raise BoardError(422, "Choose someone on your team.")
    card = _card(db, owner_id, kind, ref_id)
    card.assignee_user_id = assignee_id
    card.updated_at = utcnow()
    db.commit()
    return {"assignee": people.get(assignee_id) if assignee_id else None}


def set_group_due(db: Session, owner_id: int, ref_id: int, due_at: dt.datetime | None) -> dict:
    _owned_group(db, owner_id, ref_id)
    card = _card(db, owner_id, "group", ref_id)
    card.due_at = due_at.astimezone(dt.UTC) if due_at else None
    card.updated_at = utcnow()
    db.commit()
    return {"due_at": _iso(card.due_at)}


# ── Morning digest ────────────────────────────────────────────────────────────


def claim_day(db: Session, owner_id: int, column: str, today: dt.date, *, require_digest: bool = False) -> bool:
    """Atomically mark today's message as sent; False when it already was (or is switched off)."""
    ensure_settings(db, owner_id)
    db.flush()
    field = getattr(OpsSettings, column)
    conditions = [OpsSettings.user_id == owner_id, or_(field.is_(None), field < today)]
    if require_digest:
        conditions.append(OpsSettings.digest_enabled.is_(True))
    result = db.execute(update(OpsSettings).where(*conditions).values({column: today}))
    db.commit()
    return result.rowcount == 1


def digest_candidates(db: Session, now: dt.datetime) -> list[int]:
    """Businesses with something overdue or due today (orders or group orders)."""
    today = lagos_today(now)
    end_of_today = dt.datetime.combine(today + dt.timedelta(days=1), dt.time(), LAGOS).astimezone(dt.UTC)
    req = StorefrontRequest
    order_owners = db.query(req.user_id).filter(
        req.needed_by.isnot(None), req.needed_by < end_of_today, req.needed_by >= now - dt.timedelta(days=14),
        or_(req.status == "invoiced", req.status == "pending"),
        or_(req.fulfilment_status.is_(None), req.fulfilment_status.notin_(("completed", "cancelled"))),
    ).distinct()
    group_owners = db.query(GroupOrder.user_id).filter(
        GroupOrder.deadline.isnot(None), GroupOrder.deadline < end_of_today,
        GroupOrder.deadline >= now - dt.timedelta(days=14),
    ).distinct()
    card_owners = db.query(BoardCard.user_id).filter(
        BoardCard.due_at.isnot(None), BoardCard.due_at < end_of_today, BoardCard.stage.is_distinct_from("done"),
    ).distinct()
    return sorted({uid for (uid,) in order_owners} | {uid for (uid,) in group_owners} | {uid for (uid,) in card_owners})


def digest_message(board: dict, store: str, *, for_name: str | None = None) -> str | None:
    overdue = [item for item in board["items"] if item["due_bucket"] == "overdue"]
    today = [item for item in board["items"] if item["due_bucket"] == "today" and item["stage"] != "done"]
    if not overdue and not today:
        return None
    lines = [f"Good morning{', ' + for_name if for_name else ''}. Today's jobs for {store}:"]
    for title, group in (("Overdue", overdue), ("Due today", today)):
        if not group:
            continue
        lines.append(f"\n{title} ({len(group)}):")
        for item in group[:15]:
            who = f" — {item['assignee']['name']}" if item.get("assignee") else ""
            stage = {"todo": "not started", "in_progress": "in progress", "ready": "ready"}.get(item["stage"], "")
            lines.append(f"• {item['title']}: {item['summary'] or ''} ({stage}){who}".replace(":  (", " ("))
        if len(group) > 15:
            lines.append(f"…and {len(group) - 15} more")
    lines.append(f"\nOpen your board: {settings.FRONTEND_URL.rstrip('/')}/dashboard/board")
    return "\n".join(lines)


def send_digest(db: Session, owner_id: int, now: dt.datetime | None = None) -> bool:
    """Send this business's morning digest once per Lagos day. True when it was sent now."""
    from app.services.order_ops import store_name

    now = now or utcnow()
    owner = db.get(User, owner_id)
    if owner is None:
        return False
    board = build_board(db, owner_id, owner_id, now=now)
    message = digest_message(board, store_name(owner))
    if message is None:
        return False
    if not claim_day(db, owner_id, "digest_sent_on", lagos_today(now), require_digest=True):
        return False
    sent = orders.notify_seller(owner.email, owner.phone if owner.phone_verified else None,
                                "Today's jobs", message)
    _send_assignee_digests(db, owner, board, now)
    return sent


def _send_assignee_digests(db: Session, owner: User, board: dict, now: dt.datetime) -> None:
    from app.services.order_ops import store_name

    assigned: dict[int, list[dict]] = {}
    for item in board["items"]:
        person = item.get("assignee")
        if person and person["id"] != owner.id:
            assigned.setdefault(person["id"], []).append(item)
    for user_id, items in assigned.items():
        member = db.get(User, user_id)
        message = digest_message({"items": items}, store_name(owner), for_name=_person_name(member).split(" ")[0])
        if member is None or message is None:
            continue
        try:
            orders.notify_seller(member.email, member.phone if member.phone_verified else None, "Your jobs today",
                                 message)
        except Exception:  # noqa: BLE001 - one member's message never stops the owner's
            logger.exception("Assignee digest failed")


def send_all_digests(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    stats = {"businesses": 0, "sent": 0}
    for owner_id in digest_candidates(db, now):
        stats["businesses"] += 1
        try:
            stats["sent"] += send_digest(db, owner_id, now)
        except Exception:  # noqa: BLE001 - one business never blocks the rest
            db.rollback()
            logger.exception("Board digest failed for %s", owner_id)
    return stats
