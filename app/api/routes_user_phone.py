"""Phone linking endpoints for WhatsApp integration.

A saved number is only a pending claim (``User.pending_phone``) until the user
proves they control it — by messaging the WhatsApp bot from it, or by entering a
code sent to it. Only then does it become the account's phone, and any other
account's unproven hold on it is dropped (see ``app.services.phone_claims``).

Endpoints:
1. POST /users/me/phone            - Claim a phone number (pending until proven)
2. POST /users/me/phone/send-otp   - Send a code to the pending number
3. POST /users/me/phone/verify     - Prove the pending number with that code
4. DELETE /users/me/phone          - Phones can't be removed, only replaced
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.rate_limit import limiter
from app.api.routes_auth import get_current_user_id
from app.db.session import get_db
from app.models import models, schemas
from app.utils.phone import normalize_phone as _normalize_phone
from app.utils.pii import mask_phone

logger = logging.getLogger(__name__)
router = APIRouter(tags=["users"])


@router.post("/me/phone/request-otp", response_model=schemas.MessageOut)
@limiter.limit("5/minute")
def request_phone_change_otp(
    request: Request,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """Send a step-up code to the CURRENT phone/email to authorise changing the
    login phone number (protects against a hijacked session rerouting it)."""
    user = db.query(models.User).filter(models.User.id == current_user_id).one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    identifier = _step_up_identifier(user)
    if not identifier:
        raise HTTPException(status_code=400, detail="No phone or email on file to send a code to.")
    from app.services.otp_service import OTPRateLimitError, OTPService

    try:
        OTPService().send_code(identifier, purpose="phone_change")
    except OTPRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to send phone-change OTP for user %s", current_user_id)
        raise HTTPException(status_code=502, detail="Could not send your confirmation code. Please try again.") from exc
    channel = "email" if identifier == user.email else "WhatsApp"
    return schemas.MessageOut(detail=f"Confirmation code sent to your {channel}.")


def _step_up_identifier(user: models.User) -> str | None:
    """Where the phone-change code goes: a proven phone, else the (verified) email.

    A pending or legacy unverified number is not proof of anything, so it is only
    used for old accounts that have nothing else.
    """
    if user.phone and user.phone_verified:
        return user.phone
    return user.email or user.phone or user.pending_phone


def _claimed_phone(user: models.User) -> str | None:
    """The number this account is waiting to prove (a legacy unverified phone counts)."""
    if user.pending_phone:
        return user.pending_phone
    return user.phone if user.phone and not user.phone_verified else None


@router.post("/me/phone", response_model=schemas.PhoneVerificationResponse)
@limiter.limit("5/minute")
def save_phone_number(
    request: Request,
    payload: schemas.PhoneVerificationRequest,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """Claim a phone number for WhatsApp bot access.

    The number is stored as a pending claim and attached only once proven (the
    user messages the bot from it, or enters a code sent to it), so nobody can
    hold a number they don't control. CHANGING an existing phone also requires a
    step-up OTP sent to the current proven phone/email — a hijacked session must
    not be able to point the login identity at an attacker's number.
    """
    user = db.query(models.User).filter(models.User.id == current_user_id).one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    normalized_phone = _normalize_phone(payload.phone)
    if not normalized_phone or not normalized_phone.strip():
        raise HTTPException(status_code=400, detail="Phone number is required")

    taken = (
        db.query(models.User.id)
        .filter(
            models.User.phone == normalized_phone,
            models.User.id != current_user_id,
            models.User.phone_verified.is_(True),
        )
        .first()
    )
    if taken:
        raise HTTPException(
            status_code=400,
            detail="This phone number is already linked to another account",
        )
    if user.phone == normalized_phone and user.phone_verified:
        return schemas.PhoneVerificationResponse(detail="This number is already verified.", phone=normalized_phone)

    current = user.phone or user.pending_phone
    is_change = bool(current) and normalized_phone != current

    # Step-up auth: changing the phone requires an OTP sent to the CURRENT proven
    # phone/email (which a hijacked session doesn't control).
    if is_change:
        from app.services.otp_service import OTPService

        identifier = _step_up_identifier(user)
        if (
            not payload.otp
            or not identifier
            or not OTPService().verify_otp(identifier, payload.otp, purpose="phone_change")
        ):
            raise HTTPException(
                status_code=401,
                detail="A valid confirmation code is required to change your phone number.",
            )

    from app.services.phone_claims import claim_phone

    verified_phone = user.phone if user.phone_verified else None
    if user.phone and not user.phone_verified:
        user.phone = None  # a legacy unproven number becomes a pending claim like any other
    claim_phone(user, normalized_phone)
    db.commit()

    # Security alert to the proven number (best-effort): make a takeover attempt
    # visible to its owner.
    if is_change and verified_phone:
        try:
            from app.bot.whatsapp_client import WhatsAppClient

            WhatsAppClient().send_text(
                verified_phone,
                "⚠️ Someone asked to change your SuoOps login phone number. If this wasn't "
                "you, contact support@suoops.com immediately.",
            )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to send phone-change alert to old number")

    logger.info(
        "Phone claimed (change=%s, pending verification) for user %s: %s",
        is_change,
        current_user_id,
        mask_phone(normalized_phone),
    )
    return schemas.PhoneVerificationResponse(
        detail="Phone number saved! Now message our WhatsApp bot from this number to activate it.",
        phone=normalized_phone,
    )


@router.post("/me/phone/send-otp", response_model=schemas.MessageOut)
@limiter.limit("3/minute")
def send_phone_otp(
    request: Request,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """Send a WhatsApp code to the number this account is waiting to prove."""
    user = db.query(models.User).filter(models.User.id == current_user_id).one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    phone = _claimed_phone(user)
    if not phone:
        return schemas.MessageOut(detail="Phone is already verified." if user.phone else "Save a phone number first.")
    from app.services.otp_service import OTPRateLimitError, OTPService

    try:
        OTPService().send_code(phone, purpose="phone_verify")
    except OTPRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to send phone verification code for user %s", current_user_id)
        raise HTTPException(status_code=502, detail="Could not send your code. Please try again.") from exc
    return schemas.MessageOut(detail="We sent a code to your WhatsApp.")


@router.post("/me/phone/verify", response_model=schemas.PhoneVerificationResponse)
@limiter.limit("10/minute")
def verify_phone(
    request: Request,
    payload: schemas.PhoneVerificationVerify,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """Prove the pending number with the code sent to it; the number then becomes this account's."""
    user = db.query(models.User).filter(models.User.id == current_user_id).one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    phone = _claimed_phone(user)
    if not phone:
        if not user.phone:
            raise HTTPException(status_code=400, detail="No phone number on account")
        return schemas.PhoneVerificationResponse(detail="Phone is already verified.", phone=user.phone)
    if _normalize_phone(payload.phone) != phone:
        raise HTTPException(status_code=400, detail="This isn't the number you asked to link.")
    from app.services.otp_service import OTPService
    from app.services.phone_claims import confirm_phone

    if not OTPService().verify_otp(phone, payload.otp, purpose="phone_verify"):
        raise HTTPException(status_code=400, detail="Invalid or expired code.")
    try:
        confirm_phone(db, user, phone)
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="This phone number was just linked to another account.") from exc
    return schemas.PhoneVerificationResponse(
        detail="Phone verified successfully! You can now create invoices via WhatsApp.",
        phone=phone,
    )


# ── Legacy endpoints (backward compatibility) ────────────────────────
# Keep these so old frontend versions don't break during rollout.


@router.post("/me/phone/request", response_model=schemas.MessageOut, include_in_schema=False)
def request_phone_otp_legacy(
    request: Request,
    payload: schemas.PhoneVerificationRequest,
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """Legacy alias of POST /me/phone."""
    result = save_phone_number(request, payload, current_user_id, db)
    return schemas.MessageOut(detail=result.detail)


@router.delete("/me/phone", response_model=schemas.MessageOut)
def remove_phone_number(
    current_user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[Session, Depends(get_db)],
):
    """Phone numbers cannot be removed — only replaced.

    A phone is required on every account so we can deliver invoices via WhatsApp
    and prevent the same number from being recycled to create a second account.
    To change phones, POST /me/phone with the new number; the old one is replaced
    atomically.
    """
    user = db.query(models.User).filter(models.User.id == current_user_id).one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if not user.phone:
        raise HTTPException(status_code=404, detail="No phone number configured")
    raise HTTPException(
        status_code=400,
        detail=("Phone numbers can't be removed — only replaced. " "Save a new phone number to change it."),
    )
