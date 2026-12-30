"""Concierge onboarding of an SME by a SuoOps admin.

``preview`` is a read-only dry run that shows the admin exactly what ``execute``
will do (existing account, wallet top-up, niche, invite outcomes, WhatsApp copy),
so the form can confirm before anything is created or sent.

Niche: an explicit ``business_niche`` is always saved (even over a niche the owner
already chose). The legacy ``business_type`` only fills in a niche when the account
has none, so it never overwrites the owner's own choice.

Referral: ``referral_code`` attributes a *new* account to a field agent/influencer
code. Unknown codes and codes sent for existing accounts are ignored with a warning.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import time
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import models
from app.models.admin_models import AdminUser, ConciergeLog
from app.models.team_models import InvitationStatus, Team, TeamInvitation, TeamMember
from app.services import business_niche as niche_service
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
    business_niche: str | None = Field(default=None, description="A niche key; overrides the owner's saved niche.")
    # Legacy: mapped to a niche (see LEGACY_TYPE_NICHE) and only used when the account has no niche.
    business_type: BusinessType | None = None
    staff_emails: list[EmailStr] = Field(default_factory=list, max_length=MAX_STAFF_INVITES)
    notes: str | None = Field(default=None, max_length=1000)
    referral_code: str | None = Field(default=None, max_length=64)

    @field_validator("business_niche")
    @classmethod
    def _known_niche(cls, value: str | None) -> str | None:
        if not value:
            return None
        value = value.lower()
        if value not in niche_service.NICHES:
            raise ValueError(f"Unknown business niche: {value}")
        return value

    @field_validator("referral_code")
    @classmethod
    def _blank_code(cls, value: str | None) -> str | None:
        return value or None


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
    business_niche: str | None
    business_niche_label: str | None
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
    business_niche: str | None = None
    business_niche_label: str | None = None
    niche_updated: bool = False
    referral_recorded: bool = False
    warnings: list[str] = Field(default_factory=list)


class OnboardedBusiness(BaseModel):
    id: int
    name: str | None
    business_name: str | None
    phone: str | None
    created_at: dt.datetime | None
    last_login: dt.datetime | None
    invoices: int
    first_invoice_at: dt.datetime | None
    business_niche: str | None = None
    business_niche_label: str | None = None


class RecentOnboardings(BaseModel):
    total: int
    activated: int
    activation_rate: float
    items: list[OnboardedBusiness]


# ── Niches & WhatsApp copy ───────────────────────────────────────────────────
# Labels mirror the frontend's src/features/business-niche/niches.ts (the UI source of truth);
# keys are app.services.business_niche.NICHES. The storefront defaults (booking vs order mode,
# default item type, next steps) all follow from the saved niche, so setting it is enough.
NicheMode = Literal["bookings", "orders", "stays"]

PAYMENT_LINE = (
    "💰 You get paid through SuoOps invoices: your customer gets a link to pay you, and we remind them if they owe."
)


class NicheInfo(BaseModel):
    key: str
    label: str
    mode: NicheMode
    emoji: str
    lines: tuple[str, ...]
    example: str


def _niche(key: str, label: str, mode: NicheMode, emoji: str, lines: tuple[str, ...], example: str) -> NicheInfo:
    return NicheInfo(key=key, label=label, mode=mode, emoji=emoji, lines=lines, example=example)


NICHE_INFO: dict[str, NicheInfo] = {
    n.key: n
    for n in (
        _niche(
            "beauty",
            "Salons & beauty",
            "bookings",
            "💇",
            (
                "Customers book your services from your link and pick a free time, so no double booking.",
                "Take a deposit to hold the slot, and we remind them before the appointment.",
            ),
            "invoice Amaka 08098765432, 15000 braids, 5000 nails",
        ),
        _niche(
            "food",
            "Cakes & food",
            "orders",
            "🎂",
            (
                "Customers order from your link and choose the cake size, flavour and the message on top.",
                "Collect a deposit first, then send the balance. We do the maths for you.",
            ),
            "invoice Chidi 08012345678, 5000 jollof, 3000 pepper soup",
        ),
        _niche(
            "fashion",
            "Fashion & tailoring",
            "orders",
            "👗",
            (
                "Clients send their style photo and the date they need it.",
                "Measurements stay saved for next time. Take a deposit and collect the balance on pickup.",
            ),
            "invoice Funke 08012345678, 45000 aso ebi gown",
        ),
        _niche(
            "photo_events",
            "Photographers & events",
            "bookings",
            "📸",
            (
                "Clients book a date and pay a deposit to secure it.",
                "Record part payments as they come and see the balance at a glance.",
            ),
            "invoice Bola 08012345678, 150000 wedding coverage",
        ),
        _niche(
            "stays",
            "Shortlets & hotels",
            "stays",
            "🏠",
            (
                "Guests pick their check-in and check-out dates and see the full price.",
                "Booked nights close on your calendar by themselves, and caution fees are kept separate.",
            ),
            "invoice Tunde 08012345678, 60000 2 nights shortlet",
        ),
        _niche(
            "hotel",
            "Hotels & guest houses",
            "stays",
            "🏨",
            (
                "Run your front desk from your phone: check guests in and out, walk-ins too.",
                "The room board shows which rooms are ready, dirty or being cleaned.",
            ),
            "invoice Emeka 08012345678, 35000 deluxe room 1 night",
        ),
        _niche(
            "events",
            "Event organisers & tickets",
            "orders",
            "🎟️",
            (
                "Sell tickets from your store link. Every ticket gets its own code.",
                "Check guests in at the door so no ticket is used twice.",
            ),
            "invoice Kemi 08012345678, 10000 2 regular tickets",
        ),
        _niche(
            "home_services",
            "Home services",
            "bookings",
            "🛠️",
            (
                "Customers book a visit within your opening hours.",
                "Take a deposit before you buy parts, then invoice the balance.",
            ),
            "invoice Musa 08012345678, 25000 AC servicing",
        ),
        _niche(
            "laundry",
            "Laundry",
            "bookings",
            "🧺",
            (
                "Customers send their order and pickup date from your link.",
                "WhatsApp and call orders stay in one list, and customers follow their order on a tracking link.",
            ),
            "invoice Ada 08012345678, 8000 wash and iron 10 shirts",
        ),
        _niche(
            "logistics",
            "Delivery & logistics",
            "bookings",
            "🛵",
            (
                "Log delivery jobs from WhatsApp and calls in one list.",
                "Your rider shares their location on a private link, so you stop calling.",
            ),
            "invoice Seun 08012345678, 3500 delivery Lekki to Yaba",
        ),
        _niche(
            "retail",
            "Online sellers & shops",
            "orders",
            "🛍️",
            (
                "Put your products in your online store and share the link.",
                "Customers order in a few taps, and we alert you before stock runs out.",
            ),
            "invoice Joy 08012345678, 10000 shoes, 5000 bag",
        ),
        _niche(
            "auto_repair",
            "Mechanic & auto repair",
            "bookings",
            "🔧",
            (
                "Open a job card for each car: plate number, mileage and what the owner complained about.",
                "Send a quote for parts and labour. The owner approves it on their phone before you start.",
            ),
            "invoice Ibrahim 08012345678, 45000 brake pads, 15000 labour",
        ),
        _niche(
            "device_repair",
            "Phone & electronics repair",
            "bookings",
            "📱",
            (
                "Tag every phone or laptop with its IMEI or serial, so nothing gets mixed up.",
                "Send a quote and start the repair once the customer approves it on their phone.",
            ),
            "invoice Uche 08012345678, 35000 screen replacement",
        ),
        _niche(
            "shoes_leather",
            "Shoemakers & leather works",
            "orders",
            "👞",
            (
                "Tag each pair you collect for repair and note its condition with a photo.",
                "Quote custom orders and take a deposit once the customer agrees.",
            ),
            "invoice Sola 08012345678, 18000 handmade sandals",
        ),
        _niche(
            "other",
            "Something else",
            "orders",
            "🎉",
            (
                "Send branded invoices with your bank details in seconds.",
                "Record payments, issue receipts and see who still owes you.",
            ),
            "invoice Chidi 08012345678, 5000 wig",
        ),
    )
}

# Legacy concierge business types → niche (None: leave the niche for the owner to pick).
LEGACY_TYPE_NICHE: dict[str, str | None] = {
    "bar_restaurant": "food",
    "salon_beauty": "beauty",
    "retail_shop": "retail",
    "services_freelance": None,
    "general": None,
}


def build_welcome_message(name: str, business: str, niche: str | None, *, has_invites: bool) -> str:
    info = NICHE_INFO.get(niche or "other", NICHE_INFO["other"])
    first = (name.split() or ["there"])[0]
    lines = [
        f"{info.emoji} *Welcome to SuoOps, {first}!*",
        "",
        f"*{business}* is ready. Here's what SuoOps does for you:",
        *(f"• {line}" for line in info.lines),
        PAYMENT_LINE,
        "",
        "Send your first invoice right here. Just type:",
        f"_{info.example}_",
        "",
        "*Handy commands:*",
        "• _owed_ — see who owes you",
        "• _expense: 5000 transport_ — log a cost",
        "• _report_ — today's sales & cash position",
    ]
    if has_invites:
        lines += ["", "👥 Your staff will get email invites to invoice under your business."]
    lines += ["", "Need help? Reply *help* anytime 🙂"]
    return "\n".join(lines)


class NicheOption(BaseModel):
    key: str
    label: str
    mode: NicheMode


def niche_options() -> list[NicheOption]:
    return [NicheOption(key=n.key, label=n.label, mode=n.mode) for n in NICHE_INFO.values()]


def niche_label(niche: str | None) -> str | None:
    info = NICHE_INFO.get(niche or "")
    return info.label if info else niche


# ── Helpers ──────────────────────────────────────────────────────────────────
def _plan_niche(user: models.User | None, payload: SMEOnboardPayload) -> tuple[str | None, bool, list[str]]:
    """The niche after onboarding, whether it gets saved, and warnings for the admin."""
    current = user.business_niche if user else None
    if payload.business_niche:
        warnings = []
        if current and current != payload.business_niche:
            warnings.append(
                f"Their niche “{niche_label(current)}” will be changed to “{niche_label(payload.business_niche)}”."
            )
        return payload.business_niche, current != payload.business_niche, warnings
    legacy = LEGACY_TYPE_NICHE.get(payload.business_type or "general")
    if current:
        warnings = []
        if legacy and legacy != current:
            warnings.append(
                f"They already chose “{niche_label(current)}”; it won't be changed unless you pick a niche."
            )
        return current, False, warnings
    return legacy, legacy is not None, []


def _check_referral(db: Session, code: str | None, user: models.User | None) -> tuple[bool, list[str]]:
    """Whether the referral code can be recorded for this onboarding, plus warnings."""
    if not code:
        return False, []
    if user is not None:
        return False, [f"Referral code “{code}” ignored: referrals only count for new accounts."]
    from app.services.referral_service import ReferralService

    if ReferralService(db).get_code_by_string(code) is None:
        return False, [f"Referral code “{code}” was not found, so it was ignored."]
    return True, []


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

    niche, _, niche_warnings = _plan_niche(user, payload)
    _, referral_warnings = _check_referral(db, payload.referral_code, user)
    warnings += niche_warnings + referral_warnings

    topup = max(0, STARTER_WALLET_KOBO - wallet_kobo)
    invites = _plan_invites(db, user, list(payload.staff_emails))
    return SMEOnboardPreview(
        phone=phone,
        existing_account=existing,
        business_niche=niche,
        business_niche_label=niche_label(niche),
        wallet_topup_naira=topup / 100,
        wallet_after_naira=(wallet_kobo + topup) / 100,
        invites=invites,
        whatsapp_message=build_welcome_message(
            payload.name,
            payload.business_name,
            niche,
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
    niche, save_niche, warnings = _plan_niche(user, payload)
    record_referral, referral_warnings = _check_referral(db, payload.referral_code, user)
    warnings += referral_warnings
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

    # Same save as the owner's own niche picker; the storefront mode, default item type and
    # next steps all follow from it.
    if save_niche and niche:
        niche_service.set_niche(user, niche)
        db.commit()

    referral_recorded = False
    if record_referral and payload.referral_code:
        from app.services.referral_rewards import is_self_referral
        from app.services.referral_service import ReferralService

        service = ReferralService(db)
        code_obj = service.get_code_by_string(payload.referral_code)
        referrer = db.get(models.User, code_obj.user_id) if code_obj else None
        if referrer is not None and is_self_referral(referrer, user):
            warnings.append(f"Referral code “{payload.referral_code}” belongs to this business, so it was ignored.")
        else:
            referral_recorded = service.record_referral(payload.referral_code, user.id) is not None
            if not referral_recorded:
                warnings.append(f"Referral code “{payload.referral_code}” could not be recorded.")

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
    message = build_welcome_message(payload.name, payload.business_name, niche, has_invites=invites_sent > 0)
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
    if save_niche and niche:
        parts.append(f"niche set to {niche_label(niche)}")
    if referral_recorded:
        parts.append("referral recorded")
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
        business_niche=niche,
        business_niche_label=niche_label(niche),
        niche_updated=bool(save_niche and niche),
        referral_recorded=referral_recorded,
        warnings=warnings,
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
                business_niche=u.business_niche,
                business_niche_label=niche_label(u.business_niche),
            )
            for u, n, first in rows
        ],
    )
