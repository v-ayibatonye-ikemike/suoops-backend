"""Write, preview, test and send announcements to businesses from the admin dashboard."""

from __future__ import annotations

from urllib.parse import urlparse

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.api.rate_limit import limiter
from app.api.routes_admin import _require_super_admin
from app.api.routes_admin_auth import get_current_admin
from app.core.audit import log_audit_event
from app.db.session import get_db
from app.models.admin_models import AdminUser, Announcement
from app.services import announcements

router = APIRouter(prefix="/admin/announcements", tags=["admin"])
public_router = APIRouter(prefix="/public/announcement-images", tags=["public"])
MAX_IMAGE_BYTES = 5 * 1024 * 1024


class AnnouncementIn(BaseModel):
    subject: str = Field(min_length=3, max_length=150, pattern=r"^[^\r\n]+$")
    headline: str = Field(min_length=3, max_length=120, pattern=r"^[^\r\n]+$")
    body: str = Field(min_length=10, max_length=8000)
    cta_label: str | None = Field(default=None, max_length=40)
    cta_url: str | None = Field(default=None, max_length=300)
    whatsapp_text: str | None = Field(default=None, max_length=1000)

    @field_validator("cta_url")
    @classmethod
    def https_suoops(cls, value: str | None) -> str | None:
        if not value:
            return None
        url = urlparse(value)
        host = (url.hostname or "").lower()
        if url.scheme != "https" or not (host == "suoops.com" or host.endswith(".suoops.com")):
            raise ValueError("Button links must be https://suoops.com pages.")
        return value


    @field_validator("body")
    @classmethod
    def uploaded_images(cls, value: str) -> str:
        if announcements.unsupported_images(value):
            raise ValueError("Add images with the Add image button, and describe each one between the [ ] brackets.")
        return value


def _out(db: Session, a: Announcement) -> dict:
    return {
        "id": a.id, "subject": a.subject, "headline": a.headline, "body": a.body,
        "cta_label": a.cta_label, "cta_url": a.cta_url, "whatsapp_text": a.whatsapp_text,
        "status": a.status, "stats": a.stats or {}, "created_by_email": a.created_by_email,
        "sent_by_email": a.sent_by_email, "created_at": a.created_at.isoformat(),
        "sent_at": a.sent_at.isoformat() if a.sent_at else None,
        "recipients": announcements.recipient_count(db, a.id) if a.status != "sent" else 0,
    }


def _get(db: Session, announcement_id: int) -> Announcement:
    a = db.get(Announcement, announcement_id)
    if a is None:
        raise HTTPException(404, "Announcement not found")
    return a


@router.get("")
def list_announcements(db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> list[dict]:
    rows = db.query(Announcement).order_by(Announcement.id.desc()).limit(20).all()
    return [_out(db, a) for a in rows]


@router.post("", status_code=201)
def create_announcement(
    payload: AnnouncementIn, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin),
) -> dict:
    a = Announcement(**payload.model_dump(), created_by_email=admin.email, stats={})
    db.add(a)
    db.commit()
    return _out(db, a)


@router.post("/images", status_code=201)
@limiter.limit("30/hour")
def upload_image(
    request: Request, file: UploadFile = File(...), admin: AdminUser = Depends(get_current_admin),
) -> dict:
    content = file.file.read(MAX_IMAGE_BYTES + 1)
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "Images must be 5MB or smaller.")
    try:
        return {"url": announcements.store_image(content)}
    except ValueError as exc:
        raise HTTPException(400, "Use a PNG, JPG or WEBP image.") from exc


@public_router.get("/{name}")
def announcement_image(name: str) -> Response:
    """Permanent address: emails are opened long after a signed storage link would expire."""
    image = announcements.load_image(name)
    if image is None:
        raise HTTPException(404, "Image not found")
    return Response(image[0], media_type=image[1], headers={
        "Cache-Control": "public, max-age=31536000, immutable", "X-Robots-Tag": "noindex",
    })


@router.put("/{announcement_id}")
def update_announcement(
    announcement_id: int, payload: AnnouncementIn,
    db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin),
) -> dict:
    a = _get(db, announcement_id)
    if a.status != "draft":
        raise HTTPException(409, "This announcement has been sent. Create a new one to change it.")
    for key, value in payload.model_dump().items():
        setattr(a, key, value)
    db.commit()
    return _out(db, a)


@router.get("/{announcement_id}/preview")
def preview(announcement_id: int, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> dict:
    a = _get(db, announcement_id)
    subject, page, text = announcements.render(
        a, announcements.SAMPLE, "https://api.suoops.com/ai/retention/unsubscribe?token=preview")
    whatsapp = announcements.personalize(a.whatsapp_text, announcements.SAMPLE)
    return {"subject": subject, "html": page, "text": text, "whatsapp": whatsapp or None}


@router.post("/{announcement_id}/test")
@limiter.limit("10/hour")
def send_test(
    request: Request, announcement_id: int,
    db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin),
) -> dict:
    a = _get(db, announcement_id)
    values = {**announcements.SAMPLE, "first_name": (admin.name or "there").split()[0]}
    subject, page, text = announcements.render(a, values, None)
    if not announcements.send_email(admin.email, f"[Test] {subject}", page, text):
        raise HTTPException(502, "The test email couldn't be sent. Check email settings.")
    return {"sent_to": admin.email}


class SendIn(BaseModel):
    confirm_recipients: int = Field(ge=0)


@router.post("/{announcement_id}/send")
@limiter.limit("5/hour")
def send(
    request: Request, announcement_id: int, payload: SendIn,
    db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin),
) -> dict:
    """Start delivery. The admin confirms the recipient count they saw, so a stale page can't mass-send."""
    from app.workers.tasks.announcement_tasks import send_admin_announcement

    _require_super_admin(admin)
    a = _get(db, announcement_id)
    if a.status == "sent":
        raise HTTPException(409, "This announcement has already been sent.")
    count = announcements.recipient_count(db, a.id)
    if payload.confirm_recipients != count:
        raise HTTPException(409, f"The audience changed to {count} businesses. Check and confirm again.")
    a.status = "sending"
    a.sent_by_email = admin.email
    db.commit()
    log_audit_event("admin.announcement.send", user_id=admin.id, announcement_id=a.id, recipients=count)
    send_admin_announcement.delay(a.id)
    return _out(db, a)
