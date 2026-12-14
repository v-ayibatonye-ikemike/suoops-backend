"""Strict, server-side access to live Ninja hosted identity verification."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import BaseModel, Field, StrictBool, ValidationError

from app.core.config import settings
from app.core.exceptions import SuoOpsException

logger = logging.getLogger(__name__)


class VerificationError(SuoOpsException):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message=message, code="PAY298", status_code=status_code)


def configured() -> bool:
    key = settings.NINJA_API_KEY or ""
    return bool(
        settings.NINJA_ENABLED and key.startswith("sk_") and not key.startswith("sk_sandbox_")
        and settings.NINJA_FLOW_ID and settings.NINJA_FLOW_ID.startswith("vf_")
        and settings.NINJA_WEBHOOK_SECRET and len(settings.NINJA_WEBHOOK_SECRET) >= 32
    )


class IdentityField(BaseModel):
    field: str
    match: str
    score: float = Field(ge=0, le=1, allow_inf_nan=False)


class IdentitySnapshot(BaseModel):
    id: str = Field(pattern=r"^vs_[A-Za-z0-9]+$")
    flow_id: str = Field(pattern=r"^vf_[A-Za-z0-9]+$")
    customer_ref: str
    sandbox: StrictBool
    status: Literal["pending", "opened", "id_submitted", "completed", "failed", "cancelled", "expired"]
    outcome: Literal[
        "verified", "review", "mismatch", "not_found", "underage", "face_mismatch", "liveness_failed",
    ] | None = None
    completed_at: datetime | None = None
    consent_at: datetime | None = None
    updated_at: datetime
    fields: list[IdentityField] = Field(default_factory=list)
    face_score: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    liveness_score: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)

    @property
    def submitted(self) -> bool:
        return bool(
            self.status == "id_submitted"
            or self.outcome is not None or self.fields
        )


class HostedLink(BaseModel):
    id: str = Field(pattern=r"^vs_[A-Za-z0-9]+$")
    url: str
    sandbox: StrictBool
    expires_at: datetime


class FlowRule(BaseModel):
    field: str
    match: str
    source: str
    required: StrictBool


class FlowRules(BaseModel):
    min_age: int = Field(ge=18, le=120)
    accept_score: float = Field(ge=0.9, le=1, allow_inf_nan=False)
    fields: list[FlowRule]


class IdentityFlow(BaseModel):
    id: str
    status: Literal["active"]
    sandbox: StrictBool
    id_types: list[str]
    rules: FlowRules
    selfie_required: StrictBool
    liveness_required: StrictBool
    selfie_threshold: float = Field(ge=85, le=100, allow_inf_nan=False)
    liveness_threshold: float = Field(ge=90, le=100, allow_inf_nan=False)
    global_aml: StrictBool
    local_aml: StrictBool

    def require_live_biometrics(self) -> None:
        fields = {rule.field: rule for rule in self.rules.fields}
        if (
            self.sandbox or self.id_types not in (["nin"], ["bvn"])
            or not self.selfie_required or not self.liveness_required
            or self.global_aml or self.local_aml
            or any(
                name not in fields or not fields[name].required
                or fields[name].source != "business" or fields[name].match not in {"exact", "exact_ci"}
                for name in ("first_name", "last_name")
            )
        ):
            raise VerificationError("The live identity flow is not configured for the required checks.", 503)


class NinjaIdentityClient:
    BASE = "https://api.ninja.boucloud.io"

    def _request(self, method: str, path: str, **kwargs) -> object:
        if not configured():
            raise VerificationError("Identity verification is awaiting provider activation. No charge was made.", 503)
        try:
            with httpx.Client(timeout=20, follow_redirects=False) as client:
                response = client.request(
                    method, self.BASE + path,
                    headers={"Authorization": f"Bearer {settings.NINJA_API_KEY}"},
                    **kwargs,
                )
                response.raise_for_status()
                if response.status_code == 204:
                    return None
                return response.json()
        except httpx.HTTPError as exc:
            logger.warning("Ninja identity request failed error=%s", type(exc).__name__)
            raise VerificationError(
                "The identity provider could not confirm the request. Please refresh its status.",
            ) from exc
        except ValueError as exc:
            logger.warning("Ninja identity returned invalid JSON")
            raise VerificationError("The identity provider returned an invalid response.") from exc

    def validate_flow(self, flow_id: str) -> IdentityFlow:
        data = self._request("GET", "/api/flows", params={"limit": 100})
        if not isinstance(data, list):
            raise VerificationError("The identity provider returned an invalid flow list.")
        matches = [item for item in data if isinstance(item, dict) and item.get("id") == flow_id]
        if len(matches) != 1:
            raise VerificationError("The configured identity flow could not be confirmed.", 503)
        try:
            flow = IdentityFlow.model_validate(matches[0])
        except ValidationError as exc:
            raise VerificationError("The identity flow does not meet the required verification rules.", 503) from exc
        flow.require_live_biometrics()
        return flow

    def create_link(self, reference: str, first_name: str, last_name: str) -> HostedLink:
        data = self._request(
            "POST", f"/api/flows/{settings.NINJA_FLOW_ID}/links",
            json={
                "customer_name": f"{first_name} {last_name}",
                "customer_ref": reference,
                "values": {"first_name": first_name, "last_name": last_name},
                "ttl_hours": 24,
                "send_email": False,
            },
        )
        try:
            link = HostedLink.model_validate(data)
        except ValidationError as exc:
            raise VerificationError("The identity provider did not return a valid verification link.") from exc
        parts = urlsplit(link.url)
        if (
            link.sandbox or parts.scheme != "https" or parts.netloc != "www.ninja.ng"
            or parts.path != "/kyc/" or not parse_qs(parts.query).get("t")
        ):
            raise VerificationError("The identity provider did not return a trusted live verification link.")
        return link

    def snapshot(self, provider_id: str) -> IdentitySnapshot:
        if not provider_id.startswith("vs_") or not provider_id.removeprefix("vs_").isalnum():
            raise VerificationError("Invalid identity verification reference.", 400)
        data = self._request("GET", f"/api/verifications/{provider_id}")
        if isinstance(data, dict) and "sandbox" not in data:
            # Live detail responses can omit this field. Live keys can also
            # read sandbox sessions, so corroborate the exact session first.
            reference = data.get("customer_ref")
            if data.get("id") != provider_id or not isinstance(reference, str) or not reference:
                raise VerificationError("The identity session could not be confirmed.")
            rows = self._request(
                "GET", "/api/verifications", params={"sandbox": "false", "customer_ref": reference, "limit": 100},
            )
            matches = [
                row for row in rows if isinstance(row, dict) and row.get("customer_ref") == reference
            ] if isinstance(rows, list) else []
            if (
                len(matches) != 1 or matches[0].get("id") != provider_id
                or matches[0].get("flow_id") != data.get("flow_id")
                or matches[0].get("sandbox", False) is not False
            ):
                raise VerificationError("The live identity session could not be confirmed.")
            data = {**data, "sandbox": False}
        try:
            return IdentitySnapshot.model_validate(data)
        except ValidationError:
            raise VerificationError("The identity result could not be validated.") from None

    def find_reference(self, reference: str) -> IdentitySnapshot | None:
        data = self._request(
            "GET", "/api/verifications", params={"customer_ref": reference, "sandbox": "false", "limit": 100},
        )
        if not isinstance(data, list):
            raise VerificationError("The identity provider returned an invalid session list.")
        matches = [item for item in data if isinstance(item, dict) and item.get("customer_ref") == reference]
        if not matches:
            return None
        if len(matches) != 1 or len(data) >= 100:
            raise VerificationError("Multiple identity sessions need support reconciliation.", 409)
        row = matches[0]
        if "sandbox" not in row and isinstance(row.get("id"), str):
            result = self.snapshot(row["id"])
            if (
                result.sandbox or result.customer_ref != reference
                or result.id != row["id"] or result.flow_id != row.get("flow_id")
            ):
                raise VerificationError("The recovered live identity session does not match.", 409)
            return result
        try:
            return IdentitySnapshot.model_validate(row)
        except ValidationError:
            raise VerificationError("The recovered identity session could not be validated.") from None

    def cancel(self, provider_id: str) -> None:
        if not provider_id.startswith("vs_") or not provider_id.removeprefix("vs_").isalnum():
            raise VerificationError("Invalid identity verification reference.", 400)
        self._request("POST", f"/api/verifications/{provider_id}/cancel")
