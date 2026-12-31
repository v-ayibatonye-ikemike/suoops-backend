"""Owner email preferences (the evening recap) and its one-click unsubscribe link."""

from html import escape

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.api.dependencies import AdminUserDep, CurrentUserDep, DataOwnerDep, DbDep
from app.core.audit import log_audit_event
from app.models.models import User
from app.services import business_recap

router = APIRouter(prefix="/users/me/email-preferences", tags=["users"])
public_router = APIRouter(prefix="/public/email", tags=["public"])

_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}
_PAGE = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title></head>'
    '<body style="margin:0;background:#F2F6F3;color:#10231C;'
    'font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif">'
    '<main style="max-width:480px;margin:48px auto;padding:28px;background:#fff;border-radius:16px">'
    '<p style="margin:0 0 16px;font-weight:800;font-size:20px;color:#0B3B2E">'
    'Suo<span style="color:#16B364">Ops</span></p>'
    "{body}</main></body></html>"
)


class EmailPreferencesIn(BaseModel):
    daily_recap_enabled: bool


def _payload(user: User, can_edit: bool) -> dict:
    return {
        "daily_recap_enabled": bool(user.daily_summary_email_enabled),
        "email_available": bool(user.email),
        "can_edit": can_edit,
    }


@router.get("")
def get_email_preferences(current_user_id: CurrentUserDep, data_owner_id: DataOwnerDep, db: DbDep):
    user = db.get(User, data_owner_id)
    if user is None:
        raise HTTPException(404, "Business not found")
    return _payload(user, current_user_id == data_owner_id)


@router.patch("")
def update_email_preferences(
    payload: EmailPreferencesIn, admin_user_id: AdminUserDep, data_owner_id: DataOwnerDep, db: DbDep
):
    if admin_user_id != data_owner_id:
        raise HTTPException(403, "Only the business owner can change the evening recap")
    user = db.get(User, data_owner_id)
    if user is None:
        raise HTTPException(404, "Business not found")
    user.daily_summary_email_enabled = payload.daily_recap_enabled
    db.commit()
    log_audit_event("email_preferences.daily_recap", user_id=admin_user_id, enabled=payload.daily_recap_enabled)
    return _payload(user, True)


@public_router.get("/daily-recap/unsubscribe", response_class=HTMLResponse)
def confirm_daily_recap_unsubscribe(token: str = Query(min_length=1, max_length=2000)):
    # A confirm button (not a GET side effect) so link scanners can't unsubscribe people.
    body = (
        '<h1 style="font-size:22px;margin:0 0 8px">Stop the evening recap?</h1>'
        '<p style="color:#5B6B64;line-height:1.5">You’ll stop getting the daily and weekly business recap. '
        "Invoices, receipts, payment alerts and login codes are not affected.</p>"
        f'<form method="post" action="?token={escape(token, quote=True)}">'
        '<button type="submit" style="margin-top:12px;padding:12px 20px;border:0;border-radius:10px;'
        'background:#0B3B2E;color:#fff;font-size:16px;font-weight:700;cursor:pointer">Stop the recap</button></form>'
    )
    return HTMLResponse(_PAGE.format(title="Stop the SuoOps recap", body=body), headers=_NO_STORE)


@public_router.post("/daily-recap/unsubscribe", response_class=HTMLResponse)
def unsubscribe_daily_recap(db: DbDep, token: str = Query(min_length=1, max_length=2000)):
    """Handles the confirm button and RFC 8058 one-click (List-Unsubscribe-Post) requests."""
    try:
        user = business_recap.unsubscribe(db, token)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    log_audit_event("email_preferences.daily_recap", user_id=user.id, enabled=False, source="unsubscribe_link")
    body = (
        '<h1 style="font-size:22px;margin:0 0 8px">Recap stopped</h1>'
        '<p style="color:#5B6B64;line-height:1.5">You won’t get the evening recap anymore. '
        "Invoices, receipts and payment alerts still arrive as usual.</p>"
        f'<p><a href="{escape(business_recap.settings_url(), quote=True)}" style="color:#0E8A4C;font-weight:700">'
        "Turn it back on in email settings</a></p>"
    )
    return HTMLResponse(_PAGE.format(title="Recap stopped", body=body), headers=_NO_STORE)
