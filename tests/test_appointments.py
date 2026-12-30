import datetime as dt

import pytest

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.core.csrf import EXEMPT_PATHS
from app.models import models
from app.services import appointments, storefront_orders
from tests.test_storefront_bookings import _convert
from tests.test_storefront_bookings import _quiet_invoice_delivery as _quiet_invoice_delivery  # noqa: F401
from tests.test_storefront_checkout_safety import INBOX, REQUESTS, _track
from tests.test_storefront_checkout_safety import manual_store as manual_store  # noqa: F401

LAGOS = appointments.LAGOS


@pytest.fixture
def salon(manual_store, db_session):  # noqa: F811
    owner, product, payload, notify = manual_store
    product.fulfilment_type = "service"
    product.duration_minutes = 30  # quantity 2 → a 60-minute booking
    product.quantity_in_stock = 100
    owner.storefront_hours = {str(day): {"open": "09:00", "close": "17:00"} for day in range(7)}
    db_session.commit()
    day = dt.datetime.now(LAGOS).date() + dt.timedelta(days=3)
    return owner, product, payload, notify, day


def _at(day, hhmm):
    return dt.datetime.combine(day, dt.time.fromisoformat(hhmm), LAGOS)


def _book(client, db_session, payload, start, email, *, invoice=True, **convert):
    response = client.post(REQUESTS, json={**payload, "customer_email": email, "needed_by": start.isoformat()})
    assert response.status_code == 201, response.text
    token = response.json()["tracking_url"].rsplit("/", 1)[1]
    row = db_session.query(models.StorefrontRequest).filter_by(tracking_token=token).one()
    if invoice:
        item = next(i for i in client.get(INBOX).json()["items"] if i["id"] == row.id)
        assert _convert(client, item, **convert).status_code == 200
        db_session.refresh(row)
    return token, row


def _sent_to(notify, address):
    return [call.args[-1] for call in notify.call_args_list if call.args[0] == address]


def test_reminders_follow_lagos_evening_and_two_hours_before_once(client, db_session, salon):
    owner, _, payload, notify, day = salon
    token, row = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com")
    eve = day - dt.timedelta(days=1)
    notify.reset_mock()

    assert appointments.send_reminders(db_session, _at(eve, "17:30")) == {
        "day_before": 0,
        "soon": 0,
        "seller_alerts": 0,
    }
    # Quiet hours (21:00–07:00 Lagos) send nothing at all.
    assert appointments.send_reminders(db_session, _at(eve, "21:30"))["day_before"] == 0
    assert appointments.send_reminders(db_session, _at(eve, "18:15"))["day_before"] == 1
    assert appointments.send_reminders(db_session, _at(eve, "18:30"))["day_before"] == 0
    [message] = _sent_to(notify, "ada@example.com")
    assert "tomorrow" in message and "Confirm, Reschedule or Cancel" in message and token in message
    assert _track(client, f"/track/{token}").json()["appointment"]["status"] == "no_reply"

    notify.reset_mock()
    stats = appointments.send_reminders(db_session, _at(day, "08:00"))
    assert stats == {"day_before": 0, "soon": 1, "seller_alerts": 1}
    assert "not confirmed yet" in _sent_to(notify, owner.email)[0]
    assert appointments.send_reminders(db_session, _at(day, "08:15")) == {
        "day_before": 0,
        "soon": 0,
        "seller_alerts": 0,
    }
    order = client.get(f"{INBOX}/active").json()["items"][0]
    assert order["appointment"]["confirmation"] == "no_reply"


def test_confirmed_bookings_skip_the_seller_alert_and_old_due_reminder(client, db_session, salon):
    owner, _, payload, notify, day = salon
    token, row = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com")
    appointments.send_reminders(db_session, _at(day - dt.timedelta(days=1), "19:00"))
    assert client.post(f"/public/orders/{token}/appointment/confirm").json()["appointment"]["status"] == "confirmed"
    notify.reset_mock()
    assert appointments.send_reminders(db_session, _at(day, "08:00")) == {
        "day_before": 0,
        "soon": 1,
        "seller_alerts": 0,
    }
    assert "See you then" in _sent_to(notify, "ada@example.com")[0]
    assert client.get(f"{INBOX}/active").json()["items"][0]["appointment"]["confirmation"] == "confirmed"
    # The generic "order is due" reminder leaves slot bookings to the appointment reminders.
    assert storefront_orders.send_reminders(db_session, _at(day, "08:00"))["due_soon"] == 0


def test_whatsapp_confirm_reply_confirms_the_reminded_booking(client, db_session, salon):
    owner, _, payload, _, day = salon
    _, row = _book(client, db_session, {**payload, "customer_phone": "08031234567"}, _at(day, "10:00"), "a@x.com")
    now = _at(day, "08:00")
    assert appointments.handle_confirm_reply(db_session, "2348031234567", "CONFIRM", now) is None  # not reminded
    appointments.send_reminders(db_session, now)
    assert appointments.handle_confirm_reply(db_session, "2348031234567", "hello", now) is None
    reply = appointments.handle_confirm_reply(db_session, "2348031234567", "Ok!", now)
    assert reply and "you're confirmed" in reply
    db_session.refresh(row)
    assert row.appt_confirmed_at is not None


def test_customer_reschedule_uses_free_slots_and_policy(client, db_session, salon):
    owner, _, payload, notify, day = salon
    token, row = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com", deposit_amount="5000")
    invoice_id = row.invoice_id
    _book(client, db_session, payload, _at(day, "11:00"), "bola@example.com")
    slots = client.get(f"/public/orders/{token}/appointment/slots?date={day}").json()["slots"]
    # Its own time counts as free; the neighbour's hour does not.
    assert "10:00" in slots and {"10:30", "11:00", "11:30"}.isdisjoint(slots)

    move = f"/public/orders/{token}/appointment/reschedule"
    taken = client.post(move, json={"starts_at": _at(day, "11:00").isoformat()})
    assert taken.status_code == 409 and "no longer available" in taken.json()["detail"]
    notify.reset_mock()
    moved = client.post(move, json={"starts_at": _at(day, "14:00").isoformat()})
    assert moved.status_code == 200, moved.text
    assert moved.json()["appointment"]["status"] == "confirmed"
    db_session.refresh(row)
    assert row.appt_reschedule_count == 1 and row.deposit_amount is not None
    assert row.invoice_id == invoice_id  # The same invoice (and any deposit on it) moves with the booking.
    assert "moved their booking" in _sent_to(notify, owner.email)[0]
    assert "deposit already paid still counts" in _sent_to(notify, owner.email)[0]
    tracked = _track(client, f"/track/{token}").json()
    assert tracked["needed_by"].startswith(_at(day, "14:00").astimezone(dt.UTC).isoformat()[:16])
    assert tracked["appointment"]["can_reschedule"] is False  # max 1 change by default
    again = client.post(move, json={"starts_at": _at(day, "15:00").isoformat()})
    assert again.status_code == 409 and "already changed" in again.json()["detail"]
    # The old time is free again for other customers.
    assert "10:00" in client.get(f"/public/store/teststore/slots?date={day}&minutes=60").json()["slots"]


def test_reschedule_window_and_limit_are_enforced(client, db_session, salon):
    owner, _, payload, _, day = salon
    token, _ = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com")
    move = f"/public/orders/{token}/appointment/reschedule"
    owner.reschedule_cutoff_hours = 100  # the booking is under 100 hours away
    db_session.commit()
    blocked = client.post(move, json={"starts_at": _at(day, "14:00").isoformat()})
    assert blocked.status_code == 409 and "Changes close 100 hours before" in blocked.json()["detail"]
    assert client.get(f"/public/orders/{token}/appointment/slots?date={day}").status_code == 409
    owner.reschedule_cutoff_hours, owner.max_reschedules = 24, 0
    db_session.commit()
    assert (
        "doesn't allow online changes"
        in client.post(move, json={"starts_at": _at(day, "14:00").isoformat()}).json()["detail"]
    )
    owner.max_reschedules = 2
    db_session.commit()
    off_grid = client.post(move, json={"starts_at": _at(day, "14:10").isoformat()})
    assert off_grid.status_code == 409
    closed = client.post(move, json={"starts_at": _at(day, "18:00").isoformat()})
    assert closed.status_code == 409


def test_two_customers_cannot_take_the_same_last_place(client, db_session, salon):
    _, _, payload, _, day = salon
    first, _ = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com")
    second, _ = _book(client, db_session, payload, _at(day, "12:00"), "bola@example.com")
    target = {"starts_at": _at(day, "15:00").isoformat()}
    assert client.post(f"/public/orders/{first}/appointment/reschedule", json=target).status_code == 200
    late = client.post(f"/public/orders/{second}/appointment/reschedule", json=target)
    assert late.status_code == 409 and "no longer available" in late.json()["detail"]


def test_customer_cancel_frees_the_slot_and_states_the_deposit_policy(client, db_session, salon):
    owner, _, payload, notify, day = salon
    token, row = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com", deposit_amount="5000")
    assert client.patch(f"/invoices/{row.invoice.invoice_id}", json={"status": "paid"}).status_code == 200
    notify.reset_mock()
    cancelled = client.post(f"/public/orders/{token}/appointment/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["appointment"]["status"] == "cancelled"
    assert "Your policy keeps the deposit" in _sent_to(notify, owner.email)[0]
    assert "deposit is not refunded" in _sent_to(notify, "ada@example.com")[0]
    tracked = _track(client, f"/track/{token}").json()
    assert tracked["stage"] == "cancelled" and tracked["pay_url"] is None
    assert client.post(f"/public/orders/{token}/appointment/cancel").status_code == 409
    assert "10:00" in client.get(f"/public/store/teststore/slots?date={day}&minutes=60").json()["slots"]
    order = client.get(f"{INBOX}/active").json()["items"][0]
    assert order["appointment"]["confirmation"] == "cancelled" and order["next_statuses"] == []
    assert appointments.send_reminders(db_session, _at(day, "08:00")) == {
        "day_before": 0,
        "soon": 0,
        "seller_alerts": 0,
    }

    pending, pending_row = _book(client, db_session, payload, _at(day, "13:00"), "bola@example.com", invoice=False)
    assert client.post(f"/public/orders/{pending}/appointment/cancel").status_code == 200
    db_session.refresh(pending_row)
    assert pending_row.status == "cancelled"
    assert all(item["id"] != pending_row.id for item in client.get(INBOX).json()["items"])


def test_tokens_only_reach_their_own_booking(client, db_session, salon, monkeypatch):
    owner, product, payload, _, day = salon
    token, row = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com")
    assert client.post("/public/orders/short/appointment/confirm").status_code == 404
    assert client.post(f"/public/orders/{'x' * 32}/appointment/cancel").status_code == 404
    # Customers have no session cookie, so the token (not CSRF) authorises these posts in production.
    assert any(f"/public/orders/{token}/appointment/confirm".startswith(path) for path in EXEMPT_PATHS)
    # Ordinary (non-slot) orders have no appointment actions.
    product.fulfilment_type = "physical"
    db_session.commit()
    plain = client.post(REQUESTS, json=payload).json()["tracking_url"].rsplit("/", 1)[1]
    assert client.post(f"/public/orders/{plain}/appointment/confirm").status_code == 404
    assert _track(client, f"/track/{plain}").json()["appointment"] is None
    # Another business can't see or move this booking.
    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
        body = {"starts_at": _at(day, "14:00").isoformat()}
        assert client.post(f"{INBOX}/{row.id}/reschedule", json=body).status_code == 404
        assert client.get(f"{INBOX}/{row.id}/slots?date={day}").status_code == 404


def test_seller_reschedule_asks_the_customer_to_confirm_again(client, db_session, salon):
    owner, _, payload, notify, day = salon
    token, row = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com")
    client.post(f"/public/orders/{token}/appointment/confirm")
    _book(client, db_session, payload, _at(day, "12:00"), "bola@example.com")
    notify.reset_mock()
    clash = client.post(f"{INBOX}/{row.id}/reschedule", json={"starts_at": _at(day, "12:30").isoformat()})
    assert clash.status_code == 409
    # Sellers may pick any time that fits their capacity, even off the 30-minute grid.
    moved = client.post(f"{INBOX}/{row.id}/reschedule", json={"starts_at": _at(day, "15:10").isoformat()})
    assert moved.status_code == 200 and moved.json()["appointment"]["confirmation"] == "not_sent"
    assert "moved your booking" in _sent_to(notify, "ada@example.com")[0]
    db_session.refresh(row)
    assert row.appt_reschedule_count == 0 and row.appt_confirmed_at is None


def test_booking_policy_is_saved_and_shown_before_booking(client, db_session, salon):
    update = {
        "cancellation_policy": "  Cancel 24h before or lose your deposit. ",
        "cancel_keeps_deposit": False,
        "reschedule_cutoff_hours": 12,
        "max_reschedules": 2,
        "appt_reminders_enabled": False,
    }
    saved = client.patch("/inventory/storefront", json=update).json()
    assert saved["cancellation_policy"] == "Cancel 24h before or lose your deposit."
    assert saved["max_reschedules"] == 2 and saved["appt_reminders_enabled"] is False
    policy = client.get("/public/store/teststore").json()["booking_policy"]
    assert policy["cancellation_policy"] == "Cancel 24h before or lose your deposit."
    assert "up to 2 times, up to 12 hours before" in policy["summary"] and "refunded" in policy["summary"]
    assert client.patch("/inventory/storefront", json={"max_reschedules": 9}).status_code == 422


def test_reminders_off_sends_nothing(client, db_session, salon):
    owner, _, payload, _, day = salon
    _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com")
    owner.appt_reminders_enabled = False
    db_session.commit()
    assert appointments.send_reminders(db_session, _at(day - dt.timedelta(days=1), "19:00"))["day_before"] == 0
    assert appointments.send_reminders(db_session, _at(day, "08:00")) == {
        "day_before": 0,
        "soon": 0,
        "seller_alerts": 0,
    }


def test_rebook_nudge_once_after_interval_with_opt_out(client, db_session, salon):
    owner, product, payload, notify, day = salon
    product.rebook_after_weeks = 4
    db_session.commit()
    token, row = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com")
    assert client.patch(f"/invoices/{row.invoice.invoice_id}", json={"status": "paid"}).status_code == 200
    visit = _at(day, "10:00")
    notify.reset_mock()
    assert appointments.send_rebook_nudges(db_session, visit + dt.timedelta(weeks=3)) == {"nudges": 0}
    later = visit + dt.timedelta(weeks=4, hours=1)
    assert appointments.send_rebook_nudges(db_session, later) == {"nudges": 1}
    [message] = _sent_to(notify, "ada@example.com")
    assert "/store/teststore?reorder=" in message and f"{token}?stop=rebook" in message
    assert appointments.send_rebook_nudges(db_session, later + dt.timedelta(days=1)) == {"nudges": 0}

    # Opting out on any booking stops nudges from this business for that customer.
    other, other_row = _book(client, db_session, payload, _at(day, "13:00"), "ada@example.com")
    client.patch(f"/invoices/{other_row.invoice.invoice_id}", json={"status": "paid"})
    assert client.post(f"/public/orders/{token}/rebook-opt-out").json() == {"rebook_opt_out": True}
    assert appointments.send_rebook_nudges(db_session, later + dt.timedelta(hours=3)) == {"nudges": 0}
    db_session.refresh(other_row)
    assert other_row.rebook_nudge_sent_at is not None


def test_no_show_keeps_the_invoice_and_follows_the_deposit_policy(client, db_session, salon, monkeypatch):
    from app.api import routes_appointments

    owner, product, payload, notify, day = salon
    token, row = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com", deposit_amount="5000")
    assert client.patch(f"/invoices/{row.invoice.invoice_id}", json={"status": "paid"}).status_code == 200
    unpaid, unpaid_row = _book(client, db_session, payload, _at(day, "13:00"), "bola@example.com")
    waiting, waiting_row = _book(client, db_session, payload, _at(day, "15:00"), "chi@example.com", invoice=False)
    # Only once the booking time has started.
    assert client.post(f"{INBOX}/{row.id}/no-show").status_code == 409

    monkeypatch.setattr(routes_appointments, "_now", lambda: _at(day, "16:00"))
    # Un-invoiced requests were never accepted, so there's nothing to mark.
    assert client.post(f"{INBOX}/{waiting_row.id}/no-show").status_code == 409
    notify.reset_mock()
    marked = client.post(f"{INBOX}/{row.id}/no-show")
    assert marked.status_code == 200 and marked.json()["appointment"]["confirmation"] == "no_show"
    assert "keeps the deposit" in marked.json()["message"]
    assert "deposit is not refunded" in _sent_to(notify, "ada@example.com")[0]
    db_session.refresh(row)
    assert row.invoice is not None and row.invoice.status == "paid" and row.appt_no_show_at is not None
    tracked = _track(client, f"/track/{token}").json()
    assert tracked["stage"] == "no_show" and tracked["stage_label"] == "Missed appointment"
    assert tracked["pay_url"] is None and tracked["appointment"]["can_reschedule"] is False
    assert client.post(f"{INBOX}/{row.id}/no-show").status_code == 409

    owner.cancel_keeps_deposit = False
    db_session.commit()
    other = client.post(f"{INBOX}/{unpaid_row.id}/no-show").json()["message"]
    assert "can no longer be paid online" in other
    assert "invoice fee isn't refunded" in other
    db_session.refresh(unpaid_row)
    assert unpaid_row.invoice.status == "pending"  # Kept as the sale record; the seller decides.
    assert _track(client, f"/track/{unpaid}").json()["pay_url"] is None

    # No-shows don't get a "time to rebook" nudge.
    product.rebook_after_weeks = 4
    db_session.commit()
    later = _at(day, "10:00") + dt.timedelta(weeks=4, hours=1)
    assert appointments.send_rebook_nudges(db_session, later)["nudges"] == 0


def test_reminders_point_to_the_invoice_for_anything_still_unpaid(client, db_session, salon):
    _, _, payload, notify, day = salon
    _, unpaid = _book(client, db_session, payload, _at(day, "10:00"), "ada@example.com")
    _, paid = _book(client, db_session, payload, _at(day, "13:00"), "bola@example.com")
    assert client.patch(f"/invoices/{paid.invoice.invoice_id}", json={"status": "paid"}).status_code == 200
    notify.reset_mock()
    assert appointments.send_reminders(db_session, _at(day - dt.timedelta(days=1), "18:15"))["day_before"] == 2
    [message] = _sent_to(notify, "ada@example.com")
    assert f"on invoice {unpaid.invoice.invoice_id}" in message and f"/pay/{unpaid.invoice.invoice_id}" in message
    assert "Still to pay" not in _sent_to(notify, "bola@example.com")[0]
