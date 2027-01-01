from __future__ import annotations

import os
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_PROD_HSTS_SECONDS = 31_536_000


class BaseAppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    APP_NAME: str = "SuoOps"
    ENV: str = "dev"
    DATABASE_URL: str | None = None
    S3_ENDPOINT: str | None = None
    S3_ACCESS_KEY: str | None = None
    S3_SECRET_KEY: str | None = None
    S3_BUCKET: str = "whatsinvoice"
    S3_REGION: str = "us-east-1"  # AWS region for S3 bucket
    S3_PRESIGN_TTL: int = 3600

    # Email Configuration - Using Brevo
    EMAIL_PROVIDER: str = "brevo"  # We use Brevo for email
    # zeptomail_api: transactional mail via ZeptoMail (Zoho CPaaS) HTTPS, Brevo API as
    # fallback and for all commercial mail. brevo_api: everything via Brevo HTTPS.
    EMAIL_TRANSPORT: Literal["smtp", "brevo_api", "zeptomail_api"] = "smtp"
    ZEPTOMAIL_API_URL: str = "https://api.zeptomail.com/v1.1/email"
    FROM_EMAIL: str | None = None
    SUPPORT_EMAIL: str = "support@suoops.com"
    # Optional inbox for a short "new business signed up" alert. Unset = no alert.
    ADMIN_SIGNUP_ALERT_EMAIL: str | None = "support@suoops.com"

    # Server-side signup conversions (services.ad_conversions). Each platform is off
    # until its access token is set. Pixel IDs are public and match the frontend.
    META_PIXEL_ID: str | None = "1220657440517463"
    META_CAPI_ACCESS_TOKEN: SecretStr = SecretStr("")
    META_CAPI_TEST_EVENT_CODE: str | None = None
    TIKTOK_PIXEL_ID: str | None = "DCR3K7BC77U8PGS3FNVG"
    TIKTOK_EVENTS_ACCESS_TOKEN: SecretStr = SecretStr("")
    TIKTOK_EVENTS_TEST_EVENT_CODE: str | None = None

    # SMTP Configuration (Generic - works with Brevo, SES, etc.)
    SMTP_HOST: str | None = None
    SMTP_PORT: int = 587
    SMTP_USER: str | None = None
    SMTP_PASSWORD: str | None = None

    # Brevo (Sendinblue) - For Email
    BREVO_API_KEY: str | None = None  # REST API key (xkeysib-...)
    BREVO_CONTACTS_API_KEY: str | None = None  # Full API key (xkeysib-...) for Contacts API
    # Marketing contacts moved to Zoho Campaigns — keep the Brevo contact/marketing
    # sync OFF. Brevo stays only as a transactional-email fallback. Flip to true
    # only to temporarily re-enable Brevo list syncing.
    BREVO_CONTACT_SYNC_ENABLED: bool = False
    BREVO_SMTP_LOGIN: str | None = None  # Brevo SMTP login (e.g., "9a485d001@smtp-brevo.com")
    BREVO_SMTP_KEY: str | None = None  # Brevo SMTP key (xsmtpsib-...)
    BREVO_SENDER_NAME: str = "SuoOps"  # Sender name for emails

    # ZeptoMail (Zoho) — PRIMARY transactional SMTP. When the user + password are
    # set, these take precedence over the generic SMTP_* and legacy Brevo vars,
    # so Brevo remains an automatic fallback (used only if these are absent).
    SMTP_HOST_ZEP: str | None = None  # e.g. smtp.zeptomail.com
    SMTP_PORT_ZEP: int | None = None  # 587 (STARTTLS)
    SMTP_USER_ZEP: str | None = None  # usually "emailapikey"
    SMTP_PASSWORD_ZEP: str | None = None  # ZeptoMail SMTP token
    FROM_EMAIL_ZEP: str | None = None  # a verified @suoops.com sender

    # WhatsApp Configuration (Meta/Facebook)
    WHATSAPP_API_KEY: str | None = None
    WHATSAPP_PHONE_NUMBER_ID: str | None = None
    WHATSAPP_VERIFY_TOKEN: str = ""  # REQUIRED: set a unique random value in env vars
    WHATSAPP_APP_SECRET: str | None = None  # Meta app secret for webhook signature verification
    # WhatsApp Message Templates (set via env vars — names must match Meta Business Manager)
    WHATSAPP_TEMPLATE_INVOICE: str | None = None  # Basic invoice notification
    # invoice_with_payment: the main template. Give it a DOCUMENT header (the
    # invoice PDF rides along, so first-time customers get it without replying)
    # and a short body with no bank number — customers pay via the link.
    WHATSAPP_TEMPLATE_INVOICE_PAYMENT: str | None = None
    WHATSAPP_TEMPLATE_PAYMENT_REMINDER: str | None = None  # Overdue reminder
    WHATSAPP_TEMPLATE_RECEIPT: str | None = None  # Payment receipt
    WHATSAPP_TEMPLATE_DAILY_SUMMARY: str | None = None  # Daily business summary
    # Lifecycle / engagement templates
    WHATSAPP_TEMPLATE_ACTIVATION_WELCOME: str | None = None  # New signup welcome
    WHATSAPP_TEMPLATE_FIRST_INVOICE: str | None = None  # After first invoice
    WHATSAPP_TEMPLATE_LOW_BALANCE: str | None = None  # Wallet balance running low
    WHATSAPP_TEMPLATE_INVOICE_PACK_PROMO: str | None = None  # Wallet empty — top up prompt
    WHATSAPP_TEMPLATE_PRO_UPGRADE: str | None = None  # Invoice milestone nudge (all features free at 3%)
    WHATSAPP_TEMPLATE_WIN_BACK: str | None = None  # Inactive user re-engagement
    # New-user nudge sent outside the 24h chat window (params: first name). Leave unset until
    # Meta approves it; lifecycle WhatsApp then only goes out while the chat window is open.
    WHATSAPP_TEMPLATE_LIFECYCLE_NUDGE: str | None = None
    RETENTION_OUTREACH_ENABLED: bool = False
    WHATSAPP_TEMPLATE_LOW_STOCK_ALERT: str | None = None  # Low inventory alert
    WHATSAPP_TEMPLATE_OVERDUE_REPORT: str | None = None  # Owner overdue summary
    WHATSAPP_TEMPLATE_MARK_PAID_NUDGE: str | None = None  # Owner mark-as-paid nudge
    WHATSAPP_TEMPLATE_TAX_REPORT_READY: str | None = None  # Monthly tax report ready
    WHATSAPP_TEMPLATE_MORNING_TIP: str | None = None  # Daily morning business insight
    WHATSAPP_TEMPLATE_DORMANT_CUSTOMER: str | None = None  # Dormant customer "we miss you"
    WHATSAPP_TEMPLATE_REFERRAL_ASK: str | None = None  # Post-payment referral ask
    WHATSAPP_TEMPLATE_FEEDBACK: str | None = None  # Feedback/testimonial request
    WHATSAPP_TEMPLATE_UNPAID_ALERT: str | None = None  # Aggregate unpaid notification
    WHATSAPP_TEMPLATE_PAYMENT_UPSELL: str | None = None  # Payment-triggered growth nudge (3% model)
    WHATSAPP_TEMPLATE_FEATURE_ANNOUNCEMENT: str | None = None  # One-off product announcement (params: name)
    # Stays guest update (params: store name, one-line update, tracking link). Never carries the address.
    WHATSAPP_TEMPLATE_STAY_UPDATE: str | None = None
    # Repeat order ready (params: store name, one-line summary, confirm/skip/stop link).
    WHATSAPP_TEMPLATE_REPEAT_ORDER: str | None = None
    # Appointment reminder / rebooking nudge (params: store name, one-line update, booking link).
    WHATSAPP_TEMPLATE_APPOINTMENT_REMINDER: str | None = None
    # Job card update (params: business name, one-line update, status link). No customer details.
    WHATSAPP_TEMPLATE_JOB_UPDATE: str | None = None
    WHATSAPP_TEMPLATE_LANGUAGE: str = "en"

    @field_validator("ENV", mode="before")
    @classmethod
    def normalise_env(cls, v):
        """Map aliases (e.g. Render's ``ENV=production``) to the canonical names
        the code compares against ("prod", "dev", "test")."""
        if v is None:
            return v
        value = str(v).strip().lower()
        return {"production": "prod", "development": "dev", "testing": "test"}.get(value, value)

    @field_validator("WHATSAPP_PHONE_NUMBER_ID", mode="before")
    @classmethod
    def coerce_phone_number_id_to_str(cls, v):
        """Convert phone number ID to string if it's an integer."""
        if v is None:
            return v
        return str(v)

    PAYSTACK_SECRET: str | None = None
    PAYSTACK_TEST_UBA_ACCOUNT: str = ""
    PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED: bool = False
    # Static-IP egress proxy for ALL Paystack API calls. When Paystack's secret
    # key has an "Allowed IP addresses" restriction, every request must originate
    # from a whitelisted IP — impossible on Render's dynamic shared IPs, so route
    # Paystack traffic through a static-IP forward proxy (e.g. a $5 VPS running
    # tinyproxy) and whitelist THAT IP on Paystack. Format:
    # "http://user:pass@host:port". Unset = direct (no proxy). Mirrors
    # FLUTTERWAVE_TRANSFER_PROXY, but covers the whole API (Paystack's allow-list
    # gates every call, not just transfers).
    PAYSTACK_PROXY: str | None = None
    # Paystack plan code for the recurring monthly Pro Features subscription
    # (₦1,500/mo). Create with scripts/create_pro_features_plan.py, then set here.
    PAYSTACK_PRO_FEATURES_PLAN_CODE: str | None = None
    # Platform commission (percent) retained by SuoOps on online invoice/marketplace
    # payments settled through a business's Paystack subaccount. The business
    # receives (100 - this) percent, settled directly to their bank by Paystack.
    PAYSTACK_PLATFORM_COMMISSION_PERCENT: float = 3.0
    # Mapbox token for server-side reverse-geocoding (lat/lng -> state) used by the
    # storefront escrow window. Public pk. token is fine; keep it as MAPBOX_TOKEN on
    # the backend (the frontend uses NEXT_PUBLIC_MAPBOX_TOKEN).
    MAPBOX_TOKEN: str | None = None
    # ── Storefront order escrow (buyer protection) ──
    ESCROW_ENABLED: bool = True  # master switch for the hold-&-release flow
    ESCROW_SAME_STATE_HOLD_HOURS: int = 12  # dispute window when buyer & seller share a state
    ESCROW_CROSS_STATE_HOLD_DAYS: int = 3  # base dispute window across nearby states (working days)
    ESCROW_MAX_CROSS_STATE_HOLD_DAYS: int = 7  # cap for far-apart states (e.g. Lagos↔Borno)
    # Sellers settle on a T+1 cadence (never same-day): once buyer protection ends,
    # the payout waits for the daily settlement run at this UTC hour, which fires
    # after Flutterwave's own T+1 settlement lands — so payouts come from settled
    # collections, not float. 7 UTC = 8am WAT.
    ESCROW_SETTLEMENT_HOUR_UTC: int = 7
    # Anti-brute-force on the buyer delivery code: cap total FAILED code attempts
    # per store within the window (IP-independent — stops distributed guessing via
    # rotated IPs). Legit buyers never hit this; a store that trips it has code
    # entry blocked until the window resets (ordering/payment stay open, and
    # auto-release never needs the code).
    ESCROW_CODE_MAX_FAILURES: int = 30
    ESCROW_CODE_FAILURE_WINDOW_SECONDS: int = 3600
    # Courier-delivery-aware release: for orders shipped by a booked courier, the
    # payout is NOT auto-released until the courier reports delivery, then the
    # buyer gets this many hours to inspect/dispute. If the courier hasn't
    # delivered within the SLA (working days), the order is flagged for admin
    # review instead of auto-releasing to the seller.
    ESCROW_POST_DELIVERY_INSPECTION_HOURS: int = 24
    ESCROW_MAX_DELIVERY_DAYS: int = 10
    # Unpaid storefront orders are just pending records (the seller is never
    # charged for them). Auto-cancel abandoned ones after this many hours so they
    # don't clutter the seller's / admin's order views.
    ESCROW_PENDING_ORDER_TTL_HOURS: int = 24

    # ── Shipbubble courier integration (buyer pays delivery at checkout) ──
    # Master switch: keep OFF until a Shipbubble account, API key and a funded
    # Naira shipping wallet exist. While off, delivery-quote endpoints return no
    # options and nothing is booked — the manual dispatch flow is unaffected.
    SHIPBUBBLE_ENABLED: bool = False
    SHIPBUBBLE_API_KEY: str | None = None  # "sb_sandbox_…" (test) or "sb_prod_…" (live)
    SHIPBUBBLE_BASE_URL: str = "https://api.shipbubble.com/v1"
    # Live-money switch, SEPARATE from SHIPBUBBLE_ENABLED: only when this is on do
    # storefront checkouts charge the buyer a delivery fee and auto-book the
    # courier. Keep OFF until a real test order has been verified end-to-end.
    SHIPBUBBLE_CHECKOUT_ENABLED: bool = False
    # Package category id — usually leave unset; the code auto-resolves one from
    # the account's Package Categories API (ids are account-specific).
    SHIPBUBBLE_DEFAULT_CATEGORY_ID: int | None = None
    # Anti-abuse for the public delivery-quote endpoint (each miss makes several
    # paid Shipbubble calls): cache identical quotes briefly + cap per store/day.
    SHIPBUBBLE_QUOTE_CACHE_SECONDS: int = 180
    SHIPBUBBLE_QUOTE_DAILY_CAP_PER_STORE: int = 500
    # When a storefront delivery is within the SAME state as the seller, only
    # offer couriers that deliver within 24 hours (same-day / N-hour services),
    # hiding multi-'working day' options. Falls back to showing all couriers if
    # none qualify, so the buyer is never left with zero delivery choices.
    STOREFRONT_SAME_STATE_FAST_ONLY: bool = True
    # Secret used to verify the `x-ship-signature` HMAC-SHA512 on Shipbubble
    # webhooks. If unset we fall back to the API key (Shipbubble signs with your
    # secret key). Webhook URL to register: https://api.suoops.com/webhooks/shipbubble
    SHIPBUBBLE_WEBHOOK_SECRET: str | None = None
    # Trust thresholds. A trusted seller keeps HIGHER exposure limits (skips the
    # untrusted blast-radius caps below) and a shorter buyer-protection window —
    # but ALL storefront orders still settle through escrow (no instant payout).
    # Trust requires: not flagged/suspended AND zero unresolved disputes AND the
    # thresholds below.
    ESCROW_TRUST_MIN_PAID_INVOICES: int = 100
    ESCROW_TRUST_MIN_ACCOUNT_AGE_DAYS: int = 90
    # Anti self-dealing: trust also needs breadth (many DISTINCT paying customers)
    # and a track record of actually-completed storefront deliveries.
    ESCROW_TRUST_MIN_DISTINCT_CUSTOMERS: int = 20
    ESCROW_TRUST_MIN_DELIVERIES: int = 20  # released storefront orders
    # Exposure caps for UNTRUSTED sellers (blast-radius limits, in Naira).
    ESCROW_MAX_ORDER_NAIRA_UNTRUSTED: int = 200_000  # per-order ceiling
    ESCROW_MAX_INFLIGHT_NAIRA_UNTRUSTED: int = 500_000  # total held at once
    # Velocity guard: the in-flight cap resets when an order releases, so a bad
    # actor could launder small amounts across many days. These cap the ROLLING
    # settled payout volume and dispute rate — an untrusted seller who exceeds
    # either has NEW orders held for admin review (not auto-released).
    ESCROW_SELLER_VELOCITY_WINDOW_DAYS: int = 7
    ESCROW_SELLER_MAX_SETTLED_NAIRA_UNTRUSTED: int = 2_000_000  # released per window
    ESCROW_SELLER_DISPUTE_HOLD_AT: int = 3  # disputes/refunds in window → review
    # When a seller changes payout/bank details, freeze payouts this long so a
    # hijacked account can't instantly reroute money (owner is alerted).
    ESCROW_PAYOUT_FREEZE_HOURS_ON_BANK_CHANGE: int = 48
    # Flag a buyer after this many disputes an admin ruled against them (false
    # "not delivered" claims) so future reports get extra scrutiny.
    ESCROW_BUYER_ABUSE_FLAG_AT: int = 4
    # A buyer's abuse flag decays after this many days with no new false dispute —
    # so an honest buyer isn't punished forever for old losses.
    ESCROW_BUYER_ABUSE_DECAY_DAYS: int = 90
    # Flag a SELLER for review after this many order-messaging attempts to move a
    # deal off-platform (share contact/account or push a direct transfer).
    ESCROW_SELLER_CIRCUMVENTION_FLAG_AT: int = 3
    # Self-dealing GPS radius: a buyer pin within this many metres of the store is
    # flagged as "buyer at seller location" (held for review).
    ESCROW_COLLUSION_RADIUS_M: int = 50
    # Admin refund/release above this Naira amount requires a fresh step-up OTP
    # (defends against a stolen admin session moving large sums).
    ESCROW_ADMIN_STEPUP_NAIRA: int = 100_000
    # Card-fraud mitigation: a card that funded a refunded/charged-back order is
    # blocked from new orders for this long; and one card funding more than N
    # orders in 24h has new orders held for review.
    CARD_BLOCK_DAYS_ON_REFUND: int = 60
    CARD_MAX_ORDERS_PER_DAY: int = 6
    # Strongest card-fraud defense: collect HELD (buyer-protection) orders by BANK
    # TRANSFER ONLY. Nigerian NIP transfers are irreversible, so there are no
    # chargebacks to launder. Trusted sellers' normal (non-hold) orders are
    # unaffected. Set False to also allow cards on held orders.
    ESCROW_HOLD_BANK_TRANSFER_ONLY: bool = True
    # Which provider pays sellers out of the held balance: "paystack" (default)
    # or "flutterwave". Refunds always use the collector (Paystack). Switch this
    # to move payouts to another rail without touching the escrow logic.
    ESCROW_PAYOUT_PROVIDER: str = "paystack"
    # Which provider COLLECTS online invoice/storefront payments:
    # "paystack" (default, collects to the SuoOps Paystack balance) or
    # "flutterwave" (collects to the FW payout balance so funds can be held there).
    # Held funds remain in the platform balance; non-held payments split to the
    # issuer's provider-specific bank subaccount. Refunds follow the collector.
    ESCROW_COLLECTOR_PROVIDER: str = "paystack"
    # Opt in to automatic business-tier routing. Other tiers use the collector
    # above; both rails retain platform-balance holds and buyer protection.
    ESCROW_TRUSTED_COLLECTOR_PROVIDER: Literal["flutterwave", "paystack"] | None = None
    # Consolidate a seller's multiple due held orders into ONE payout transfer
    # per settlement run (fewer provider fees; the seller sees a single credit
    # instead of dozens). OFF by default — enable only after verifying batched
    # release on staging, since it changes the money path.
    ESCROW_BATCH_PAYOUTS: bool = False
    # Flutterwave (alternative payout rail). Off unless the secret is set AND
    # ESCROW_PAYOUT_PROVIDER="flutterwave".
    FLUTTERWAVE_SECRET: str | None = None
    FLUTTERWAVE_SELLER_SPLITS_ENABLED: bool = False
    FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED: bool = False
    FLUTTERWAVE_BASE: str = "https://api.flutterwave.com"
    # Legacy fallback for ALL Flutterwave calls when PAYSTACK_PROXY is unset.
    # PAYSTACK_PROXY takes precedence so both providers use the same egress.
    # Transfer 2FA bypass requires requests from a WHITELISTED IP. Route traffic
    # through a cheap static-IP forward proxy (e.g. a $5 VPS running tinyproxy,
    # or QuotaGuard/Fixie) and whitelist THAT proxy's IP on Flutterwave. Format:
    # "http://user:pass@host:port". Unset = direct (no proxy). Only affects FW.
    FLUTTERWAVE_TRANSFER_PROXY: str | None = None
    # Secret hash configured in the Flutterwave dashboard (Settings → Webhooks).
    # Flutterwave echoes it in the `verif-hash` header; we reject any webhook whose
    # header doesn't match. Required for the Flutterwave collection webhook.
    FLUTTERWAVE_WEBHOOK_HASH: str | None = None
    # Enable only after production onboarding, contract checks and price approval.
    FASTCAC_ENABLED: bool = False
    FASTCAC_API_KEY: str | None = None
    FASTCAC_CAC_COST_KOBO: int = Field(default=5000, ge=1)
    NINJA_ENABLED: bool = False
    NINJA_API_KEY: str | None = None
    NINJA_FLOW_ID: str | None = None
    NINJA_WEBHOOK_SECRET: str | None = None
    NINJA_IDENTITY_FEE_KOBO: int = Field(default=30000, ge=1)
    # Meta Graph API — posts to SuoOps's own Facebook Page + connected
    # Instagram Business account (auto-promoting opted-in storefront products,
    # see app.services.social_marketing). Distinct from WhatsApp Business
    # Platform access — having WHATSAPP_API_KEY does NOT imply these are
    # already granted; the same Meta Business App needs `pages_manage_posts`
    # + `instagram_content_publish` permissions (self-serve via the Meta App
    # Dashboard).
    FACEBOOK_PAGE_ID: str | None = None
    FACEBOOK_PAGE_ACCESS_TOKEN: str | None = None
    INSTAGRAM_BUSINESS_ACCOUNT_ID: str | None = None
    META_GRAPH_API_VERSION: str = "v21.0"
    # How many products get auto-featured per day (across both platforms) and
    # how long before the SAME product can be re-featured.
    SOCIAL_PROMOTION_DAILY_LIMIT: int = 4
    SOCIAL_PROMOTION_REPOST_COOLDOWN_DAYS: int = 30
    JWT_SECRET: str = "change_me"
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_SSL_CERT_REQS: str | None = "required"
    REDIS_SSL_CA_CERTS: str | None = None
    HTML_PDF_ENABLED: bool = False
    PDF_WATERMARK_ENABLED: bool = False
    PDF_WATERMARK_TEXT: str = "SUOOPS COMPLIANT"
    PRIMARY_PAYMENT_PROVIDER: str = "paystack"
    FRONTEND_URL: str = "https://suoops.com"
    BACKEND_URL: str = "https://api.suoops.com"  # Used for QR code verification URLs
    CORS_ALLOW_ORIGINS: list[str] = [
        "https://suoops.com",
        "https://www.suoops.com",
        "https://support.suoops.com",
        "http://localhost:3000",
    ]
    CORS_ALLOW_METHODS: list[str] = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    CORS_ALLOW_HEADERS: list[str] = [
        "Authorization",
        "Content-Type",
        "Accept",
        "Origin",
        "X-Requested-With",
        "X-CSRF-Token",
        "X-Telemetry-Key",
        "X-Client-Trace",
        "Sentry-Trace",
        "Baggage",
    ]
    CORS_ALLOW_CREDENTIALS: bool = True
    CORS_ALLOW_ORIGIN_REGEX: str | None = None  # Starlette allow_origin_regex for preview deploys
    CSRF_COOKIE_DOMAIN: str | None = None  # Set to ".suoops.com" in prod so frontend JS can read it
    CONTENT_SECURITY_POLICY: str = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "img-src 'self' data: https://fastapi.tiangolo.com; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'"
    )
    HSTS_SECONDS: int = 31_536_000
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "plain"
    SENTRY_DSN: str | None = None
    TELEMETRY_INGEST_KEY: str | None = None  # API key required for telemetry ingestion in prod
    # Bearer token required to scrape /metrics. Unset in prod => /metrics returns 404.
    METRICS_TOKEN: str | None = None

    # VAT / Tax
    VAT_RATE: float = 7.5  # Nigeria standard VAT rate (percent)

    # Fiscalization Integration (FIRS - provisional placeholders, external API pending)
    FIRS_API_URL: str | None = None
    FIRS_API_KEY: str | None = None
    FIRS_MERCHANT_ID: str | None = None
    # Accreditation / readiness flag: when False we never attempt external transmission
    FISCALIZATION_ACCREDITED: bool = False

    # OAuth 2.0 / SSO Configuration
    GOOGLE_CLIENT_ID: str | None = None
    GOOGLE_CLIENT_SECRET: str | None = None
    OAUTH_STATE_SECRET: str = "change_me_oauth_state"  # For CSRF protection

    # External service keys
    OPENAI_API_KEY: str | None = None
    AI_ENABLED: bool = False
    AI_PROVIDER: str = "openai"
    AI_DEFAULT_MODEL: str = "gpt-4o-mini"
    AI_MONTHLY_INCLUDED_OPERATIONS: int = 30
    AI_PROVIDER_TIMEOUT_SECONDS: float = 30.0
    AI_COPILOT_ENHANCEMENT_ENABLED: bool = True
    AI_INVENTORY_ENHANCEMENT_ENABLED: bool = True
    AI_STOREFRONT_ENHANCEMENT_ENABLED: bool = True
    AI_BUYER_ASSISTANT_ENABLED: bool = True
    AI_BUYER_DAILY_OPERATIONS_PER_STORE: int = 5
    AI_DISPUTE_ASSISTANT_ENABLED: bool = True
    AI_ORDER_DRAFT_ENABLED: bool = True
    # SuoOps WhatsApp Business number (digits) riders can send their location pin to.
    SUOOPS_WHATSAPP_NUMBER: str = "2348106865807"
    # Update these configurable estimates when provider pricing changes.
    AI_INPUT_COST_PER_MILLION_USD: float = 0.15
    AI_OUTPUT_COST_PER_MILLION_USD: float = 0.60
    ENCRYPTION_KEY: str | None = None  # Fernet key for column encryption

    # Admin bootstrap
    DEFAULT_ADMIN_PASSWORD: str | None = None  # One-time admin bootstrap password

    # Admin access IP allowlist. Comma-separated IPv4/IPv6 addresses or CIDR
    # ranges (e.g. "203.0.113.4, 198.51.100.0/24"). When empty/unset, the admin
    # panel is reachable from any IP (no restriction). When set, only matching
    # client IPs may reach any /admin* route.
    ADMIN_IP_ALLOWLIST: str | None = None

    # Comma-separated emails of INTERNAL/TEST accounts (founder store, QA users)
    # to exclude from admin MONEY & HEALTH analytics so a single test account
    # doesn't skew GMV, revenue, averages, and the business-health dashboard.
    # Signup/activation counts are NOT affected (those are real signups).
    METRICS_EXCLUDED_EMAILS: str | None = None

    # Backstop for platform MONEY aggregates (GMV + commission): ignore any
    # single revenue invoice larger than this (Naira) when computing platform
    # totals, so an implausible/junk self-marked-paid invoice can't inflate them.
    # The per-invoice 3% wallet fee is the primary deterrent; this is a safety
    # net. Set to 0 to disable. Does NOT affect per-business rows (admins should
    # still see outliers there to investigate them).
    METRICS_MAX_INVOICE_NAIRA: int = 50_000_000

    # Review large MANUAL revenue confirmations from LOW-TRUST accounts
    # (flagged / <30d old / no prior paid invoice / dormant 30d+).
    # Merchant bookkeeping records paid immediately; platform payment metrics
    # exclude pending/rejected reviews. Online payments bypass this review.
    # Set 0 to disable.
    MANUAL_CONFIRM_REVIEW_NAIRA: int = 500_000
    # A confirming account is "new" below this age; "dormant" if no login within
    # the dormancy window. Reused from the escrow trust thresholds' spirit.
    MANUAL_CONFIRM_MIN_ACCOUNT_AGE_DAYS: int = 30
    MANUAL_CONFIRM_DORMANT_DAYS: int = 30

    # Number of trusted reverse-proxy hops in front of the app (Render = 1). The
    # real client IP is read this many entries from the RIGHT of X-Forwarded-For,
    # since a client can only PREPEND fake entries on the left. Prevents XFF
    # spoofing of the admin IP allowlist and buyer-IP fraud signals. Set 0 for
    # local dev with no proxy; raise it if you add another proxy. Cloudflare is
    # handled separately: CF-Connecting-IP is trusted only from Cloudflare's
    # published edge ranges (see app.core.admin_security).
    TRUSTED_PROXY_HOPS: int = 1

    # Operational
    NGN_USD_RATE: str | None = None  # Naira/USD conversion rate (e.g. "1600")
    USD_NGN_CHECKOUT_ENABLED: bool = False
    BITNOB_LIVE_CHECKOUT_ENABLED: bool = False
    BITNOB_BTC_CHECKOUT_ENABLED: bool = False
    BITNOB_USDC_CHECKOUT_ENABLED: bool = False
    BITNOB_SURPLUS_WITHDRAWALS_ENABLED: bool = False
    BITNOB_LIVE_CLIENT_ID: str = ""
    BITNOB_LIVE_CLIENT_SECRET: SecretStr = SecretStr("")
    BITNOB_LIVE_COMPANY_ID: str = ""
    BITNOB_LIVE_WEBHOOK_SECRET: SecretStr = SecretStr("")
    AUDIT_LOG_FILE: str = "storage/audit.log"  # Path to structured audit log
    # Also persist audit events to a durable Postgres table (survives redeploys;
    # the file above lives on ephemeral disk). Costs ₦0 — reuses the existing DB.
    AUDIT_LOG_TO_DB: bool = True

    # Feature flags / premium gating
    # When False, voice note invoice feature is available to all users regardless of plan.
    FEATURE_VOICE_REQUIRES_PAID: bool = True
    # Master switch for voice feature - when False, voice invoices are completely disabled
    FEATURE_VOICE_ENABLED: bool = False

    @model_validator(mode="after")
    def _validate_required_fields(self) -> BaseAppSettings:
        # Convert legacy postgres:// URLs to postgresql:// (some managed
        # Postgres providers still emit the old scheme)
        if self.DATABASE_URL and self.DATABASE_URL.startswith("postgres://"):
            self.DATABASE_URL = self.DATABASE_URL.replace("postgres://", "postgresql://", 1)

        required_in_prod = (
            "DATABASE_URL",
            "WHATSAPP_API_KEY",
            "WHATSAPP_APP_SECRET",  # Required for webhook signature verification
            "PAYSTACK_SECRET",
            "JWT_SECRET",
            "BREVO_API_KEY",  # Ensure email capability secrets present
            "OAUTH_STATE_SECRET",  # State secret must not use default in prod
            "TELEMETRY_INGEST_KEY",  # Require telemetry ingestion key to prevent spoofing
        )
        if self.ENV.lower() == "prod":
            # A short/zero HSTS max-age in production silently disables HSTS
            # (and max-age=0 actively un-pins browsers). Enforce at least 1 year.
            if self.HSTS_SECONDS < MIN_PROD_HSTS_SECONDS:
                self.HSTS_SECONDS = MIN_PROD_HSTS_SECONDS
            missing = [name for name in required_in_prod if not getattr(self, name)]
            # Detect unchanged insecure defaults
            default_violations: list[str] = []
            if self.JWT_SECRET == "change_me":
                default_violations.append("JWT_SECRET uses default placeholder")
            elif len(self.JWT_SECRET) < 32:
                # HS256 signing keys should be at least 32 bytes (RFC 7518 §3.2).
                default_violations.append("JWT_SECRET is too short — use at least 32 characters of random entropy")
            if self.OAUTH_STATE_SECRET == "change_me_oauth_state":
                default_violations.append("OAUTH_STATE_SECRET uses default placeholder")
            # WhatsApp verify token — block startup if empty or using old defaults.
            if not self.WHATSAPP_VERIFY_TOKEN or self.WHATSAPP_VERIFY_TOKEN in (
                "suoops_verify_2025",
                "suoops_verify_token_2024",
            ):
                default_violations.append(
                    "WHATSAPP_VERIFY_TOKEN is empty or uses a known default — "
                    "set a unique random value in production env vars"
                )
            if missing:
                raise ValueError(f"Missing required production settings: {', '.join(missing)}")
            if default_violations:
                raise ValueError("Insecure default secrets in production: " + ", ".join(default_violations))
        return self


class DevSettings(BaseAppSettings):
    ENV: str = "dev"
    DATABASE_URL: str = "sqlite+aiosqlite:///./storage/dev.db"
    BACKEND_URL: str = "http://localhost:8000"
    WHATSAPP_API_KEY: str = "dev-whatsapp-key"
    PAYSTACK_SECRET: str = "dev-paystack-secret"


class TestSettings(BaseAppSettings):
    ENV: str = "test"
    DATABASE_URL: str = "sqlite+aiosqlite:///./storage/test.db"
    WHATSAPP_API_KEY: str = "test-whatsapp-key"
    PAYSTACK_SECRET: str = "test-paystack-secret"
    # Empty so the OTP store and rate limiter use their in-memory fallbacks —
    # the suite must not depend on a live Redis. Tests that exercise Redis
    # behaviour mock ``app.db.redis_client.get_redis_client`` directly instead.
    REDIS_URL: str = ""


class ProdSettings(BaseAppSettings):
    ENV: str = "prod"
    CORS_ALLOW_ORIGINS: list[str] = [
        "https://suoops.com",
        "https://www.suoops.com",
        "https://support.suoops.com",
        # NOTE: localhost removed from production — use DevSettings for local dev
    ]
    CORS_ALLOW_CREDENTIALS: bool = True
    CSRF_COOKIE_DOMAIN: str | None = ".suoops.com"  # Share CSRF cookie between suoops.com and api.suoops.com
    CORS_ALLOW_ORIGIN_REGEX: str | None = None
    LOG_FORMAT: str = "json"


_ENV_TO_SETTINGS: dict[str, type[BaseAppSettings]] = {
    "dev": DevSettings,
    "development": DevSettings,
    "test": TestSettings,
    "testing": TestSettings,
    "prod": ProdSettings,
    "production": ProdSettings,
}


def hsts_header_value(max_age: int) -> str:
    """Strict-Transport-Security value; ``preload`` only with a qualifying max-age."""
    max_age = max(0, int(max_age))
    if max_age == 0:
        return "max-age=0"
    value = f"max-age={max_age}; includeSubDomains"
    if max_age >= MIN_PROD_HSTS_SECONDS:
        value += "; preload"
    return value


@lru_cache
def get_settings() -> BaseAppSettings:
    env_name = os.getenv("APP_ENV") or os.getenv("ENV") or "dev"
    env = env_name.lower()
    settings_cls = _ENV_TO_SETTINGS.get(env, DevSettings)
    return settings_cls()


settings = get_settings()
