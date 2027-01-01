from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.encryption import encrypt_value
from app.core.security import (
    TokenType,
    create_access_token,
    create_refresh_token,
    decode_token,
)
from app.db.session import get_db
from app.models import models, schemas
from app.services.otp_service import OTPService
from app.utils.pii import mask_identifier

logger = logging.getLogger(__name__)


@dataclass
class TokenBundle:
    access_token: str
    refresh_token: str
    access_expires_at: datetime
    user_id: int


class AuthService:
    def __init__(self, db: Session, otp_service: OTPService):
        self.db = db
        self.otp = otp_service

    # ----------------------------- Signup -----------------------------

    def start_signup(
        self,
        payload: schemas.SignupStart,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> str:
        """Start signup with WhatsApp phone number.

        The verification OTP is delivered to the user's EMAIL (so we don't pay
        for a WhatsApp message), but keyed by phone. The WhatsApp number itself
        is verified separately — the account is created unverified and the
        dashboard gate requires the user to message the bot before onboarding
        can finish. Returns the delivery channel used ("email"/"whatsapp").

        Captures anti-fraud context (IP, user-agent, device fingerprint) and
        hard-blocks clearly abusive signups before an OTP is ever sent.
        """
        from app.services.fraud_service import evaluate_signup, is_disposable_email

        identifier = self._normalize_phone(payload.phone)
        # Terms & Conditions (incl. buyer-protection/escrow policy) must be
        # accepted before we send an OTP or create anything.
        if not payload.accept_terms:
            raise ValueError("Please accept the Terms & Conditions to create your account.")
        # A VERIFIED phone belongs to its account. Anyone else may still claim it:
        # the account is created with a pending claim and only gets the number once
        # it is proven from WhatsApp (see services.phone_claims).
        existing = self.db.query(models.User).filter(models.User.phone == identifier).one_or_none()
        if existing and existing.phone_verified:
            raise ValueError("An account with this identifier already exists")

        # ── Anti-fraud gate ──
        # Disposable email is an unambiguous fake-account signal → reject early
        # with an actionable message (legitimate SMEs never use these domains).
        if is_disposable_email(payload.email):
            raise ValueError(
                "Please sign up with a real email address (temporary/disposable " "email providers are not allowed)."
            )
        # Extreme velocity from one IP/device → refuse without tipping off the
        # abuser about which control fired.
        assessment = evaluate_signup(
            self.db,
            ip=ip,
            device_id=payload.device_fingerprint,
            email=payload.email,
            user_agent=user_agent,
        )
        if assessment.block:
            logger.warning(
                "Blocked signup attempt phone=%s ip=%s reason=%s signals=%s",
                mask_identifier(identifier),
                ip,
                assessment.block_reason,
                assessment.signals,
            )
            raise ValueError(
                "We couldn't complete your signup right now. If you believe this "
                "is a mistake, please contact support@suoops.com."
            )

        data = payload.model_dump()
        logger.info(
            "start_signup: payload keys=%s has_referral=%s", list(data.keys()), bool(data.get("referral_code")),
        )
        data["phone"] = identifier
        # Email is required and used as the OTP delivery target.
        email = (payload.email or "").lower().strip()
        if email:
            data["email"] = email
        # Stash anti-fraud context so it survives until OTP verification.
        data["_signup_ip"] = ip
        data["_signup_user_agent"] = user_agent

        # Deliver the code to email (keyed by phone); WhatsApp only if email fails.
        return self.otp.request_signup(identifier, data, deliver_to=email or None)

    def complete_signup(self, payload: schemas.SignupVerify) -> TokenBundle:
        """Complete signup with WhatsApp OTP verification."""

        identifier = self._normalize_phone(payload.phone)

        stored_data = self.otp.complete_signup(identifier, payload.otp)

        existing = self.db.query(models.User).filter(models.User.phone == identifier).one_or_none()
        if existing and existing.phone_verified:
            raise ValueError("An account with this identifier already exists")
        signup_email = (stored_data.get("email") or "").lower().strip()
        if signup_email:
            created = self.db.query(models.User).filter(func.lower(models.User.email) == signup_email).one_or_none()
            if created and identifier in (created.phone, created.pending_phone):
                # Race: this signup already created the account (same verified email).
                return self._issue_tokens(created)

        # Create new user — signup is always phone-based (WhatsApp)

        # Determine signup source: explicit from payload, or infer from context
        raw_source = stored_data.get("signup_source")
        if not raw_source and stored_data.get("referral_code"):
            raw_source = "referral"
        if not raw_source:
            raw_source = "organic"

        user_data = {
            "name": stored_data.get("name", identifier),
            "business_name": stored_data.get("business_name"),
            # Email verified the account, not the WhatsApp number: it stays a pending
            # claim until the user messages the bot from it (or enters a code sent
            # to it), so nobody can hold a number they don't control. The dashboard
            # gate forces that step before onboarding can finish.
            "phone": None,
            "phone_verified": False,
            "pending_phone": stored_data.get("phone") or identifier,
            "pending_phone_at": datetime.now(timezone.utc),
            "signup_source": raw_source,
            "bank_name": payload.bank_name,
            "account_number": payload.account_number,
            "account_name": payload.account_name,
            # T&C were accepted at signup start (start_signup enforces it).
            "terms_accepted_at": datetime.now(timezone.utc),
        }
        from app.services.lifecycle_messages import clean_utms

        user_data.update(clean_utms(stored_data))

        # ── Anti-fraud: persist signals captured at signup start ──
        signup_ip = stored_data.get("_signup_ip")
        signup_ua = stored_data.get("_signup_user_agent")
        device_id = stored_data.get("device_fingerprint")
        try:
            from app.services.fraud_service import evaluate_signup

            assessment = evaluate_signup(
                self.db,
                ip=signup_ip,
                device_id=device_id,
                email=stored_data.get("email"),
                user_agent=signup_ua,
            )
            user_data["signup_ip"] = signup_ip
            user_data["signup_device_id"] = device_id
            user_data["signup_user_agent"] = (signup_ua or "")[:400] or None
            user_data["risk_score"] = assessment.score
            user_data["risk_signals"] = assessment.signals or None
            user_data["flagged_for_review"] = assessment.flagged
            if assessment.flagged:
                logger.warning(
                    "Signup flagged for review phone=%s score=%d signals=%s",
                    mask_identifier(identifier),
                    assessment.score,
                    assessment.signals,
                )
        except Exception as e:  # noqa: BLE001 — risk scoring must never block signup
            logger.warning("Risk evaluation failed for %s: %s", mask_identifier(identifier), e)

        # Store email if provided (optional profile data)
        email_value = stored_data.get("email")
        if email_value:
            plaintext_email = email_value.lower().strip()
            encrypted_email = encrypt_value(plaintext_email)
            user_data["email"] = plaintext_email
            user_data["email_enc"] = encrypted_email

        user = models.User(**user_data)
        user.last_login = datetime.now(timezone.utc)
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)

        # Record who referred this business (every code, not just influencers) and
        # credit any influencer signup bonus at the minimum invoice fee per invoice.
        referral_code_str = stored_data.get("referral_code")
        if referral_code_str:
            try:
                from app.services.referral_rewards import capture_signup

                capture_signup(self.db, user, referral_code_str, ip=signup_ip, user_agent=signup_ua)
            except Exception as e:  # noqa: BLE001 — referral capture must never block signup
                self.db.rollback()
                logger.warning("Failed to record referral for user %s: %s", user.id, e)

        # Sync new user to Brevo (real-time)
        try:
            from app.services.brevo_service import sync_user_to_brevo_sync

            sync_user_to_brevo_sync(user)
        except Exception as e:
            logger.warning(f"Failed to sync user to Brevo: {e}")

        # Fire instant welcome message (async — doesn't block API response)
        try:
            from app.workers.tasks.welcome_tasks import send_instant_welcome

            send_instant_welcome.delay(user.id)
            logger.info("Queued instant welcome for user %s", user.id)
        except Exception as e:
            logger.warning(f"Failed to queue instant welcome: {e}")

        try:
            from app.workers.tasks.admin_alert_tasks import notify_admin_new_signup

            notify_admin_new_signup.delay(user.id)
        except Exception as e:  # noqa: BLE001 — the admin ping must never block signup
            logger.warning("Failed to queue admin signup alert for user %s: %s", user.id, e)

        try:
            from app.services.ad_conversions import build_signup_context
            from app.workers.tasks.ad_conversion_tasks import report_signup_conversion

            report_signup_conversion.delay(user.id, build_signup_context(stored_data))
        except Exception as e:  # noqa: BLE001 — ad reporting must never block signup
            logger.warning("Failed to queue signup conversion for user %s: %s", user.id, e)

        return self._issue_tokens(user)

    # ----------------------------- Login -----------------------------

    def request_login(self, payload: schemas.OTPPhoneRequest | schemas.OTPEmailRequest) -> str:
        """Request a login OTP through the channel identified by the user."""

        if hasattr(payload, "email") and payload.email:
            identifier = payload.email.lower().strip()
            user = self.db.query(models.User).filter(func.lower(models.User.email) == identifier).one_or_none()
            if not user:
                raise ValueError("Invalid credentials")
            return self.otp.request_login(identifier)

        identifier = self._normalize_phone(payload.phone)
        if self._user_for_phone_login(identifier) is None:
            raise ValueError("Invalid credentials")
        # Delivered by WhatsApp to the number itself: verify_login relies on that.
        return self.otp.request_login(identifier)

    def _user_for_phone_login(self, phone: str) -> models.User | None:
        """The account that owns ``phone``, else the ONE account with a pending claim on it."""
        user = self.db.query(models.User).filter(models.User.phone == phone).one_or_none()
        if user:
            return user
        claimants = self.db.query(models.User).filter(models.User.pending_phone == phone).limit(2).all()
        return claimants[0] if len(claimants) == 1 else None

    def verify_login(self, payload: schemas.LoginVerify) -> TokenBundle:
        """Verify login OTP for phone OR email."""

        # Determine identifier (email or phone)
        if payload.email:
            identifier = payload.email.lower().strip()
            lookup_field = "email"
        elif payload.phone:
            identifier = self._normalize_phone(payload.phone)
            lookup_field = "phone"
        else:
            raise ValueError("Either phone or email is required")

        # Verify OTP (do NOT log the OTP code itself)
        otp_valid = self.otp.verify_otp(identifier, payload.otp, "login")
        logger.info(
            "OTP verification | identifier=%s purpose=login valid=%s",
            mask_identifier(identifier),
            otp_valid,
        )
        if not otp_valid:
            raise ValueError("Invalid or expired OTP")

        if lookup_field == "email":
            user = self.db.query(models.User).filter(func.lower(models.User.email) == identifier).one_or_none()
        else:
            user = self._user_for_phone_login(identifier)

        if not user:
            raise ValueError("User not found")
        if lookup_field == "phone" and user.pending_phone == identifier and user.phone != identifier:
            # The login code went to this number by WhatsApp, which proves the claim.
            from app.services.phone_claims import confirm_phone

            confirm_phone(self.db, user, identifier)
        user.last_login = datetime.now(timezone.utc)
        self.db.commit()
        return self._issue_tokens(user)

    def get_user(self, user_id: int) -> models.User | None:
        return self.db.query(models.User).filter(models.User.id == user_id).one_or_none()

    def refresh(self, refresh_token: str) -> TokenBundle:
        payload = decode_token(refresh_token, expected_type=TokenType.REFRESH)
        try:
            user_id = int(str(payload.get("sub")))
        except (TypeError, ValueError):
            raise ValueError("Invalid refresh token") from None
        user = self.get_user(user_id)
        if not user:
            raise ValueError("User no longer exists")
        # Deleted accounts are removed outright; also honour any soft-disable
        # flag so a disabled account can't keep minting tokens via refresh.
        if getattr(user, "is_active", True) is False or getattr(user, "deleted_at", None) is not None:
            raise ValueError("Account is disabled")
        return self._issue_tokens(user)

    def resend_otp(self, payload: schemas.OTPResend) -> str:
        """Resend OTP for phone OR email. Returns the delivery channel used."""
        purpose = payload.purpose
        if purpose not in {"signup", "login"}:
            raise ValueError("Invalid OTP purpose")
        try:
            # Support both phone and email
            if payload.email:
                identifier = payload.email.lower().strip()
                return self.otp.resend_otp(identifier, purpose)

            identifier = self._normalize_phone(payload.phone)
            return self.otp.resend_otp(identifier, purpose)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    def _issue_tokens(self, user: models.User) -> TokenBundle:
        access = create_access_token(str(user.id), user_plan=user.plan.value)
        refresh = create_refresh_token(str(user.id))
        expires_at = self._extract_expiry(access, TokenType.ACCESS)
        return TokenBundle(access, refresh, expires_at, user.id)

    @staticmethod
    def _extract_expiry(token: str, token_type: TokenType) -> datetime:
        payload = decode_token(token, expected_type=token_type)
        raw_exp = payload["exp"]
        if isinstance(raw_exp, (int, float)):
            return datetime.fromtimestamp(raw_exp, tz=timezone.utc)
        if isinstance(raw_exp, str):
            try:
                return datetime.fromisoformat(raw_exp)
            except ValueError:
                pass
        raise ValueError("Unable to determine token expiry")

    @staticmethod
    def _normalize_phone(phone: str) -> str:
        from app.utils.phone import normalize_phone

        sanitized = phone.strip().replace(" ", "")
        if not sanitized:
            raise ValueError("Phone number is required")
        return normalize_phone(sanitized)


def get_auth_service(db: Annotated[Session, Depends(get_db)]) -> AuthService:
    otp_service = OTPService()
    return AuthService(db, otp_service)
