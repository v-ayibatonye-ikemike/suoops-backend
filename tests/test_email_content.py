from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.utils.email_content import add_html_alternative, render_email_html


class ParsedEmail(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.text = []
        self.tags = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag == "a":
            self.links.append(dict(attrs)["href"])

    def handle_data(self, data):
        self.text.append(data)


@pytest.mark.parametrize(
    ("url", "label"),
    [
        ("https://suoops.com/dashboard", "Open your dashboard"),
        ("https://suoops.com/pay/INV-123", "View invoice and payment details"),
        ("https://suoops.com/dashboard/inventory", "Manage inventory"),
        ("https://wa.me/2348106865807?text=Hi", "Open WhatsApp"),
        ("https://files.example.test/invoice.pdf?signature=long", "Open link on files.example.test"),
    ],
)
def test_standalone_urls_use_clear_labels_without_changing_destinations(url, label):
    parsed = ParsedEmail(render_email_html("Business update", f"Hi Owner,\n\n{url}"))
    assert parsed.links == [url]
    assert label in "".join(parsed.text)
    assert url not in "".join(parsed.text)


def test_signed_links_and_untrusted_text_are_escaped_without_losing_query_parameters():
    url = "https://api.suoops.com/ai/retention/unsubscribe?token=" + "a" * 800 + "&source=email"
    html = render_email_html('<img src=x onerror="bad">', f"<script>alert('bad')</script>\n\nStop these emails: {url}")
    parsed = ParsedEmail(html)
    assert parsed.links == [url]
    assert "script" not in parsed.tags
    assert "img" not in parsed.tags
    assert "<script>" in "".join(parsed.text)
    assert "Unsubscribe from business updates" in "".join(parsed.text)
    assert "a" * 800 not in "".join(parsed.text)
    assert 'name="viewport"' in html
    assert "min-height:44px" not in html  # Unsubscribe stays a quiet text link.


def test_inline_links_preserve_surrounding_text_and_punctuation():
    parsed = ParsedEmail(render_email_html(
        "Update",
        "Review (https://suoops.com/dashboard). Then visit https://suoops.com/dashboard/inventory!",
    ))
    assert parsed.links == ["https://suoops.com/dashboard", "https://suoops.com/dashboard/inventory"]
    assert "Review (Open your dashboard). Then visit Manage inventory!" in "".join(parsed.text)


@pytest.mark.parametrize("url", ["https://[broken-host/path", "https://?missing-host"])
def test_malformed_links_do_not_prevent_email_delivery(url, caplog):
    parsed = ParsedEmail(render_email_html("Update", f"Check {url} then https://suoops.com/dashboard"))
    assert parsed.links == ["https://suoops.com/dashboard"]
    assert url in "".join(parsed.text)
    assert "Invalid URL in email body; preserving it as plain text" in caplog.text


def test_explicit_action_label_becomes_a_touch_friendly_button():
    html = render_email_html("Update", "Review your business priorities: https://suoops.com/dashboard")
    parsed = ParsedEmail(html)
    assert "Review your business priorities" in "".join(parsed.text)
    assert "min-height:44px" in html


@pytest.mark.parametrize("multipart", [False, True])
def test_plain_body_and_headers_are_preserved_and_html_is_added_only_once(multipart):
    plain = "Amount: \u20a6100\n\nhttps://suoops.com/pay/INV-123"
    message = MIMEMultipart("alternative") if multipart else MIMEText(plain, "plain", "utf-8")
    if multipart:
        message.attach(MIMEText(plain, "plain", "utf-8"))
    message["Subject"] = "Invoice"
    message["To"] = "owner@example.test"
    message["List-Unsubscribe"] = "<https://suoops.com/unsubscribe/test>"
    add_html_alternative(message)
    first = message.as_bytes()
    add_html_alternative(message)
    assert message.as_bytes() == first
    assert message.get_content_type() == "multipart/alternative"
    assert message["To"] == "owner@example.test"
    assert message["List-Unsubscribe"] == "<https://suoops.com/unsubscribe/test>"
    parts = [part for part in message.walk() if not part.is_multipart()]
    assert [part.get_content_type() for part in parts] == ["text/plain", "text/html"]
    assert parts[0].get_payload(decode=True).decode("utf-8") == plain


def test_mixed_attachments_stay_outside_alternative_body():
    message = MIMEMultipart("mixed")
    message["Subject"] = "Invoice"
    message.attach(MIMEText("View: https://suoops.com/pay/INV-123", "plain"))
    attachment = MIMEApplication(b"%PDF-invoice", _subtype="pdf")
    attachment.add_header("Content-Disposition", "attachment", filename="Invoice.pdf")
    message.attach(attachment)
    add_html_alternative(message)
    body, attached = message.get_payload()
    assert body.get_content_type() == "multipart/alternative"
    assert attached is attachment
    assert attached.get_payload(decode=True) == b"%PDF-invoice"


def test_existing_html_design_is_not_rewritten():
    message = MIMEMultipart("alternative")
    message.attach(MIMEText("Open: https://suoops.com/dashboard", "plain"))
    message.attach(MIMEText('<p>Our existing design</p><a href="https://suoops.com">Dashboard</a>', "html"))
    original = message.as_bytes()
    add_html_alternative(message)
    assert message.as_bytes() == original


def test_team_invitation_hides_token_in_both_html_links():
    templates = Path(__file__).resolve().parents[1] / "templates" / "email"
    env = Environment(loader=FileSystemLoader(templates), autoescape=select_autoescape(["html"]))
    url = "https://suoops.com/team/accept?token=invitation-token&source=email"
    html = env.get_template("team_invitation.html").render(accept_url=url)
    parsed = ParsedEmail(html)
    assert parsed.links.count(url) == 2
    assert "invitation-token" not in "".join(parsed.text)
    assert "Open your team invitation" in "".join(parsed.text)
