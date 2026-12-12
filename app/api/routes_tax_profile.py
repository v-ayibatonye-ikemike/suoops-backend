"""Tax profile & small business endpoints split from routes_tax.py for modularity.
Tax features require PRO plan.
"""

from decimal import Decimal
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.routes_auth import get_current_user_id
from app.db.session import get_db
from app.services.tax_service import TaxProfileService
from app.services.youverify_service import (
    verification_options,
    verify_business_cac,
    verify_business_tin,
)
from app.utils.feature_gate import require_plan_feature

router = APIRouter(prefix="/tax", tags=["tax-profile"])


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
    provider: Literal["Youverify"]
    tin: VerificationOptionOut
    cac: VerificationOptionOut


class VerificationResultOut(BaseModel):
    verified: bool
    verification_status: str
    charged_kobo: int
    registered_name: Optional[str] = None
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
    """Verify the saved Tax ID via Youverify with consent and the quoted wallet fee.

    Confirmed matches are charged atomically. Already-verified identifiers are
    returned without another lookup or charge. This metered action is not plan-gated.
    """
    try:
        result = verify_business_tin(
            db, current_user_id, data.tin,
            consent=data.consent, expected_fee_kobo=data.expected_fee_kobo,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    return VerificationResultOut(
        verified=result.profile.tin_verified,
        verification_status=result.profile.verification_status,
        charged_kobo=result.charged_kobo,
        message="Tax ID verified via Youverify." if result.charged_kobo else "Tax ID already verified. No charge.",
    )


@router.post("/profile/verify-cac", response_model=VerificationResultOut)
def verify_cac(
    data: CACVerifyIn,
    current_user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Verify CAC registration via Youverify with consent and the quoted wallet fee.

    Registration verification does not establish VAT registration or tax compliance.
    """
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
        message=(
            "CAC registration verified via Youverify."
            if result.charged_kobo else "CAC registration already verified. No charge."
        ),
    )


@router.get("/profile/verification-options", response_model=VerificationOptionsOut)
def get_verification_options(
    current_user_id: int = Depends(get_current_user_id),
):
    """Read current availability and approved customer fees before giving consent."""
    return verification_options()
