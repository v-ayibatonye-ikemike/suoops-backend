"""Tax profile & small business endpoints split from routes_tax.py for modularity.
Tax features require PRO plan.
"""

from decimal import Decimal
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.orm import Session

from app.api.routes_auth import get_current_user_id
from app.core.exceptions import ServiceUnavailableError
from app.db.session import get_db
from app.models.models import User
from app.models.tax_models import AnnualTaxIdentity
from app.services.fastcac_service import (
    verification_options,
    verify_business_cac,
)
from app.services.tax_identity import get_identity
from app.services.tax_service import TaxProfileService
from app.utils.feature_gate import require_plan_feature

router = APIRouter(prefix="/tax", tags=["tax-profile"])

Money = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2, allow_inf_nan=False)]
Year = Annotated[int, Query(ge=2020, le=2100)]


class IdentityUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity: Literal["individual", "sole_proprietor", "partnership", "ltd", "plc", "other", "unknown"] = "unknown"
    external_turnover: Money = Decimal(0)
    fixed_assets: Money | None = None
    professional_services: StrictBool | None = None
    declared_turnover: Money | None = None


@router.get("/identity")
def read_identity(year: Year, current_user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    return get_identity(db, current_user_id, year)


@router.put("/identity")
def update_identity(
    year: Year, data: IdentityUpdate,
    current_user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db),
):
    # Lock an existing parent even on first declaration for this year.
    db.query(User.id).filter_by(id=current_user_id).with_for_update().one()
    annual = db.get(AnnualTaxIdentity, (current_user_id, year))
    if annual is None:
        annual = AnnualTaxIdentity(user_id=current_user_id, year=year)
        db.add(annual)
    else:
        annual.confirmed_size = get_identity(db, current_user_id, year)["size"]
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(annual, field, value)
    db.flush()
    result = get_identity(db, current_user_id, year)
    if not annual.confirmed_size:
        annual.confirmed_size = result["size"]
    db.commit()
    return result


class TaxProfileUpdate(BaseModel):
    annual_turnover: Optional[Decimal] = Field(None, ge=0)
    fixed_assets: Optional[Decimal] = Field(None, ge=0)
    tin: Optional[str] = Field(None, max_length=20)
    vat_registration_number: Optional[str] = Field(None, max_length=20)
    vat_registered: Optional[bool] = None
    business_type: Optional[str] = Field(None, pattern="^(goods|services|mixed)$")
    vat_apply_to: Optional[str] = Field(None, pattern="^(all|selected)$")
    withholding_vat_applies: Optional[bool] = None


class VerificationConsentIn(BaseModel):
    consent: Literal[True]
    expected_fee_kobo: int = Field(..., ge=1)


class TINVerifyIn(VerificationConsentIn):
    tin: str = Field(..., min_length=1, max_length=20)


class CACVerifyIn(VerificationConsentIn):
    rc_number: str = Field(..., min_length=2, max_length=20, description="CAC/RC registration number")


class VerificationOptionOut(BaseModel):
    available: bool
    fee_kobo: int | None


class VerificationOptionsOut(BaseModel):
    provider: Literal["FastCAC"]
    tin: VerificationOptionOut
    cac: VerificationOptionOut


class VerificationResultOut(BaseModel):
    verified: bool
    verification_status: str
    charged_kobo: int
    registered_name: Optional[str] = None
    registry_status: Optional[str] = None
    message: str


@router.get("/profile")
def get_tax_profile(
    current_user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Get the user's included tax profile."""
    require_plan_feature(db, current_user_id, "tax_reports", "Tax Reports")
    try:
        service = TaxProfileService(db)
        return service.get_tax_summary(current_user_id)
    except Exception as e:  # pragma: no cover
        raise HTTPException(status_code=500, detail="Failed to fetch tax profile") from e


@router.post("/profile")
def update_tax_profile(
    data: TaxProfileUpdate,
    current_user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Update the user's included tax profile."""
    require_plan_feature(db, current_user_id, "tax_reports", "Tax Reports")
    try:
        service = TaxProfileService(db)
        service.update_profile(
            user_id=current_user_id,
            annual_turnover=data.annual_turnover,
            fixed_assets=data.fixed_assets,
            tin=data.tin,
            vat_registration_number=data.vat_registration_number,
            vat_registered=data.vat_registered,
            business_type=data.business_type,
            vat_apply_to=data.vat_apply_to,
            withholding_vat_applies=data.withholding_vat_applies,
        )
        return {"message": "Tax profile updated successfully", "summary": service.get_tax_summary(current_user_id)}
    except ValueError as ve:
        raise HTTPException(status_code=422, detail=str(ve))
    except Exception as e:  # pragma: no cover
        raise HTTPException(status_code=500, detail="Failed to update tax profile") from e


@router.get("/small-business-check")
def small_business_check(
    current_user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Check small-business eligibility."""
    require_plan_feature(db, current_user_id, "tax_reports", "Tax Reports")
    try:
        service = TaxProfileService(db)
        return service.check_small_business_eligibility(current_user_id)
    except Exception as e:  # pragma: no cover
        raise HTTPException(status_code=500, detail="Failed small business check") from e


@router.get("/compliance")
def tax_compliance(
    current_user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Get the user's tax compliance summary."""
    require_plan_feature(db, current_user_id, "tax_reports", "Tax Reports")
    try:
        service = TaxProfileService(db)
        summary = service.get_compliance_summary(current_user_id)
        service.update_compliance_check(current_user_id)
        return summary
    except Exception as e:  # pragma: no cover
        raise HTTPException(status_code=500, detail="Failed compliance summary") from e


@router.post("/profile/verify-tin", response_model=VerificationResultOut)
def verify_tin(
    data: TINVerifyIn,
    current_user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Compatibility endpoint: registration-only lookups never verify Tax IDs."""
    raise ServiceUnavailableError(
        "Tax ID verification",
        reason="Only CAC registration-record lookup is offered. No Tax ID lookup or wallet charge was made.",
    )


@router.post("/profile/verify-cac", response_model=VerificationResultOut)
def verify_cac(
    data: CACVerifyIn,
    current_user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Find an exact CAC register/number match, without checking tax or ownership."""
    try:
        result = verify_business_cac(
            db, current_user_id, data.rc_number,
            consent=data.consent, expected_fee_kobo=data.expected_fee_kobo,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    return VerificationResultOut(
        verified=result.profile.cac_verified,
        verification_status=result.profile.verification_status,
        charged_kobo=result.charged_kobo,
        registered_name=result.profile.cac_registered_name,
        registry_status=result.registry_status,
        message=(
            f"CAC registration record found via FastCAC (registry status: {result.registry_status})."
            if result.charged_kobo else "CAC registration already verified. No charge."
        ),
    )


@router.get("/profile/verification-options", response_model=VerificationOptionsOut)
def get_verification_options(
    current_user_id: int = Depends(get_current_user_id),
):
    """Read current availability and approved customer fees before giving consent."""
    return verification_options()
