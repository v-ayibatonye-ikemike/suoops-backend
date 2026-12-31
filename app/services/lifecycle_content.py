"""Copy for each new-business lifecycle message (welcome, nudges, celebrations, win-back).

Plain, honest wording: no countdowns or "expiring" claims, no plans to buy. Prices come from
``app.utils.feature_gate`` and the user model defaults.
"""

from __future__ import annotations

from app.models.models import User
from app.services.lifecycle_messages import (
    SHARE_BIO_TIP,
    SITE,
    STARTER_CREDIT_KOBO,
    LifecycleEmail,
    first_name,
    naira,
    niche_copy,
    niche_known,
    pricing_line,
    referral_ask,
    referral_credit_kobo,
    store_live,
    store_url,
)

DASHBOARD = f"{SITE}/dashboard"
STOREFRONT_SETTINGS = f"{DASHBOARD}/storefront"


def _business(user: User) -> str:
    return (user.business_name or "").strip() or "your business"


def _invoice_example(user: User) -> str:
    from app.services.sme_onboarding import NICHE_INFO

    info = NICHE_INFO.get(user.business_niche or "other") or NICHE_INFO["other"]
    return info.example


def _store_box(user: User) -> tuple[str, str | None, str]:
    url = store_url(user)
    if url and store_live(user):
        return (
            "Your store link is ready:",
            url,
            "Customers order or book straight from it. Share it on WhatsApp Status and in your bio.",
        )
    if url:
        return ("Your store link is almost ready:", url, "Switch it on in your dashboard, then share it.")
    return (
        "Set up your store link",
        None,
        "Pick a short name, add a few items and you get one link customers can order or book from. "
        "It takes about 2 minutes.",
    )


def _store_cta(user: User) -> tuple[str, str]:
    if store_live(user):
        return "Share your store link", STOREFRONT_SETTINGS
    return "Set up your store link", STOREFRONT_SETTINGS


# ── Welcome ──────────────────────────────────────────────────────────────────


def welcome(user: User) -> LifecycleEmail:
    copy = niche_copy(user)
    box_title, box_link, box_note = _store_box(user)
    cta_label, cta_url = _store_cta(user)
    live = store_live(user)
    intro = [f"Welcome to SuoOps! {_business(user)} now has one place for orders, bookings, invoices and payments."]
    if not niche_known(user):
        intro.append("Tell us your business type in the dashboard and we'll switch on the right tools for you.")
    return LifecycleEmail(
        subject=f"Welcome to SuoOps, {first_name(user)} — your store link is ready"
        if live
        else f"Welcome to SuoOps, {first_name(user)}",
        preheader=(
            f"Share {box_link} and customers can order from you today."
            if live
            else "Set up your store link in about 2 minutes, then share it on WhatsApp."
        ),
        headline="Your store link is ready" if live else "Let's set up your store link",
        intro=intro,
        box_title=box_title,
        box_link=box_link,
        box_note=box_note,
        bullets_title=f"Built for {copy.label}:" if niche_known(user) else "What you can do with SuoOps:",
        bullets=list(copy.bullets),
        cta_label=cta_label,
        cta_url=cta_url,
        outro=[pricing_line()],
    )


def welcome_whatsapp(user: User) -> str:
    url = store_url(user) if store_live(user) else None
    store = f"Your store link is ready: {url}" if url else f"Set up your store link: {STOREFRONT_SETTINGS}"
    bullets = "\n".join(f"• {b}" for b in niche_copy(user).bullets)
    return f"👋 Welcome to SuoOps, {first_name(user)}!\n\n{store}\n\n{bullets}\n\n{pricing_line()}"


# ── Nudges ───────────────────────────────────────────────────────────────────


def verify_phone(user: User) -> LifecycleEmail:
    return LifecycleEmail(
        subject="One step left: verify your WhatsApp number",
        preheader="Verify your number to send invoices on WhatsApp and get store orders there.",
        headline="Finish verifying your WhatsApp number",
        intro=[
            "Your SuoOps account is set up, but your WhatsApp number isn't verified yet.",
            "Once it's verified you can send invoices on WhatsApp, and customers can message you "
            "straight from your store link.",
        ],
        box_title="How to verify",
        box_note="Open your dashboard and follow the WhatsApp step — it takes under a minute.",
        cta_label="Verify my WhatsApp number",
        cta_url=DASHBOARD,
    )


def first_order(user: User) -> LifecycleEmail:
    copy = niche_copy(user)
    box_title, box_link, box_note = _store_box(user)
    cta_label, cta_url = _store_cta(user)
    third = (
        SHARE_BIO_TIP
        if store_live(user)
        else f"Already have a customer waiting? Send an invoice on WhatsApp — just type: {_invoice_example(user)}"
    )
    return LifecycleEmail(
        subject=f"How {copy.label} get their first order on SuoOps",
        preheader="Three quick things that work for businesses like yours.",
        headline="Get your first order this week",
        intro=["Most businesses get their first SuoOps order by sharing one link where their customers already are."],
        box_title=box_title,
        box_link=box_link,
        box_note=box_note,
        bullets_title="Try these today:",
        bullets=[*copy.first_order_tips, third],
        cta_label=cta_label,
        cta_url=cta_url,
        outro=[pricing_line()],
    )


def first_order_whatsapp(user: User) -> str:
    tips = "\n".join(f"• {t}" for t in niche_copy(user).first_order_tips)
    return f"Hi {first_name(user)} 👋 Here's how businesses like yours get their first order on SuoOps:\n\n{tips}"


def pricing(user: User) -> LifecycleEmail:
    from app.utils.feature_gate import MANUAL_FEE_PERCENT, MANUAL_MAX_FEE_KOBO, MANUAL_MIN_FEE_KOBO

    return LifecycleEmail(
        subject="How SuoOps pricing works (it's simple)",
        preheader=f"{naira(STARTER_CREDIT_KOBO)} credit is on us. No monthly plans.",
        headline="Simple pricing, no monthly plans",
        intro=[pricing_line(), "Every feature is included for every business."],
        bullets_title="What you pay:",
        bullets=[
            f"Invoices: {MANUAL_FEE_PERCENT:g}% of the invoice amount — at least {naira(MANUAL_MIN_FEE_KOBO)}, "
            f"never more than {naira(MANUAL_MAX_FEE_KOBO)}. It comes from your wallet when you send the invoice.",
            "Fees drop as you get busier each month.",
            "No subscription and nothing to cancel. Top up your wallet only when you need to.",
        ],
        cta_label="Send your first invoice",
        cta_url=f"{DASHBOARD}/invoices/new",
    )


def week_nudge(user: User, day: int) -> LifecycleEmail:
    cta_label, cta_url = _store_cta(user)
    example = _invoice_example(user)
    if day == 7:
        return LifecycleEmail(
            subject="Need a hand getting your first order?",
            preheader="Two quick ways to get going on SuoOps.",
            headline="Your first order is closer than you think",
            intro=["It's been a week since you joined. Here's the quickest way to get going:"],
            bullets=[
                "Set up your store link and post it on WhatsApp Status."
                if not store_live(user)
                else f"Post your store link on WhatsApp Status: {store_url(user)}",
                f"Send an invoice on WhatsApp — just type: {example}",
                "Stuck? Reply to this email and we'll help you set up.",
            ],
            cta_label=cta_label,
            cta_url=cta_url,
        )
    return LifecycleEmail(
        subject="Want us to set up your store with you?",
        preheader="Send us your price list and photos — we'll help you set up.",
        headline="We can set it up with you",
        intro=[
            "Lots of businesses are too busy to set up in the first couple of weeks — that's normal.",
            "If you'd like a hand, we're here:",
        ],
        bullets=[
            "Send us your price list and a few photos — we'll help add them to your store.",
            "We'll help you pick a short store link name.",
            "Then share the link on WhatsApp Status and watch for your first order.",
        ],
        cta_label="Get set-up help",
        cta_url="mailto:support@suoops.com?subject=Help%20me%20set%20up%20my%20SuoOps%20store",
        outro=[pricing_line()],
    )


def week_nudge_whatsapp(user: User, day: int) -> str:
    name = first_name(user)
    if day == 7:
        return (
            f"Hi {name} 👋 Quick tip from SuoOps: send an invoice right here — just type\n"
            f"_{_invoice_example(user)}_\n\nOr set up your store link: {STOREFRONT_SETTINGS}"
        )
    return (
        f"Hi {name} 👋 Want a hand setting up your SuoOps store? Reply with your price list and a few photos "
        "and we'll help you get it live."
    )


def store_share(user: User) -> LifecycleEmail:
    return LifecycleEmail(
        subject="Share your store link on WhatsApp Status",
        preheader="Your store is live — one Status post is often all it takes.",
        headline="Your store is live — now let people see it",
        intro=["Your store link is live, but it hasn't had an order yet. Most first orders come from one Status post."],
        box_title="Your store link:",
        box_link=store_url(user),
        bullets_title="Three places to share it:",
        bullets=[
            "Post it on WhatsApp Status with a photo of what you sell.",
            "Pin it in your Instagram and TikTok bio.",
            "Send it to five customers who usually order by chat.",
        ],
        cta_label="Share your store link",
        cta_url=STOREFRONT_SETTINGS,
    )


def winback(user: User) -> LifecycleEmail:
    bullets = [f"Send a quick invoice on WhatsApp — just type: {_invoice_example(user)}"]
    if store_live(user):
        bullets.append(f"Share your store link again: {store_url(user)}")
    bullets.append("See who still owes you and send a friendly reminder.")
    return LifecycleEmail(
        subject=f"Everything's still here, {first_name(user)}",
        preheader="Your customers, invoices and store link are waiting for you.",
        headline="Pick up where you left off",
        intro=[
            "It's been a while since your last order or invoice on SuoOps. "
            "Your customers, invoices and store link are all still here."
        ],
        bullets_title="Easy ways to restart:",
        bullets=bullets,
        cta_label="Open your dashboard",
        cta_url=DASHBOARD,
    )


# ── Celebrations ─────────────────────────────────────────────────────────────


def first_invoice(user: User) -> LifecycleEmail:
    return LifecycleEmail(
        eyebrow="Milestone",
        subject="Your first invoice is out 🎉",
        preheader="When your customer pays, mark it paid and they get a receipt.",
        headline="Congrats on your first invoice!",
        intro=[
            "Your customer now has a clear invoice with your business name and payment details. "
            "When they pay, mark it paid and SuoOps sends them a receipt."
        ],
        bullets_title="Next steps:",
        bullets=[
            "See who still owes you and send a friendly reminder.",
            "Record expenses to see your real profit.",
            "Share your store link so the next customer can order on their own.",
        ],
        cta_label="See your invoices",
        cta_url=f"{DASHBOARD}/invoices",
    )


def first_store_order(user: User) -> LifecycleEmail:
    return LifecycleEmail(
        eyebrow="Milestone",
        subject="You got your first store order 🎉",
        preheader="A customer ordered from your store link. Reply quickly to win them over.",
        headline="Your first store order is in!",
        intro=["A customer just ordered from your store link. Quick replies turn first orders into regulars."],
        bullets_title="Next steps:",
        bullets=[
            "Confirm the order and agree on delivery or pickup.",
            "Send an invoice so they can pay you easily.",
            "Ask them to share your link with a friend.",
        ],
        cta_label="View the order",
        cta_url=f"{DASHBOARD}/storefront/orders",
    )


def first_paid(user: User, referral_url: str) -> LifecycleEmail:
    return LifecycleEmail(
        eyebrow="Milestone",
        subject="You just got paid through SuoOps 🎉",
        preheader=referral_ask(),
        headline="Your first payment is in!",
        intro=[
            "Your first invoice on SuoOps has been paid. Congratulations — that's a big moment for "
            f"{_business(user)}.",
        ],
        box_title=referral_ask(),
        box_link=referral_url,
        box_note=(
            f"Share your link. When the business you refer gets its first paid invoice on SuoOps, "
            f"you both get {naira(referral_credit_kobo())} wallet credit."
        ),
        cta_label="Share your referral link",
        cta_url=f"{DASHBOARD}/refer",
        outro=["Keep it going: share your store link so the next customer can order on their own."],
    )


def first_paid_whatsapp(user: User, referral_url: str) -> str:
    return (
        f"🎉 You just got paid through SuoOps, {first_name(user)}! Congratulations.\n\n"
        f"{referral_ask()}\n{referral_url}"
    )
