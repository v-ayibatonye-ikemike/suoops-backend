import io

import pytest
from PIL import Image

from app.api.main import app
from app.api.routes_admin_auth import get_current_admin
from app.models import models
from app.models.admin_models import AdminUser, Announcement
from app.models.retention_models import MerchantLifecycle
from app.services import announcements

DRAFT = {
    "subject": "We've made SuoOps work better for your business",
    "headline": "This week on SuoOps",
    "body": "Hi {first_name},\n\n## Pay less as you grow\n- **0.2%** per invoice\n- Flat ₦50 after 30 paid sales\n\n"
            "Reply if you need help. <script>x</script>",
    "cta_label": "Open SuoOps",
    "cta_url": "https://suoops.com/dashboard",
    "whatsapp_text": "Hi {first_name}, SuoOps just got better.",
}


@pytest.fixture
def admin(db_session):
    admin = AdminUser(email="tonye@suoops.com", name="Tonye Admin", hashed_password="x", is_active=True,
                      is_super_admin=True)
    db_session.add(admin)
    db_session.commit()
    app.dependency_overrides[get_current_admin] = lambda: admin
    yield admin
    app.dependency_overrides.pop(get_current_admin, None)


def _business(db, n, **extra):
    user = models.User(name=f"Owner{n} Name", phone=f"+23480100000{n:02d}", email=f"owner{n}@example.com", **extra)
    db.add(user)
    db.commit()
    return user


def test_body_renders_safe_simple_html():
    body = announcements.personalize(DRAFT["body"], announcements.SAMPLE)
    page = announcements.body_html(body)
    assert "<p" in page and "Hi Ada," in page
    assert "<h2" in page and "Pay less as you grow" in page
    assert "<li" in page and "<strong>0.2%</strong> per invoice" in page
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert announcements.body_text(body).startswith("Hi Ada,\n\nPay less as you grow")


def test_placeholders_and_links_are_filled_per_business():
    values = {"first_name": "Chidi", "business_name": "Chidi Cuts", "store_link": "https://suoops.com/store/chidi"}
    text = "Hi {first name}, {Business_Name} at {store link}. {firstname} {unknown}"
    assert announcements.personalize(text, values) == (
        "Hi Chidi, Chidi Cuts at https://suoops.com/store/chidi. Chidi {unknown}")

    page = announcements.body_html("Add products: https://suoops.com/dashboard/inventory?create=1&x=1.\n"
                                   "[Match transfers](https://suoops.com/dashboard/invoices/match) **now**")
    assert '<a href="https://suoops.com/dashboard/inventory?create=1&amp;x=1"' in page
    assert ">https://suoops.com/dashboard/inventory?create=1&amp;x=1</a>." in page
    assert '<a href="https://suoops.com/dashboard/invoices/match"' in page and ">Match transfers</a>" in page
    assert "<strong>now</strong>" in page
    assert announcements.body_text("[Match](https://suoops.com/m)") == "Match: https://suoops.com/m"


def test_admin_writes_previews_and_sends_once_to_active_businesses(client, db_session, admin, monkeypatch):
    active = _business(db_session, 1, phone_verified=True)
    flagged = _business(db_session, 2, flagged_for_review=True)
    opted_out = _business(db_session, 3)
    bounced = _business(db_session, 4)
    db_session.add(MerchantLifecycle(user_id=opted_out.id, email_opted_out=True, state_since=models.utcnow()))
    db_session.add(models.EmailSuppression(email=bounced.email, reason="bounce"))
    db_session.commit()

    assert client.post("/admin/announcements", json={**DRAFT, "cta_url": "https://evil.example"}).status_code == 422
    created = client.post("/admin/announcements", json=DRAFT).json()
    assert created["status"] == "draft" and created["recipients"] == 1

    preview = client.get(f"/admin/announcements/{created['id']}/preview").json()
    assert "Hi Ada," in preview["html"] and "Open SuoOps" in preview["html"]
    assert "https://suoops.com/icon.png" in preview["html"]
    assert "Stop business emails" in preview["html"]
    assert preview["whatsapp"] == "Hi Ada, SuoOps just got better."

    import inspect

    from app.utils import smtp

    sent = []

    def strict_fake(real):
        signature = inspect.signature(real)

        def fake(*args, **kwargs):
            # Fail like the real sender would on an unsupported argument.
            call = signature.bind(*args, **kwargs).arguments
            sent.append((call["to_email"], call["subject"], call["plain_body"], call))
            return True
        return fake

    monkeypatch.setattr("app.utils.smtp.send_smtp_email", strict_fake(smtp.send_smtp_email))
    monkeypatch.setattr("app.utils.smtp.send_email_with_fallback", strict_fake(smtp.send_email_with_fallback))
    whatsapp = []
    monkeypatch.setattr("app.services.storefront_orders.whatsapp_if_open",
                        lambda phone, text: whatsapp.append((phone, text)) or True)
    assert client.post(f"/admin/announcements/{created['id']}/test").json() == {"sent_to": "tonye@suoops.com"}
    assert sent.pop()[1].startswith("[Test] ")

    queued = []
    monkeypatch.setattr("app.workers.tasks.announcement_tasks.send_admin_announcement.delay", queued.append)
    stale = client.post(f"/admin/announcements/{created['id']}/send", json={"confirm_recipients": 5})
    assert stale.status_code == 409 and "changed to 1" in stale.json()["detail"]
    started = client.post(f"/admin/announcements/{created['id']}/send", json={"confirm_recipients": 1}).json()
    assert started["status"] == "sending" and queued == [created["id"]]

    row = db_session.get(Announcement, created["id"])
    stats = announcements.deliver(db_session, row)
    assert stats == {"email_sent": 1, "email_failed": 0, "whatsapp_sent": 1}
    assert [s[0] for s in sent] == [active.email]
    assert "Hi Owner1," in sent[0][2] and "unsubscribe" in sent[0][3]["unsubscribe_url"]
    assert sent[0][3]["from_name"] == "Tonye from SuoOps" and sent[0][3]["reply_to"] == "support@suoops.com"
    assert whatsapp == [(active.phone, "Hi Owner1, SuoOps just got better.")]
    assert flagged.email not in [s[0] for s in sent]

    # A rerun resumes without sending anyone the same announcement twice.
    assert announcements.deliver(db_session, row) == {"email_sent": 0, "email_failed": 0, "whatsapp_sent": 0}
    assert announcements.recipient_count(db_session, row.id) == 0


def _upload(client, image_format, size=(2400, 1350), colour=(11, 51, 24, 128)):
    out = io.BytesIO()
    Image.new("RGB" if image_format == "JPEG" else "RGBA", size, colour[:3] if image_format == "JPEG" else colour).save(
        out, image_format)
    return client.post("/admin/announcements/images", files={"file": ("year.img", out.getvalue(), "image/png")})


@pytest.fixture
def stored_images(monkeypatch):
    from app.storage.s3_client import s3_client

    files = {}
    monkeypatch.setattr(s3_client, "upload_bytes", lambda data, key, content_type: files.setdefault(key, data))
    monkeypatch.setattr(s3_client, "download_bytes", files.get)
    return files


@pytest.mark.parametrize("image_format", ["PNG", "JPEG", "WEBP"])
def test_uploaded_image_is_email_safe_and_permanently_public(client, admin, stored_images, image_format):
    url = _upload(client, image_format).json()["url"]
    app.dependency_overrides.pop(get_current_admin, None)

    served = client.get(url.removeprefix(announcements.settings.BACKEND_URL.rstrip("/")))
    assert served.status_code == 200 and "max-age=31536000" in served.headers["cache-control"]
    with Image.open(io.BytesIO(served.content)) as image:
        assert image.format in {"PNG", "JPEG"} and image.size == (1200, 675)
    assert client.get("/public/announcement-images/unknown.png").status_code == 404
    assert _upload(client, "PNG").status_code in (401, 403)


def test_image_is_placed_in_the_email_and_other_hosts_are_rejected(client, admin, stored_images):
    url = _upload(client, "PNG").json()["url"]
    body = f"Hi {{first_name}},\nLook:\n![2026 for \"{{business_name}}\"]({url})\n**Thank you**"
    created = client.post("/admin/announcements", json={**DRAFT, "body": body})
    assert created.status_code == 201, created.text
    preview = client.get(f"/admin/announcements/{created.json()['id']}/preview").json()
    assert f'<img src="{url}" alt="2026 for &quot;Ada&#x27;s Cakes&quot;"' in preview["html"]
    assert "<strong>Thank you</strong>" in preview["html"]
    assert "[Image: 2026 for" in preview["text"] and url not in preview["text"]

    for bad in ("![Chart](https://evil.example/a.png)", f"![]({url})", f"![Chart]({url}.evil)"):
        rejected = client.post("/admin/announcements", json={**DRAFT, "body": f"Hello there\n\n{bad}"})
        assert rejected.status_code == 422, bad


def test_unreadable_or_oversized_images_are_rejected(client, admin, stored_images):
    def post(data):
        return client.post("/admin/announcements/images", files={"file": ("a.png", data, "image/png")}).status_code

    assert post(b"<svg onload=alert(1)>") == 400
    assert post(b"\x89PNG\r\n\x1a\nbroken") == 400
    assert post(b"x" * (5 * 1024 * 1024 + 1)) == 413
    assert stored_images == {}


def test_only_super_admins_can_send(client, db_session, admin):
    created = client.post("/admin/announcements", json=DRAFT).json()
    admin.is_super_admin = False
    assert client.post(f"/admin/announcements/{created['id']}/send", json={"confirm_recipients": 0}).status_code == 403
    app.dependency_overrides.pop(get_current_admin, None)
    assert client.get("/admin/announcements").status_code in (401, 403)
