"""Admin announcements to businesses: rendering, audience and delivery.

The body is plain text: blank lines separate paragraphs, ``## `` starts a
heading, ``- `` starts a bullet, ``**text**`` is bold, web addresses become
links and ``[text](https://...)`` is a named link. Everything else is escaped.
Placeholders such as ``{first_name}``, ``{business_name}`` and ``{store_link}``
are filled in per business (spaces instead of underscores also work).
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

logger = logging.getLogger(__name__)

SENDER_NAME = "Tonye from SuoOps"
REPLY_TO = "support@suoops.com"
SAMPLE = {"first_name": "Ada", "business_name": "Ada's Cakes", "store_link": "https://suoops.com/store/adas-cakes"}

_templates = Environment(
    loader=FileSystemLoader(str(Path(__file__).resolve().parents[2] / "templates" / "email")),
    autoescape=select_autoescape(["html"]),
)
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_PLACEHOLDER = re.compile(r"\{\s*(first[\s_-]*name|name|business[\s_-]*name|store[\s_-]*link)\s*\}", re.IGNORECASE)
_PLACEHOLDER_KEYS = {"firstname": "first_name", "name": "first_name", "businessname": "business_name",
                     "storelink": "store_link"}
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)|(https?://[^\s<>()]*[^\s<>().,;:!?'\"])")
_LINK_STYLE = "color:#0b7a43;font-weight:600;text-decoration:underline;"


def email_type(announcement_id: int, channel: str = "email") -> str:
    return f"announcement_{announcement_id}" if channel == "email" else f"wa_announcement_{announcement_id}"


def first_name(user: User | None) -> str:
    return (user.name or "").split()[0] if user and (user.name or "").strip() else "there"


def recipient_values(user: User) -> dict[str, str]:
    base = (settings.FRONTEND_URL or "https://suoops.com").rstrip("/")
    slug = getattr(user, "storefront_slug", None)
    return {
        "first_name": first_name(user),
        "business_name": (user.business_name or "").strip() or "your business",
        "store_link": f"{base}/store/{slug}" if slug else f"{base}/dashboard/settings#storefront",
    }


def personalize(text: str | None, values: dict[str, str]) -> str:
    def fill(match: re.Match[str]) -> str:
        return values[_PLACEHOLDER_KEYS[re.sub(r"[\s_-]", "", match.group(1).lower())]]

    return _PLACEHOLDER.sub(fill, text or "")


def _inline(text: str) -> str:
    out, last = [], 0
    for match in _LINK.finditer(text):
        out.append(_BOLD.sub(r"<strong>\1</strong>", html.escape(text[last:match.start()])))
        label, url = (match.group(1), match.group(2)) if match.group(2) else (match.group(3), match.group(3))
        out.append(f'<a href="{html.escape(url)}" style="{_LINK_STYLE}">{html.escape(label)}</a>')
        last = match.end()
    out.append(_BOLD.sub(r"<strong>\1</strong>", html.escape(text[last:])))
    return "".join(out)


def body_html(body: str) -> str:
    """Plain-text body (already personalised) -> simple, escaped email HTML."""
    out: list[str] = []
    for block in re.split(r"\n\s*\n", body.strip()):
        lines = [line.rstrip() for line in block.strip().splitlines() if line.strip()]
        if not lines:
            continue
        if lines[0].startswith("## "):
            out.append(f'<h2 style="color:#0b3318;font-size:18px;line-height:1.35;margin:28px 0 10px;">'
                       f"{_inline(lines[0][3:])}</h2>")
            lines = lines[1:]
        bullets = [line for line in lines if line.lstrip().startswith("- ")]
        if lines and len(bullets) == len(lines):
            items = "".join(f'<li style="margin:0 0 8px;">{_inline(b.lstrip()[2:])}</li>' for b in bullets)
            out.append(f'<ul style="margin:0 0 16px;padding-left:20px;">{items}</ul>')
        elif lines:
            out.append(f'<p style="margin:0 0 16px;">{"<br>".join(_inline(line) for line in lines)}</p>')
    return "\n".join(out)


def body_text(body: str) -> str:
    text = _LINK.sub(lambda m: f"{m.group(1)}: {m.group(2)}" if m.group(2) else m.group(3), body)
    return _BOLD.sub(r"\1", text.replace("## ", "")).strip()


def _preheader(body: str) -> str:
    """Inbox preview line: the first real paragraph after the greeting."""
    for block in re.split(r"\n\s*\n", body.strip()):
        line = " ".join(block.split())
        if line and not line.startswith(("## ", "- ")) and not re.match(r"(hi|hello|dear)\b", line, re.IGNORECASE):
            text = body_text(line)
            return text if len(text) <= 140 else text[:137].rstrip() + "..."
    return ""


def render(a: Announcement, values: dict[str, str], unsubscribe_url: str | None) -> tuple[str, str, str]:
    """(subject, html, plain text) for one recipient."""
    body = personalize(a.body, values)
    headline = personalize(a.headline, values)
    page = _templates.get_template("announcement.html").render(
        headline=headline, preheader=_preheader(body), body_html=body_html(body),
        cta_label=a.cta_label, cta_url=a.cta_url, unsubscribe_url=unsubscribe_url,
    )
    text = body_text(body)
    if a.cta_url and a.cta_label:
        text += f"\n\n{a.cta_label}: {a.cta_url}"
    if unsubscribe_url:
        text += f"\n\nStop business emails: {unsubscribe_url}"
    return personalize(a.subject, values), page, text


def send_email(to_email: str, subject: str, page: str, text: str, unsubscribe_url: str | None = None) -> bool:
    from app.utils.smtp import send_email_with_fallback

    return send_email_with_fallback(to_email, subject, page, text, unsubscribe_url=unsubscribe_url,
                                    from_name=SENDER_NAME, reply_to=REPLY_TO)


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
    from app.utils.smtp import EmailOutcomeUnknown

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
            values = recipient_values(user)
            if (user.id, sent_email) not in done:
                link = unsubscribe_url(user, now)
                subject, page, text = render(a, values, link)
                try:
                    accepted = send_email(user.email, subject, page, text, unsubscribe_url=link)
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
                and whatsapp_if_open(user.phone, personalize(a.whatsapp_text, values))
            ):
                db.add(UserEmailLog(user_id=user.id, email_type=sent_wa))
                stats["whatsapp_sent"] += 1
        db.commit()
    return stats
