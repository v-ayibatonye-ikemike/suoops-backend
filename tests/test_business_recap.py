"""Evening recap / Monday catch-up: who gets it, what it says, and how to stop it."""

from __future__ import annotations

import datetime as dt
import email
import itertools
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app.core.config import settings
from app.core.security import create_access_token
from app.models import models
from app.models.job_models import JobCard
from app.models.team_models import Team, TeamMember, TeamRole
from app.services import business_recap as br
from app.workers.tasks import messaging_tasks as mt

UTC = dt.UTC
# 19:00 WAT on a Wednesday.
NOW = dt.datetime(2026, 3, 4, 18, 0, tzinfo=UTC)
_n = itertools.count(1)


def _user(db, **kw):
    n = next(_n)
    values = {
        "phone": f"+23480300{n:05d}",
        "email": f"owner{n}@example.com",
        "name": "Chioma Okafor",
        "business_name": "Chioma Styles",
        "account_number": "0123456789",
    }
    values.update(kw)
    user = models.User(**values)
    db.add(user)
    db.commit()
    return user


def _invoice(db, user, *, name="Bola", amount=20000, status="pending", invoice_type="revenue", **kw):
    n = next(_n)
    customer = models.Customer(name=name, phone=f"+23481100{n:05d}")
    db.add(customer)
    db.flush()
    invoice = models.Invoice(
        invoice_id=f"INV-R{n:05d}",
        issuer_id=user.id,
        customer_id=customer.id,
        amount=amount,
        status=status,
        invoice_type=invoice_type,
        created_at=kw.pop("created_at", NOW - dt.timedelta(hours=2)),
        **kw,
    )
    db.add(invoice)
    db.commit()
    return invoice


def _request(db, user, *, name="Ngozi", status="pending", **kw):
    req = models.StorefrontRequest(
        user_id=user.id,
        customer_name=name,
        amount=Decimal("15000"),
        lines=[],
        status=status,
        created_at=kw.pop("created_at", NOW - dt.timedelta(hours=3)),
        **kw,
    )
    db.add(req)
    db.commit()
    return req


def _recaps(db, period="day", now=NOW):
    return {user.id: recap for user, _facts, recap in br.recaps(db, period, now)}


# ── Who gets it ──────────────────────────────────────────────────────


def test_quiet_day_is_skipped_but_any_real_signal_sends(db_session):
    quiet = _user(db_session)
    _invoice(db_session, quiet, status="paid", paid_at=NOW - dt.timedelta(days=3))  # not today
    _invoice(db_session, quiet, due_date=NOW + dt.timedelta(days=5))  # open but not overdue
    sold = _user(db_session)
    _invoice(db_session, sold, status="paid", paid_at=NOW - dt.timedelta(hours=1))
    booked = _user(db_session)
    _request(
        db_session,
        booked,
        status="invoiced",
        duration_minutes=60,
        needed_by=dt.datetime(2026, 3, 5, 9, 30, tzinfo=UTC),
        created_at=NOW - dt.timedelta(days=4),
    )

    sent = _recaps(db_session)
    assert quiet.id not in sent
    assert sold.id in sent and sent[sold.id].cash_in == 20000
    assert booked.id in sent
    assert sent[booked.id].needs_you[0].title == "Ngozi is booked tomorrow"
    assert sent[booked.id].needs_you[0].detail == "At 10:30 AM"


def test_rolling_24h_window_catches_last_evening_and_compares_equal_lengths(db_session):
    user = _user(db_session)
    # 20:00 WAT yesterday: after the last 19:00 recap, so it must be in tonight's.
    _invoice(db_session, user, amount=5000, status="paid", paid_at=dt.datetime(2026, 3, 3, 19, 0, tzinfo=UTC))
    # The 24 hours before that (yesterday 11:00 WAT) is the comparison.
    _invoice(db_session, user, amount=7000, status="paid", paid_at=dt.datetime(2026, 3, 3, 10, 0, tzinfo=UTC))
    # Older than 48 hours: in neither window.
    _invoice(db_session, user, amount=9000, status="paid", paid_at=dt.datetime(2026, 3, 2, 17, 0, tzinfo=UTC))
    win = br.window("day", NOW)
    assert win.end - win.start == win.start - win.prev_start == dt.timedelta(hours=24)
    recap = _recaps(db_session)[user.id]
    assert (recap.cash_in, recap.cash_prev) == (5000, 7000)
    assert br.comparison(recap) == "↓ ₦2,000 vs the day before"
    assert "Last 24 hours" in br.render_html(recap, settings_url="s", unsubscribe_url="u")


def test_owners_only_opt_out_respected_and_stale_items_not_repeated_daily(db_session):
    owner = _user(db_session)
    member = _user(db_session)
    team = Team(name="Shop", admin_user_id=owner.id)
    db_session.add(team)
    db_session.flush()
    db_session.add(TeamMember(team_id=team.id, user_id=member.id, role=TeamRole.MEMBER))
    opted_out = _user(db_session, daily_summary_email_enabled=False)
    for user in (owner, member, opted_out):
        _invoice(db_session, user, due_date=NOW - dt.timedelta(days=10))
    db_session.commit()

    assert set(_recaps(db_session)) == {owner.id}

    owner.recap_last_daily_at = NOW - dt.timedelta(days=1)
    db_session.commit()
    assert _recaps(db_session) == {}  # same old overdue invoice, recap yesterday
    assert owner.id in _recaps(db_session, now=NOW + dt.timedelta(days=2))  # reminded every few days


def test_weekly_recap_skips_daily_readers_and_dormant_accounts(db_session):
    monday = dt.datetime(2026, 3, 9, 7, 0, tzinfo=UTC)
    busy = _user(db_session)
    _invoice(db_session, busy, status="paid", paid_at=monday - dt.timedelta(days=3))
    daily_reader = _user(db_session, recap_last_daily_at=monday - dt.timedelta(days=2))
    _invoice(db_session, daily_reader, status="paid", paid_at=monday - dt.timedelta(days=3))
    dormant = _user(db_session, last_login=monday - dt.timedelta(days=120))
    _invoice(db_session, dormant, due_date=monday - dt.timedelta(days=30))
    recent = _user(db_session, last_login=monday - dt.timedelta(days=5))
    _invoice(db_session, recent, due_date=monday - dt.timedelta(days=30))
    nothing = _user(db_session)

    sent = _recaps(db_session, "week", monday)
    assert set(sent) == {busy.id, recent.id}
    assert not {daily_reader.id, dormant.id, nothing.id} & set(sent)
    assert br.subject(sent[busy.id]) == "₦20,000 came in this past week"
    assert br.greeting(sent[busy.id]) == "Good morning, Chioma"


# ── What it says ─────────────────────────────────────────────────────


def _item(rank, kind="x"):
    return br.Item(rank, kind, f"t{rank}", "d", "u", "c", f"s{rank}")


def _recap(**kw):
    values = {
        "period": "day",
        "first_name": "Ada",
        "business_name": "Ada Stores",
        "currency": "NGN",
        "cash_in": 0.0,
        "cash_prev": 0.0,
        "spent": 0.0,
        "new_orders": 0,
        "new_bookings": 0,
    }
    values.update(kw)
    return br.Recap(**values)


def test_needs_you_is_ordered_by_urgency_and_capped_at_three():
    recap = _recap(items=[_item(60), _item(40), _item(10), _item(30), _item(20)])
    assert [item.rank for item in recap.needs_you] == [10, 20, 30]
    assert recap.more_count == 2


def test_needs_you_built_from_real_records(db_session):
    user = _user(db_session, business_niche="hotel")
    big = _invoice(db_session, user, name="Chioma", amount=50000, due_date=NOW - dt.timedelta(days=3))
    _invoice(db_session, user, name="Tunde", amount=9000, due_date=NOW - dt.timedelta(days=9))
    _invoice(db_session, user, name="Kemi", amount=12000, status="awaiting_confirmation")
    _request(db_session, user, name="Ngozi")
    _request(db_session, user, name="Femi")
    db_session.add(
        JobCard(
            user_id=user.id,
            tag_number=1,
            customer_name="Uche",
            item_description="iPhone 12 screen",
            public_token="tok-job-1",
            promised_date=dt.date(2026, 3, 5),
        )
    )
    db_session.commit()

    recap = _recaps(db_session)[user.id]
    kinds = [item.kind for item in recap.items]
    assert kinds == ["confirm", "orders", "overdue", "overdue_more", "jobs"]
    confirm, orders, overdue = recap.needs_you
    assert confirm.title == "Kemi says they’ve paid ₦12,000"
    assert orders.title == "2 new orders waiting" and "Femi" in orders.detail and "Ngozi" in orders.detail
    assert orders.url.endswith("/dashboard/storefront/orders")
    assert overdue.title == "Chioma owes you ₦50,000"
    assert overdue.detail == f"3 days overdue · {big.invoice_id}"
    assert overdue.url.endswith(f"/dashboard/invoices/{big.invoice_id}") and overdue.cta == "Send reminder"
    assert recap.more_count == 2
    assert br.subject(recap) == "Kemi says they’ve paid ₦12,000 · +4 more"


@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        ({"cash_in": 45000.0, "items": [_item(30), _item(60)]}, "₦45,000 came in since yesterday · 2 things need you"),
        (
            {
                "cash_in": 45000.0,
                "items": [
                    br.Item(30, "overdue", "", "", "", "", "a"),
                    br.Item(60, "overdue_more", "", "", "", "", "b"),
                ],
            },
            "₦45,000 came in since yesterday · 2 invoices need you",
        ),
        ({"cash_in": 45000.0, "items": [_item(30)]}, "₦45,000 came in since yesterday · s30"),
        (
            {"items": [br.Item(30, "overdue", "", "", "", "", "Chioma owes you ₦20,000 (3 days overdue)")]},
            "Chioma owes you ₦20,000 (3 days overdue)",
        ),
        ({"new_orders": 2}, "2 new orders since yesterday"),
        ({"spent": 3000.0}, "You spent ₦3,000 since yesterday"),
    ],
)
def test_subject_leads_with_the_most_valuable_fact(kw, expected):
    assert br.subject(_recap(**kw)) == expected


def test_quiet_day_nudges_with_the_real_store_link(db_session):
    user = _user(db_session, storefront_slug="chioma-styles", storefront_enabled=True)
    _invoice(db_session, user, due_date=NOW - dt.timedelta(hours=20))  # newly overdue, no sales
    recap = _recaps(db_session)[user.id]
    assert recap.quiet and recap.store_url and recap.store_url.endswith("/store/chioma-styles")
    html = br.render_html(recap, settings_url="https://s", unsubscribe_url="https://u")
    assert "Share your store link" in html and "chioma-styles" in html and "wa.me" in html
    assert "store link: " + recap.store_url in br.plain_text(recap, settings_url="s", unsubscribe_url="u")


def test_customer_names_are_escaped_and_kept_on_one_line(db_session):
    user = _user(db_session, name="<b>Eve</b>")
    _invoice(db_session, user, name='<script>alert("x")</script>\nBcc: x', due_date=NOW - dt.timedelta(days=2))
    recap = _recaps(db_session)[user.id]
    html = br.render_html(recap, settings_url="https://s", unsubscribe_url="https://u")
    assert "<script>" not in html and "&lt;script&gt;" in html and "<b>Eve</b>" not in html
    assert "\n" not in br.subject(recap)
    assert "(NGN, WAT)" not in html and "#7C3AED" not in html.upper()


def test_usd_display_keeps_cents(monkeypatch):
    monkeypatch.setattr("app.utils.currency_fmt._get_rate", lambda: Decimal("1500"))
    text = br.whatsapp_text(_recap(currency="USD", cash_in=15375.0))
    assert "$10.25" in text and "₦" not in text


# ── Delivery + unsubscribe ───────────────────────────────────────────


def test_email_is_from_suoops_with_one_click_unsubscribe(db_session, monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_TRANSPORT", "smtp")
    monkeypatch.setattr(settings, "SMTP_USER", "smtp-user", raising=False)
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "smtp-pass", raising=False)
    smtp = MagicMock()
    smtp.return_value.__enter__.return_value.send_message.return_value = {}
    monkeypatch.setattr("smtplib.SMTP", smtp)
    user = _user(db_session)
    _invoice(db_session, user, name="Chioma", status="paid", paid_at=dt.datetime.now(UTC))

    assert mt.send_daily_summaries()["email_sent"] == 1
    message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
    parsed = email.message_from_string(message.as_string())
    assert email.utils.parseaddr(parsed["From"])[0] == "SuoOps"
    assert "came in since yesterday" in str(email.header.make_header(email.header.decode_header(parsed["Subject"])))
    assert "/public/email/daily-recap/unsubscribe?token=" in parsed["List-Unsubscribe"]
    assert parsed["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    db_session.refresh(user)
    assert user.recap_last_daily_at is not None
    assert mt.send_daily_summaries()["email_sent"] == 0  # a re-run never sends twice


def test_unsubscribe_link_roundtrip(db_session, client):
    user = _user(db_session)
    token = br.unsubscribe_token(user)
    url = f"/public/email/daily-recap/unsubscribe?token={token}"

    page = client.get(url)
    assert page.status_code == 200 and "Stop the recap" in page.text
    db_session.refresh(user)
    assert user.daily_summary_email_enabled is True  # GET never unsubscribes (link scanners)

    assert client.post(url, data={"List-Unsubscribe": "One-Click"}).status_code == 200
    db_session.refresh(user)
    assert user.daily_summary_email_enabled is False

    assert client.post("/public/email/daily-recap/unsubscribe?token=bad").status_code == 400
    with pytest.raises(ValueError):
        br.unsubscribe(db_session, create_access_token(str(user.id)))  # a login token is not an unsubscribe link
    user.email = "new@example.com"
    db_session.commit()
    with pytest.raises(ValueError):
        br.unsubscribe(db_session, token)


def test_email_preferences_api(db_session, client):
    user = _user(db_session)
    headers = {"Authorization": f"Bearer {create_access_token(str(user.id))}"}
    assert client.get("/users/me/email-preferences", headers=headers).json() == {
        "daily_recap_enabled": True,
        "email_available": True,
        "can_edit": True,
    }
    response = client.patch("/users/me/email-preferences", json={"daily_recap_enabled": False}, headers=headers)
    assert response.status_code == 200 and response.json()["daily_recap_enabled"] is False
    db_session.refresh(user)
    assert user.daily_summary_email_enabled is False
