"""Admin announcements to businesses: rendering, audience and delivery.

The body is plain text: blank lines separate paragraphs, ``## `` starts a
heading, ``- `` starts a bullet and ``**text**`` is bold. Everything is escaped.
``{first_name}`` is replaced with the business owner's first name.
"""

from __future__ import annotations

import datetime as dt
import html
import logging
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.admin_models import Announcement
from app.models.models import EmailSuppression, User, UserEmailLog
from app.models.retention_models import MerchantLifecycle

_templates = Environment(
    loader=FileSystemLoader(str(Path(__file__).resolve().parents[2] / "templates" / "email")),
    autoescape=select_autoescape(["html"]),
)
logger = logging.getLogger(__name__)
_BOLD = re.compile(r"\*\*(.+?)\*\*")


def email_type(announcement_id: int, channel: str = "email") -> str:
    return f"announcement_{announcement_id}" if channel == "email" else f"wa_announcement_{announcement_id}"


def first_name(user: User | None) -> str:
    return (user.name or "").split()[0] if user and (user.name or "").strip() else "there"


def _inline(text: str) -> str:
    return _BOLD.sub(r"<strong>\1</strong>", html.escape(text))


def body_html(body: str, name: str) -> str:
    """Plain-text body -> simple, escaped email HTML."""
    out: list[str] = []
    for block in re.split(r"\n\s*\n", body.replace("{first_name}", name).strip()):
        lines = [line.rstrip() for line in block.strip().splitlines() if line.strip()]
        if not lines:
            continue
        if lines[0].startswith("## "):
            out.append(f'<h2 style="color:#0b3318;font-size:17px;margin:20px 0 8px;">{_inline(lines[0][3:])}</h2>')
            lines = lines[1:]
        bullets = [line for line in lines if line.lstrip().startswith("- ")]
        if lines and len(bullets) == len(lines):
            items = "".join(f'<li style="margin:0 0 6px;">{_inline(b.lstrip()[2:])}</li>' for b in bullets)
            out.append(f'<ul style="margin:0 0 16px;padding-left:20px;">{items}</ul>')
        elif lines:
            out.append(f'<p style="margin:0 0 16px;">{"<br>".join(_inline(line) for line in lines)}</p>')
    return "\n".join(out)


def body_text(body: str, name: str) -> str:
    return _BOLD.sub(r"\1", body.replace("{first_name}", name).replace("## ", "")).strip()


def render(a: Announcement, name: str, unsubscribe_url: str | None) -> tuple[str, str]:
    """(html, plain text) for one recipient."""
    page = _templates.get_template("announcement.html").render(
        headline=a.headline, body_html=body_html(a.body, name), cta_label=a.cta_label, cta_url=a.cta_url,
        unsubscribe_url=unsubscribe_url,
    )
    text = body_text(a.body, name)
    if a.cta_url and a.cta_label:
        text += f"\n\n{a.cta_label}: {a.cta_url}"
    if unsubscribe_url:
        text += f"\n\nStop business emails: {unsubscribe_url}"
    return page, text


def audience(db: Session):
    """Active businesses that can be emailed: not flagged or suspended, not opted out, not bounced."""
    opted_out = db.query(MerchantLifecycle.user_id).filter(MerchantLifecycle.email_opted_out.is_(True))
    suppressed = db.query(EmailSuppression.email)
    return db.query(User).filter(
        User.email.isnot(None), User.email != "",
        User.flagged_for_review.is_(False),
        or_(User.store_status.is_(None), User.store_status != "suspended"),
        User.id.notin_(opted_out),
        User.email.notin_(suppressed),
    )


def recipient_count(db: Session, announcement_id: int) -> int:
    already = db.query(UserEmailLog.user_id).filter(UserEmailLog.email_type == email_type(announcement_id))
    return audience(db).filter(User.id.notin_(already)).count()


def unsubscribe_url(user: User, now: dt.datetime) -> str:
    from app.services.merchant_retention import email_unsubscribe_token

    return f"{settings.BACKEND_URL.rstrip('/')}/ai/retention/unsubscribe?token={email_unsubscribe_token(user, now)}"


def deliver(db: Session, a: Announcement, batch: int = 50) -> dict[str, int]:
    """Send to everyone in the audience who hasn't had it yet. Safe to run again (resumes)."""
    from app.services.storefront_orders import whatsapp_if_open
    from app.utils.smtp import EmailOutcomeUnknown, send_email_with_fallback

    stats = {"email_sent": 0, "email_failed": 0, "whatsapp_sent": 0}
    sent_email = email_type(a.id)
    sent_wa = email_type(a.id, "whatsapp")
    last_id = 0
    while True:
        users = audience(db).filter(User.id > last_id).order_by(User.id).limit(batch).all()
        if not users:
            break
        done = {
            (row.user_id, row.email_type) for row in db.query(UserEmailLog.user_id, UserEmailLog.email_type).filter(
                UserEmailLog.user_id.in_([u.id for u in users]), UserEmailLog.email_type.in_((sent_email, sent_wa)),
            )
        }
        now = dt.datetime.now(dt.UTC)
        for user in users:
            last_id = user.id
            name = first_name(user)
            if (user.id, sent_email) not in done:
                page, text = render(a, name, unsubscribe_url(user, now))
                try:
                    accepted = send_email_with_fallback(user.email, a.subject, page, text,
                                                        unsubscribe_url=unsubscribe_url(user, now))
                except EmailOutcomeUnknown:
                    accepted = True
                except Exception:  # noqa: BLE001 - one bad address must not stop the run
                    logger.exception("Announcement %s email to user %s failed", a.id, user.id)
                    accepted = False
                if accepted:
                    db.add(UserEmailLog(user_id=user.id, email_type=sent_email))
                    stats["email_sent"] += 1
                else:
                    stats["email_failed"] += 1
            if (
                a.whatsapp_text and user.phone and user.phone_verified and (user.id, sent_wa) not in done
                and whatsapp_if_open(user.phone, a.whatsapp_text.replace("{first_name}", name))
            ):
                db.add(UserEmailLog(user_id=user.id, email_type=sent_wa))
                stats["whatsapp_sent"] += 1
        db.commit()
    return stats
