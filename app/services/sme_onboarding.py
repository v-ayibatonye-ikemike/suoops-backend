"""Concierge onboarding of an SME by a SuoOps admin.

``preview`` is a read-only dry run that shows the admin exactly what ``execute``
will do (existing account, wallet top-up, invite outcomes, WhatsApp copy), so the
form can confirm before anything is created or sent.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import time
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import models
from app.models.admin_models import AdminUser, ConciergeLog
from app.models.team_models import InvitationStatus, Team, TeamInvitation, TeamMember
from app.utils.phone import get_phone_variants, normalize_phone

logger = logging.getLogger(__name__)

BusinessType = Literal["bar_restaurant", "salon_beauty", "retail_shop", "services_freelance", "general"]

STARTER_WALLET_KOBO = 50_000  # ₦500 — covers the first manual invoices
MAX_STAFF_INVITES = 5
SIGNUP_SOURCE = "admin_onboard"
_E164 = re.compile(r"^\+\d{10,15}$")

InviteStatus = Literal["invite", "invited", "already_pending", "already_member", "is_owner", "team_full", "failed"]


class SMEOnboardPayload(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    phone: str = Field(min_length=7, max_length=20)
    name: str = Field(min_length=1, max_length=120)
    business_name: str = Field(min_length=1, max_length=160)
    business_type: BusinessType = "general"
    staff_emails: list[EmailStr] = Field(default_factory=list, max_length=MAX_STAFF_INVITES)
    notes: str | None = Field(default=None, max_length=1000)


class ExistingAccount(BaseModel):
    id: int
    name: str | None
    business_name: str | None
    email: str | None
    created_at: dt.datetime | None
    last_login: dt.datetime | None
    invoices: int
    wallet_naira: float
    is_team_member: bool


class InvitePlan(BaseModel):
    email: str
    status: InviteStatus
    detail: str | None = None


class SMEOnboardPreview(BaseModel):
    phone: str
    existing_account: ExistingAccount | None
    wallet_topup_naira: float
    wallet_after_naira: float
    invites: list[InvitePlan]
    whatsapp_message: str
    warnings: list[str]


class SMEOnboardResult(BaseModel):
    user_id: int
    phone: str
    is_new_user: bool
    wallet_credited: bool
    wallet_balance_naira: float
    team_created: bool
    invites: list[InvitePlan]
    invites_sent: int
    whatsapp_sent: bool
    whatsapp_message: str
    message: str


class OnboardedBusiness(BaseModel):
    id: int
    name: str | None
    business_name: str | None
    phone: str | None
    created_at: dt.datetime | None
    last_login: dt.datetime | None
    invoices: int
    first_invoice_at: dt.datetime | None


class RecentOnboardings(BaseModel):
    total: int
    activated: int
    activation_rate: float
    items: list[OnboardedBusiness]


# ── WhatsApp copy ────────────────────────────────────────────────────────────
# Short on purpose: one clear first action, then where to go next.
_TYPE_COPY: dict[str, tuple[str, str, str]] = {
    # (emoji, invoice example, extra tip)
    "bar_restaurant": (
        "🍻",
        "invoice Chidi 08012345678, 5000 drinks, 3000 pepper soup",
        "Add your drinks & menu at suoops.com → Products to get low-stock alerts.",
    ),
    "salon_beauty": (
        "💅",
        "invoice Amaka 08098765432, 15000 braids, 5000 nails",
        "List your services & supplies at suoops.com → Products so invoicing is one tap.",
    ),
    "retail_shop": (
        "🛍️",
        "invoice Joy 08012345678, 10000 shoes, 5000 bag",
        "Add your products & stock at suoops.com → Products — we alert you before you run out.",
    ),
    "services_freelance": (
        "💼",
        "invoice Tunde 08012345678, 150000 web design",
        "Save your standard rates at suoops.com → Products to invoice faster.",
    ),
    "general": (
        "🎉",
        "invoice Chidi 08012345678, 5000 wig",
        "Add your products or services at suoops.com → Products.",
    ),
}


def build_welcome_message(name: str, business: str, business_type: str, *, has_invites: bool) -> str:
    emoji, example, tip = _TYPE_COPY.get(business_type, _TYPE_COPY["general"])
    first = (name.split() or ["there"])[0]
    lines = [
        f"{emoji} *Welcome to SuoOps, {first}!*",
        "",
        f"*{business}* is ready. Send your first invoice right here — just type:",
        f"_{example}_",
        "",
        "Your customer gets a professional PDF and a link to pay you.",
        "",
        "*Handy commands:*",
        "• _owed_ — see who owes you (we send reminders for you)",
        "• _expense: 5000 transport_ — log a cost",
        "• _report_ — today's sales & cash position",
        "",
        f"💡 {tip}",
    ]
    if has_invites:
        lines += ["", "👥 Your staff will get email invites to invoice under your business."]
    lines += ["", "Need help? Reply *help* anytime 🙂"]
    return "\n".join(lines)


# ── Helpers ──────────────────────────────────────────────────────────────────
def _normalize(raw: str) -> str:
    phone = normalize_phone(raw)
    if not phone or not _E164.match(phone):
        raise HTTPException(status_code=422, detail="Enter a valid WhatsApp number, e.g. 08012345678")
    return phone


def _find_user(db: Session, phone: str) -> models.User | None:
    return (
        db.query(models.User).filter(models.User.phone.in_(get_phone_variants(phone))).order_by(models.User.id).first()
    )


def _invoice_count(db: Session, user_id: int) -> int:
    return (
        db.query(func.count(models.Invoice.id))
        .filter(models.Invoice.issuer_id == user_id, models.Invoice.invoice_type != "expense_draft")
        .scalar()
        or 0
    )


def _plan_invites(db: Session, owner: models.User | None, emails: list[str]) -> list[InvitePlan]:
    team = db.query(Team).filter(Team.admin_user_id == owner.id).first() if owner else None
    members = {
        (e or "").lower()
        for (e,) in (
            db.query(models.User.email)
            .join(TeamMember, TeamMember.user_id == models.User.id)
            .filter(TeamMember.team_id == team.id)
            .all()
            if team
            else []
        )
    }
    pending = {
        email.lower()
        for (email,) in (
            db.query(TeamInvitation.email)
            .filter(
                TeamInvitation.team_id == team.id,
                TeamInvitation.status == InvitationStatus.PENDING,
                TeamInvitation.expires_at > dt.datetime.now(dt.timezone.utc),
            )
            .all()
            if team
            else []
        )
    }
    seats = (team.max_members if team else 5) - len(members)
    owner_email = (owner.email or "").lower() if owner else ""

    plans: list[InvitePlan] = []
    seen: set[str] = set()
    for raw in emails:
        email = str(raw).lower()
        if email in seen:
            continue
        seen.add(email)
        if email == owner_email:
            plans.append(InvitePlan(email=email, status="is_owner", detail="This is the owner's own email"))
        elif email in members:
            plans.append(InvitePlan(email=email, status="already_member", detail="Already on the team"))
        elif email in pending:
            plans.append(InvitePlan(email=email, status="already_pending", detail="Invite will be re-sent"))
        elif seats <= 0:
            plans.append(InvitePlan(email=email, status="team_full", detail="Team has no free seats"))
        else:
            seats -= 1
            plans.append(InvitePlan(email=email, status="invite"))
    return plans


def _is_team_member(db: Session, user_id: int) -> bool:
    return db.query(TeamMember.id).filter(TeamMember.user_id == user_id).first() is not None


# ── Public API ───────────────────────────────────────────────────────────────
def preview(db: Session, payload: SMEOnboardPayload) -> SMEOnboardPreview:
    phone = _normalize(payload.phone)
    user = _find_user(db, phone)
    warnings: list[str] = []
    existing = None
    wallet_kobo = 10_000  # User.wallet_balance_kobo default for a new account
    if user:
        wallet_kobo = int(user.wallet_balance_kobo or 0)
        existing = ExistingAccount(
            id=user.id,
            name=user.name,
            business_name=user.business_name,
            email=user.email,
            created_at=user.created_at,
            last_login=user.last_login,
            invoices=_invoice_count(db, user.id),
            wallet_naira=wallet_kobo / 100,
            is_team_member=_is_team_member(db, user.id),
        )
        warnings.append("This number already has a SuoOps account — no new account will be created.")
        if existing.is_team_member:
            warnings.append("This number is a staff member on another business's team.")
        if user.business_name and user.business_name.strip().lower() != payload.business_name.lower():
            warnings.append(f"Their account is registered as “{user.business_name}”; it won't be renamed.")
        if getattr(user, "role", "user") != "user":
            warnings.append(f"This account has the “{user.role}” role.")

    topup = max(0, STARTER_WALLET_KOBO - wallet_kobo)
    invites = _plan_invites(db, user, list(payload.staff_emails))
    return SMEOnboardPreview(
        phone=phone,
        existing_account=existing,
        wallet_topup_naira=topup / 100,
        wallet_after_naira=(wallet_kobo + topup) / 100,
        invites=invites,
        whatsapp_message=build_welcome_message(
            payload.name,
            payload.business_name,
            payload.business_type,
            has_invites=any(i.status in ("invite", "already_pending") for i in invites),
        ),
        warnings=warnings,
    )


def execute(db: Session, payload: SMEOnboardPayload, admin: AdminUser) -> SMEOnboardResult:
    from app.api.routes_admin_concierge import _log, record_onboarding_consent
    from app.models.integrity_models import adjust
    from app.models.team_schemas import InvitationCreate
    from app.services.team_service import TeamService

    phone = _normalize(payload.phone)

    # 1. Find or create the owner's account.
    user = _find_user(db, phone)
    is_new = user is None
    if user is None:
        user = models.User(
            name=payload.name,
            business_name=payload.business_name,
            phone=phone,
            phone_verified=True,
            signup_source=SIGNUP_SOURCE,
            invoice_balance=10,
        )
        user.last_login = dt.datetime.now(dt.timezone.utc)
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info("Created user %s for SME onboard: %s", user.id, payload.business_name)
    else:
        if not user.business_name:
            user.business_name = payload.business_name
        if not user.name or user.name == user.phone:
            user.name = payload.name

    # 2. Starter wallet (everything else is free; invoices draw small fees from it).
    current = int(user.wallet_balance_kobo or 0)
    wallet_credited = current < STARTER_WALLET_KOBO
    if wallet_credited:
        adjust(user, STARTER_WALLET_KOBO - current, "concierge_credit", admin_id=admin.id)

    if is_new:
        record_onboarding_consent(db, admin, user.id, payload.business_name)
    if payload.notes:
        _log(db, admin, user.id, "note", {"note": payload.notes})
    db.commit()

    # 3. Team + staff invites through the regular team flow (correct accept link,
    #    capacity and duplicate checks).
    invites = _plan_invites(db, user, list(payload.staff_emails))
    team_created = False
    to_send = [i for i in invites if i.status in ("invite", "already_pending")]
    if to_send:
        service = TeamService(db, user.id)
        team_created = db.query(Team.id).filter(Team.admin_user_id == user.id).first() is None
        service.get_or_create_team(name=payload.business_name)
        for plan in to_send:
            try:
                service.create_invitation(InvitationCreate(email=plan.email))
                plan.status = "invited"
            except HTTPException as exc:
                db.rollback()
                plan.status, plan.detail = "failed", str(exc.detail)
            except Exception as exc:  # pragma: no cover - defensive
                db.rollback()
                logger.warning("SME onboard invite to %s failed: %s", plan.email, exc)
                plan.status, plan.detail = "failed", "Could not create invite"
    invites_sent = sum(1 for i in invites if i.status == "invited")

    # 4. WhatsApp: template first (opens the 24h window), then the tailored guide.
    message = build_welcome_message(
        payload.name, payload.business_name, payload.business_type, has_invites=invites_sent > 0
    )
    wa_sent = False
    try:
        from app.core.config import settings
        from app.core.whatsapp import get_whatsapp_client

        client = get_whatsapp_client()
        tpl = settings.WHATSAPP_TEMPLATE_ACTIVATION_WELCOME
        if tpl:
            first_name = (payload.name.split() or ["there"])[0]
            components = [{"type": "body", "parameters": [{"type": "text", "text": first_name}]}]
            client.send_template(phone, tpl, settings.WHATSAPP_TEMPLATE_LANGUAGE or "en", components)
            time.sleep(2)
        wa_sent = bool(client.send_text(phone, message))
    except Exception as exc:
        logger.warning("SME onboard WhatsApp failed for %s: %s", phone, exc)

    parts = ["account created" if is_new else "existing account"]
    if wallet_credited:
        parts.append("wallet topped up")
    if team_created:
        parts.append("team created")
    if invites_sent:
        parts.append(f"{invites_sent} invite{'s' if invites_sent != 1 else ''} sent")
    parts.append("WhatsApp guide sent" if wa_sent else "WhatsApp guide not delivered")

    db.refresh(user)
    return SMEOnboardResult(
        user_id=user.id,
        phone=phone,
        is_new_user=is_new,
        wallet_credited=wallet_credited,
        wallet_balance_naira=int(user.wallet_balance_kobo or 0) / 100,
        team_created=team_created,
        invites=invites,
        invites_sent=invites_sent,
        whatsapp_sent=wa_sent,
        whatsapp_message=message,
        message=", ".join(parts),
    )


def recent(db: Session, limit: int = 20) -> RecentOnboardings:
    """Concierge-onboarded businesses and whether they've activated (invoiced)."""
    concierge_ids = db.query(ConciergeLog.user_id).filter(ConciergeLog.action == "consent")
    base = db.query(models.User).filter(
        (models.User.signup_source == SIGNUP_SOURCE) | models.User.id.in_(concierge_ids)
    )
    inv = (
        db.query(
            models.Invoice.issuer_id.label("uid"),
            func.count(models.Invoice.id).label("n"),
            func.min(models.Invoice.created_at).label("first"),
        )
        .filter(models.Invoice.invoice_type != "expense_draft")
        .group_by(models.Invoice.issuer_id)
        .subquery()
    )
    total = base.count()
    activated = base.join(inv, inv.c.uid == models.User.id).count()
    rows = (
        base.outerjoin(inv, inv.c.uid == models.User.id)
        .with_entities(models.User, inv.c.n, inv.c.first)
        .order_by(models.User.created_at.desc())
        .limit(limit)
        .all()
    )
    return RecentOnboardings(
        total=total,
        activated=activated,
        activation_rate=round(activated / total * 100, 1) if total else 0.0,
        items=[
            OnboardedBusiness(
                id=u.id,
                name=u.name,
                business_name=u.business_name,
                phone=u.phone,
                created_at=u.created_at,
                last_login=u.last_login,
                invoices=int(n or 0),
                first_invoice_at=first,
            )
            for u, n, first in rows
        ],
    )
