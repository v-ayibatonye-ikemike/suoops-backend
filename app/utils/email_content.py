"""Readable HTML alternatives for emails that only supply plain text."""

from __future__ import annotations

import logging
import re
from copy import copy
from email.message import Message
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_URL = re.compile(r"https?://[^\s<>\"']+")
_LINK_STYLE = "color:#0f766e;text-decoration:underline;overflow-wrap:anywhere;"
_BUTTON_STYLE = (
    "display:inline-block;background:#0f766e;color:#ffffff;text-decoration:none;"
    "padding:12px 20px;min-height:44px;box-sizing:border-box;border-radius:8px;"
    "font-weight:600;max-width:100%;"
)


def _link_label(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
        if not parsed.hostname:
            raise ValueError("URL has no host")
    except ValueError:
        logger.warning("Invalid URL in email body; preserving it as plain text")
        return None
    if parsed.hostname == "wa.me":
        return "Open WhatsApp"
    if parsed.hostname in {"suoops.com", "api.suoops.com", "support.suoops.com"}:
        if parsed.path.endswith("/unsubscribe"):
            return "Unsubscribe from business updates"
        if parsed.path.startswith("/pay/"):
            return "View invoice and payment details"
        for path, label in (
            ("/dashboard/collections", "Review collections"),
            ("/dashboard/inventory", "Manage inventory"),
            ("/dashboard/settings", "Manage account settings"),
            ("/dashboard/invoices", "View invoices"),
            ("/dashboard/tax", "View tax reports"),
            ("/dashboard", "Open your dashboard"),
        ):
            if parsed.path == path or parsed.path.startswith(f"{path}/"):
                return label
    return f"Open link on {parsed.hostname}"


def _render_line(line: str) -> str:
    fragments = []
    position = 0
    for match in _URL.finditer(line):
        url = match.group().rstrip(".,;!")
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        prefix = line[position:match.start()]
        suffix = line[match.start() + len(url):]
        standalone = position == 0 and not suffix.strip() and (
            not prefix.strip() or prefix.rstrip().endswith(":")
        )
        label = _link_label(url)
        if label is None:
            continue
        unsubscribe = label == "Unsubscribe from business updates"
        if standalone and prefix.strip() and not unsubscribe:
            label = prefix.strip().removesuffix(":")
        else:
            fragments.append(escape(prefix))
        style = _BUTTON_STYLE if standalone and not unsubscribe else _LINK_STYLE
        fragments.append(f'<a href="{escape(url, quote=True)}" style="{style}">{escape(label)}</a>')
        position = match.start() + len(url)
    fragments.append(escape(line[position:]))
    return "".join(fragments)


def render_email_html(subject: str, plain_body: str) -> str:
    paragraphs = "\n".join(
        '<p style="margin:0 0 20px;">'
        + "<br>".join(_render_line(line) for line in paragraph.splitlines())
        + "</p>"
        for paragraph in re.split(r"\n\s*\n", plain_body.replace("\r\n", "\n").strip())
        if paragraph.strip()
    )
    title = escape(subject)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title}</title></head>"
        '<body style="margin:0;background:#f4f6f8;font-family:Arial,sans-serif;color:#1e293b;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        '<td align="center" style="padding:24px 12px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:560px;background:#ffffff;border-radius:12px;">'
        '<tr><td style="padding:24px;border-bottom:1px solid #e2e8f0;">'
        '<span style="font-size:20px;font-weight:700;color:#0f766e;">SuoOps</span></td></tr>'
        '<tr><td style="padding:24px;font-size:16px;line-height:1.6;overflow-wrap:anywhere;">'
        f'<h1 style="margin:0 0 24px;font-size:22px;line-height:1.3;">{title}</h1>'
        f"{paragraphs}</td></tr></table></td></tr></table></body></html>"
    )


def add_html_alternative(message: Message) -> None:
    """Preserve existing HTML, headers and attachments; enrich plain-only MIME."""
    if any(
        part.get_content_type() == "text/html" and part.get_content_disposition() != "attachment"
        for part in message.walk()
    ):
        return
    if message.get_content_type() == "text/plain" and message.get_content_disposition() != "attachment":
        plain = copy(message)
        for header in list(plain.keys()):
            if not header.lower().startswith("content-"):
                del plain[header]
        message.set_type("multipart/alternative")
        message.del_param("charset")
        if message.get("Content-Transfer-Encoding"):
            del message["Content-Transfer-Encoding"]
        message.set_payload([plain])
    for container in message.walk():
        parts = container.get_payload()
        if not isinstance(parts, list):
            continue
        for index, part in enumerate(parts):
            if part.get_content_type() != "text/plain" or part.get_content_disposition() == "attachment":
                continue
            content = part.get_payload(decode=True)
            if not isinstance(content, bytes):
                raise ValueError("Email text part has no encoded content")
            plain_body = content.decode(part.get_content_charset() or "utf-8")
            html = MIMEText(render_email_html(str(message.get("Subject", "")), plain_body), "html", "utf-8")
            if container.get_content_subtype() == "alternative":
                container.set_payload([*parts, html])
            else:
                alternative = MIMEMultipart("alternative")
                alternative.attach(part)
                alternative.attach(html)
                parts[index] = alternative
            return
