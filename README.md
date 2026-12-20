# SuoOps

WhatsApp-first invoicing platform for micro and informal businesses.

**Live at**: https://suoops.com  
**API**: https://api.suoops.com

## One-time corporate payout test

Apply migration `20261213_payout_probe` before deploying the admin page.
Leave `PAYSTACK_TEST_UBA_ACCOUNT` unset to disable submission. Only configure it
privately in production with the verified SUOOPS LTD UBA account ending 8294.
The test uses the existing Paystack integration, not the merchant routing switch.

Under **Admin > Payment Infrastructure**, a super-admin can request a dedicated
email code and explicitly send NGN 100 plus fees once. The NGN 10 fee is an
estimate. The first reservation locks all subsequent sends, including on timeout.
Use **Check transfer status** to verify the existing reference; never clear the
record or retry with another reference. For ambiguous results, reconcile against
Paystack and the company bank statement. Remove the test account setting after
the run. A successful test does not prove that card collections settle to balance.

## Customer invoice delivery

Revenue invoice PDFs use a single link and matching QR code to `/pay/{invoice_id}`.
Keep bank details and payment instructions on live checkout, not in PDFs, email or WhatsApp.
Only pending invoices invite payment. Receipt QR codes still open `/verify/{invoice_id}`.

For an unpaid, active invoice created without a customer phone or email, the dashboard
can copy a SuoOps `/pdf/{token}` link once the PDF is ready. Anyone with the link
can open that one PDF while the invoice is eligible, for up to seven days.
The link requires Redis and is separate from the public payment page.

## Stack
FastAPI, SQLAlchemy, PostgreSQL, Redis (tasks), Celery, ReportLab (PDF), Paystack (payment abstraction), S3-compatible storage.

## Quick Start
```bash
poetry install
cp .env.example .env
poetry run uvicorn app.api.main:app --reload
```

> Deployments use `requirements.txt` + `.python-version`. The repository intentionally omits `poetry.lock` so the build environment doesn't detect multiple package managers—generate it locally if you need a lockfile, but leave it untracked.

### Frontend
```bash
cd frontend
npm install
npm run dev
```

To refresh strongly typed API bindings after backend schema updates:
1. Generate the latest schema with `npm run openapi` (writes to `src/api/types.generated.ts`).
2. Copy any changed shapes that the app uses into the curated `src/api/types.ts`, keeping the file under ~400 LOC.
3. Remove the generated file before committing, or leave it untracked per team preference.

## Directory Structure
```
app/
  api/            # FastAPI entry + routers
  bot/            # WhatsApp adapter + NLP
  core/           # config & logging
  db/             # base + session
  models/         # SQLAlchemy models & Pydantic schemas
  services/       # domain services (invoice, payment, pdf, ocr, notify)
  storage/        # S3 client abstraction
  utils/          # helpers (ids, currency, validators)
  workers/        # background tasks definitions
templates/        # HTML templates for PDF generation
tests/            # pytest suite
```

## High-Level Flow

User sends WhatsApp → webhook → NLP parse → InvoiceService → Payment link → PDF → WhatsApp send.

### Storefront escrow safety

Apply migration `20261014_escrow_safety` before starting the updated API or worker.
Reviewed release approval is stored separately from buyer confirmation and still
waits for settlement. Payout retries retain their original reference and verify
it on the sending provider; only a confirmed failure permits a new transfer.
Pre-transfer validation failures are recorded as not submitted and may safely
retry after bank details or funding are fixed. Transport uncertainty is not
treated as a rejection.
The worker rechecks delivery/protection under the payout lock, including returned
or cancelled shipments. An in-flight payout cannot also be refunded.

Refund submission is reserved before contacting the collecting provider.
`refund_pending` means the outcome needs provider reconciliation, not that the
buyer has received money. It blocks another refund, seller payout and account
deletion and appears in the admin review queue. Do not clear this state or retry
until the provider's actual outcome has been verified. Historical `refunded`
means the provider accepted the refund request; bank arrival is not guaranteed
by that status.

Expired unpaid checkouts cannot start new payments. A late verified payment is
held for review rather than lost behind an expired checkout. Buyer code-based
order support remains available when a store is offline, while new purchases
remain disabled. Seller evidence can be submitted during a dispute without
releasing funds. Release codes are not reused across a seller's order history.

Checkout persists the complete protection record and courier selection before
initializing payment. A failed protection setup cannot return a payment link,
including through invoice payment retry. Storefront checkouts do not use the
manual-invoice similarity deduplicator: separate purchases must not share an
invoice or release code. Repeated product IDs are rejected; carts allow up to
20 products and 50 units per product. Current storefront clients submit their
displayed total in kobo; changed prices or delivery fees require buyer review
before payment starts.

Webhook retries reconcile incomplete invoice/escrow state even when an event
record already exists. Transient verification/finalization failures return 503
so providers can retry. Checkout-return verification uses the original collecting
provider, checks the invoice/reference association, amount and currency, and
activates protection through the same finalizer. It also repairs a paid invoice
whose escrow activation is incomplete. No refund or seller transfer is initiated
by this reconciliation.

The storefront reuses the accessible checkout drawer, supports cart edits and
empty-search recovery, and explains missing checkout details. Buyer messaging
explains time-limited protection rather than a fixed delivery promise.
Sellers retain read-only conversation history on disputed, refunded
and released orders; messaging failures expose a retry instead of an empty chat.

### Order processing on web and WhatsApp

Courier booking is merchant-controlled: verified payment alone never books a
courier. The seller packs the order, supplies a package photo, and explicitly
confirms readiness. Pickup and drop-off instructions remain distinct.
The persisted booking request is sent to `escrow.book_courier` on the existing
Celery worker. `escrow.recover_courier_bookings` runs every minute, recovering
unclaimed requests older than one minute. Requests interrupted after claiming
are marked `booking_unknown` after ten minutes; they require provider
reconciliation and are never automatically rebooked. API, worker, and beat must
all be deployed for this recovery path. No new database migration is required.

Seller order panels and WhatsApp **orders** / **my orders** share the same
record-based next-step guidance. WhatsApp lists up to ten active paid storefront
orders belonging to the linked business, with authenticated links to their web
details. Status checks do not mutate orders, expose buyer release codes, or
cancel an unfinished cart. Package-photo confirmation still happens on the web;
a general WhatsApp image is not interpreted as permission to dispatch.

WhatsApp product-invoice carts use the existing Redis connection rather than
process memory. They expire fifteen minutes after starting, survive API worker
restarts while Redis remains available, and reload current product records.
Prices changed before completion require another review, and stock checks
include duplicate selections. An atomic compare-and-delete prevents two workers
from consuming the same reviewed draft. Redis failures are surfaced through the
existing bot error handler, not treated as an empty or successfully saved cart.
These are draft invoices, not paid storefront orders or reserved stock. This does
not yet provide shared web/WhatsApp draft editing or voice-driven order checkout.

### WhatsApp and dashboard reconciliation

WhatsApp greetings, `status`, report cash figures, and scheduled daily summaries
use the same cash-position calculation as the web dashboard. Outstanding debt
includes revenue invoices that are pending or awaiting confirmation, but excludes
unpaid storefront checkouts. Paid, cancelled and failed invoices are not debt.
Team members read their shared workspace, with their own display-currency
preference; a read-only team role cannot change invoices through the owed list.

Cash totals normalize native USD invoice amounts to NGN before aggregation and
then apply the selected display currency. Daily cash boundaries use WAT. The
collected/expected seven-day windows include today plus six preceding/following
calendar days. The report separately labels all-date outstanding balances and
the date range of its invoice-creation analytics; these are not the same scope.
The web cash card shows the outstanding invoice count, its exclusions, and an
explicit retry state if data is unavailable.

Read-only commands such as `report`, `status`, `owed`, `orders`, greetings, and
Copilot questions do not consume an unfinished invoice conversation. A bare
number in the owed list opens details; only an explicit `1 paid`, `1 remind`,
or `1 cancel` requests an action, and the current workspace/status is rechecked.
If numbered-list state cannot be stored, the bot offers a web link rather than
unsafe actions. A numeric-only customer reply cannot submit a product invoice.
Manual reminders without a due date do not claim to be overdue; the existing
overdue template is used only for genuinely overdue invoices, with the original
invoice currency. Other reminders require the existing WhatsApp conversation
window or another delivery channel.

Clear product/service requests (including `I want to add produccts`) reuse the
web assistant's deterministic matching and permission checks, linking to the
existing guided form. They never start an unrelated invoice or save an item.

### Everyday WhatsApp conversations

Common tasks accept polite natural language, punctuation, and unambiguous
single-word typos: `Please show me my balance?`, `Who hasn't paid me?`,
`Show me my orders`, and `reprot`. These commands use deterministic routing,
not an AI request. Typo correction is restricted to read commands; it never
rewrites invoice values or guesses payment, cancellation, or reminder actions.

`help` now gives a short task menu, or the next step of an active draft.
`full guide` retains the detailed invoice and expense examples. `continue`,
`resume`, and `where was I?` redisplay the current guided-invoice, product-cart,
or missing-price prompt without submitting it. Drafts retain their existing
expiry times; an expired draft is explicitly reported as unavailable.
`cancel draft` discards unfinished conversations, not saved invoices. Starting
a different invoice does not silently replace an unfinished draft.

Questions, support requests, thanks, and read commands do not become customer
details. Product search works within the cart flow, and invalid item selections
get an actionable prompt instead of silence. Invoice commands take priority
over a pending feedback request. Drafts belonging to a different account cannot
be resumed or advanced. `STOP` still opts out of business nudges, but changing
outreach consent no longer discards an invoice draft. Outreach schedules and
the existing explicit invoice-confirmation rules are unchanged.

### Inventory cost reporting

Sale stock movements snapshot the product's acquisition cost, not its selling
price. Later product cost changes do not rewrite historical COGS. Explicit
zero-cost stock adjustments remain zero; an omitted adjustment cost uses the
product's current cost. Missing product costs remain unknown and contribute zero
to the existing COGS aggregate, so businesses should enter acquisition costs for
accurate profit reporting.

Existing movements recorded with selling prices are not automatically rewritten:
their original acquisition costs must be reconciled against purchasing records.

Sales, purchases, and adjustments refresh and lock the product before changing
stock, so cached session values cannot overwrite a newer balance. Replaying a
sale for the same invoice line returns its original movement instead of deducting
stock again. Sales without an invoice-line reference remain separate movements.

### Invoice entry and transfer confirmation

The web invoice form preserves each priced line, using "Item" when its description
is blank. Quantities must be positive whole numbers, prices must be positive and
finite, and the submitted total is calculated from those same lines to two decimal
places. Leaving the due date blank means no due date. Changing currency does not
convert existing prices; selecting inventory products for USD invoices requires
a valid exchange rate, while manual USD price entry remains available.

Public transfer confirmations accept the same case-insensitive invoice IDs as
invoice viewing. Only pending invoices move to awaiting confirmation; cancelled
invoices are rejected. Repeated confirmations for paid or already-awaiting
invoices do not send duplicate notifications. Successful transitions invalidate
the invoice and seller-list caches.

### Expense report dates

Expense summaries and statistics share tax reporting's calendar validation,
including ISO week boundaries. Impossible dates and non-existent ISO weeks return
HTTP 400 with an explanation rather than a server error or a different period.
Years outside 1 through 9999 are rejected by request validation. Omitting period
parameters retains the existing current-period defaults.

### AI assistant review and recovery

AI advice remains review-first: product copy, featured selections, promotions,
purchase-order drafts, and collection messages are not applied or sent without
merchant approval. Background advice refreshes preserve unsaved selections and
reminder edits. Failures remain visible with retry controls; unavailable recovery
metrics are not presented as zero.

Collection reminders exclude invoices due today and drafts already dismissed
that day before applying the priority limit. Failed deliveries remain visible for
review: save the reviewed draft to re-enable sending, then explicitly confirm it.
Simply retrying a failed send without this review remains blocked. Reminder
validation trims whitespace and requires at least 10 message characters and at
most 180 subject characters; blank Copilot questions return validation errors.

Shopping-assistant budget and service prompts work without an AI provider.
Changing stores or cancelling a search aborts the request and ignores late
responses. Match cards use the displayed catalog's names and prices and disable
adding unavailable, unpriced, or already-added products.

### Ask SuoOps: web navigation and reviewed drafts

The authenticated web dashboard includes **Ask SuoOps**, opened with its floating
button or **Cmd/Ctrl+K**. Existing menus remain available. It provides page-specific
help and permission-aware links, including settings tabs and invoice filters.
Examples: "Open bank details", "Show unpaid invoices last month", and
"What does awaiting confirmation mean?"

Everyday names and close, unambiguous spelling mistakes are matched against
supported workflows. For example, "I want to add produccts" opens the existing
inventory form with a step-by-step guide for name, selling price, stock, and
storefront description/photo requirements. "Add a service" opens the same form
in service mode. Guidance focuses the relevant field; it does not invent values
or save items. Owners and team admins must explicitly choose **Add item**.

Clear, single-workflow requests open the matching screen or editable form
immediately. Informational, negated, ambiguous, and multiple-workflow requests
do not auto-open, and optional AI suggestions always require a user choice.
Spelling corrections are disclosed and apply only to workflow matching, never
to customer names, amounts, or draft content. Existing unsaved forms are preserved.

Simple invoice commands such as "Create an invoice for Ada",
"Invoice Ada 50k for design", and "Invoice John $25.50 for design" prepare an
editable draft. Clear commands open it immediately; suggested drafts have a
**Review invoice draft** button. Users must complete missing details and
explicitly submit the existing invoice form. The first version
supports one explicitly priced line with quantity one; complex quantities,
multiple lines, discounts, or inferred dates are not guessed. Unsupported input
opens a blank draft with an explanation. Customer contact information is never
prefilled. An open invoice form cannot be replaced by an assistant draft.

`GET /ai/web-assistant/context` and rate-limited `POST /ai/web-assistant/ask`
require authentication and resolve workspace permissions server-side. They do
not create, send, charge, delete, or update business records. Common requests
work without a provider or AI allowance. Ambiguous requests can optionally use
the existing governed gateway under `web_navigation`; tenant opt-out, feature
controls, rollout, and monthly allowances apply. AI selects only server-owned
workflow IDs, never arbitrary URLs or business facts. Failures show a notice
and retain deterministic shortcuts. Users can disable optional interpretation
in the drawer or workspace AI controls.

Invoice links carry `status`, `start_date`, and `end_date`. "Unpaid" includes
pending and awaiting-confirmation invoices, not cancelled invoices. Date
filters use the existing due-date-first semantics, falling back to creation
date when no due date exists; this is explained in both the assistant and list.
Invalid or reversed dates return HTTP 422 instead of silently removing a filter.

### Ongoing merchant retention outreach

The merchant lifecycle reuses Business Intelligence's health-score calculation,
Commerce Copilot, Collections, inventory advice, and Ask SuoOps. It is not a
second invoice/reminder sender. The twice-weekly `retention.refresh_merchants` task
maintains New, Activated, Engaged, Healthy, At Risk, Dormant, and Reactivated
states from non-cancelled invoices, recorded payments, expenses and explicit
stock work (including purchases, excluding automatic reversals). Logins and
unconverted storefront carts do not count as meaningful activity.

Rules prepare first-invoice help after 24 hours, first-payment help after three
days, collections review, inactivity nudges at 14/21/30 days, and declining-sales
recommendations. Decline requires at least six invoices in the preceding
28-day baseline and a greater-than-50% drop in the latest 14-day run rate.
Healthy merchants receive no retention outreach. Returning merchants stop
win-back and get seven days of reactivated nurture. Amounts remain separate by
currency; no invented amounts, bank-settlement claims, or automatic customer sends.
Optional AI narrative enhancement remains inside the existing governed Copilot.
Outbound template facts are deterministic, not model-written financial claims.

The first-invoice and record-keeping nudges encourage recording each sale,
confirming payment only when received, and keeping expense records for tax
review. They do not infer unrecorded sales or promise tax compliance/NRS-validated
invoices. The NTA commenced on 1 January 2026; this is distinct from phased
e-invoicing implementation (see the [government transition guidance](https://fmino.gov.ng/federal-government-issues-transition-guidelines-for-tax-acts-2025/)
and [NRS rollout summary](https://kpmg.com/us/en/taxnewsflash/news/2026/02/nigeria-phased-rollout-e-invoicing-electronic-fiscal-system.html)).
No blanket January 2027 deadline is included in outbound copy.

Collections and low-stock actions take priority. Otherwise, inactive invoicing
merchants with active physical products can discover the storefront even if
they have never set up a store, activated online payments or used a courier.
This introduction guides them to complete missing setup and describes courier
delivery conditionally. The order-ready "share your storefront" variant requires
an active store, configured online payments and courier checkout, contact/location
details, and a complete, purchasable physical listing. Neither variant requires
previous courier orders or awareness of the feature. The message
explains buyer-paid delivery, the seller's package photo and booking request,
waiting for confirmation, and the difference between pickup and drop-off.
Options remain subject to address and courier availability; no live quote is
requested merely to prepare a nudge. Personalized messages use existing Brevo
SMTP; no new Meta template is needed.

Rollout (nothing sends merely by deploying):

1. Apply Alembic through `20261014_ongoing_retention` before starting updated
   web/worker processes. Historical experiment/contact data remains intact.
2. Reuse `BREVO_SMTP_LOGIN` and `BREVO_SMTP_KEY` for email. ZeptoMail remains
   available for transactional messages, never as a retention-email fallback.
   Email is preferred for existing merchants with an address who have not opted
   out or been suppressed for bounces/complaints.
3. WhatsApp requires explicit, verified-number-bound consent in **Settings >
   AI controls > Business nudges** or `START NUDGES`. Phone verification alone
   is not consent. The existing `WHATSAPP_TEMPLATE_UNPAID_ALERT` is used only
   for outstanding NGN invoices, with its established name/amount/count fields.
   Arbitrary tax/storefront text is not inserted into a fixed Meta template.
4. Set `RETENTION_OUTREACH_ENABLED=true` on both API and worker, then enable
   **Business Intelligence > Merchant retention outreach**, or use authorized
   `PATCH /admin/retention/outreach` with `{"enabled": true}`. Both gates are
   required. Pause through the same control with `false`.
5. The existing task runs Mondays and Thursdays at 09:00 UTC (10:00 WAT).
   The one-message-per-merchant-per-week limit remains unchanged. A super admin
   can start it immediately via `POST /admin/tasks/retention/trigger`. Processing batches
   of 50 are pagination, not a pilot or recipient cap. There is no enrollment,
   control group or 30-day expiry. Internal/test, team-member and flagged
   accounts remain excluded; only merchants with useful recommendations qualify.

Email includes a signed unsubscribe link and one-click unsubscribe headers.
GET shows confirmation without changing preferences; POST opts out. Merchants
can also change email and WhatsApp preferences in settings. WhatsApp `STOP`,
`STOP NUDGES` and `UNSUBSCRIBE` stop business nudges without switching them to
email. `SUMMARY` still opens their existing grounded Copilot briefing.
Unsubscribing does not disable account login, invoice or receipt emails.

At most one nudge per merchant per seven days across both channels; WhatsApp
also respects the existing shared budget and recent legacy lifecycle emails.
Database reservations and unique episode keys prevent overlapping workers from
sending the same action again. Reservations persist before the provider call;
ambiguous failures are surfaced as unknown and **not retried automatically**.
SMTP acceptance or a WhatsApp provider message ID counts as accepted, not inbox
delivery. WhatsApp delivery webhooks establish delivery separately.
Re-check provider logs before manually resolving an unknown
outcome. Never reset the dedupe key merely to force a retry.

When the global flag is enabled, this engine replaces overlapping activation,
win-back, aggregate unpaid, growth, expense-habit, feedback and morning-tip
campaigns, including while the admin control is paused. Explicit opt-outs and
recent retention contacts also suppress those merchant campaigns if the flag
is later disabled. Normal transaction notifications and existing customer
collections behavior are unchanged. Historical experiment exclusions remain
respected; obsolete pilot-creation controls have been removed.

The panel reports activation, matured 30/60/90-day retention, mean time to first
invoice/payment, GMV and recorded commission per active merchant, conversion,
and accepted outreach by channel. Retention means meaningful activity in days
N through N+6 after signup, excluding immature cohorts. GMV is based on recorded
paid invoices, including merchant-marked payments, not verified bank settlement.
Only persisted commission fees are counted; missing historical fees are explicit.
Naira GMV is not mixed with other currencies.

Ongoing activity-after-contact is measured after accepted submission and is
observational, not proof that outreach caused the return. Zero denominators
return null rather than a misleading 0%. Historical experiment reporting is
preserved separately with its original fixed arms, delivery-based attribution
and fixed cutoff; ongoing contacts are not added to those experiment results.

### Storefront delivery quotes

Physical-order checkout waits for delivery quotes, including the debounce before
the request. A refreshed quote updates the selected courier's price; superseded
responses cannot overwrite the latest options. If quotes fail, buyers see an
error and can retry or explicitly choose self-pickup rather than silently ordering
without delivery. Service/digital-only orders do not request courier quotes.
Rapid repeated clicks submit only one order, and product QR links respect stores
that have disabled online payments.

### Courier booking confirmation

Selecting a courier at checkout records the buyer's choice and delivery fee;
it does not summon a rider. For paid pickup orders the seller packs the goods,
opens **Book courier pickup**, attaches the package photo and submits
**Request courier booking**. Drop-off orders use **Book drop-off delivery**;
after confirmation, the seller takes the parcel to the designated station.

Booking requests persist as `booking_pending`, are claimed as
`booking_in_progress` before the provider call, and become `booked` only with a
provider order ID. The seller panel briefly polls pending requests. Booking is
not dispatch: courier movement webhooks establish that the parcel is on its
way. Late earlier-progress webhooks cannot move delivery status backwards.
Manual dispatch and service/digital orders keep their existing flows.

An explicit provider rejection becomes `booking_failed` and permits a
merchant-initiated retry using the saved package photo. Timeouts, malformed
responses and ambiguous server failures become `booking_unknown`; neither
repeated clicks nor repeated background callbacks can book again. Interrupted
pending/in-progress requests and legacy sent-out courier orders without a
provider ID require operator reconciliation, not a blind retry. Check the
Shipbubble booking records before resolving them; if a booking exists, restore
its ID/tracking instead of creating another one.

Selected courier orders cannot auto-pay out merely because their original
payment window elapsed, including when booking is pending, failed or unknown.
They require courier delivery plus the inspection window, or buyer confirmation.
Overdue undelivered/unconfirmed bookings enter the existing admin-review flow.
No schema migration or delivery/outreach flag enablement is part of this change.

### Wallet ledger and financial integrity

Every wallet balance change is recorded in the append-only `wallet_entry` table
(migration `20261220_wallet_ledger`, which records each existing balance as an
opening entry). Change balances only with
`app.models.integrity_models.adjust(user, delta_kobo, kind, reference=...)`.
A `(kind, reference)` pair is unique, so a payment reference cannot credit a
wallet twice and an invoice cannot be fee-charged twice under one kind. An ORM
balance change made without `adjust` is still recorded, as `unattributed`, and
raises an alert. Bulk SQL updates bypass the ORM and must add their own entry,
as `deduct_invoice_balance` does.

The `integrity.reconcile` task runs daily at 05:30 UTC. It checks that balances
equal their ledger, top-up credits match verified Paystack payments (and that
verified top-ups were credited), and recorded manual invoice fees equal their
wallet debits. It also flags unattributed changes and negative balances, then
emails counts only to support@suoops.com. Review alerts under **Admin > Fraud >
Financial integrity**. Only super-admins can resolve alerts or run the check on
demand, and every resolution needs a note. Resolving wallet drift accepts the
current balance with an audited `reconciliation_adjustment` entry; correct a
wrong balance with an admin credit first. Findings that recur reopen.

Receipts, QR verification and the public invoice API report
`payment_confirmation`: `suoops` (a provider verified the money: online
invoices, Bitnob checkouts and charged storefront escrow), `business` (the
business recorded it; SuoOps did not process it) or `under_review`.

### Dependency security checks

The dependency scan workflow fails on both known vulnerabilities and scanner
errors, and attempts to upload its JSON report even on failure. To reproduce the
scan locally, run `pip-audit -r requirements.txt --format json`. The same workflow
runs weekly. Dependabot proposes weekly Python, Docker and Actions updates;
the frontend configuration covers both npm lockfiles and Actions.

The production checks summary records the release suite and container job
results. The latter builds a disposable image, checks its non-root user and
Python dependency consistency, and retains a package inventory for 14 days.
It does not publish the image. Review CodeQL, secret and dependency checks
separately. Never copy raw logs, credentials or customer data into AI prompts.
For assisted remediation, give Copilot the advisory ID and affected package
version, request a minimal compatible update and regression test, then review
the diff and require passing checks before merging.

Both frontend applications use ESLint's flat configuration and the ESLint CLI.
Their Next.js lint plugin is intentionally pinned to 14.2.35 with patched
`glob` 10.5: newer plugin versions depend on the vulnerable `braces` toolchain.
The 21 Next.js rules and recommended/core-web-vitals severities were verified
against the previous plugin. `@eslint/compat` adapts these rules to ESLint 9;
the Next.js application framework and its config package remain on 15.5.27.
Revisit the plugin pin once upstream removes or patches the affected dependency.

The support application now uses Tailwind CSS 4 and `@tailwindcss/postcss`.
Its theme is defined in `app/globals.css`; the former Tailwind configuration
was migrated by the official upgrade tool. Class-name changes preserve the
previous shadow, outline, and gradient behavior. Tailwind 4 requires modern
browsers (Safari 16.4+, Chrome 111+, Firefox 128+), matching the main application's
existing Tailwind 4 requirement.

## Observability & Metrics

Prometheus counters & histograms are exposed via the standard `/metrics` endpoint (enabled when the `prometheus_client` library is installed). Instrumentation lives in `app/metrics.py` behind semantic helper functions.

| Metric | Description |
| ------ | ----------- |
| `invoice_created_total` | Invoices successfully created |
| `invoice_paid_total` | Invoices marked paid |
| `payment_confirmation_latency_seconds` | Histogram: time from creation to payment confirmation |
| `whatsapp_parse_unknown_total` | WhatsApp messages with unknown intent |
| `oauth_logins_total` | Successful OAuth login callbacks |
| `tax_profile_updates_total` | Tax profile update operations |
| `vat_calculations_total` | VAT summaries or calculator hits |
| `compliance_checks_total` | Tax compliance summary requests |

### Usage Pattern
Add new metrics ONLY by defining them in `app/metrics.py` and providing a helper. Call helpers from routes/services:

```python
from app.metrics import tax_profile_updated

def update_tax_profile(...):
  # business logic
  tax_profile_updated()
```

If Prometheus isn't installed, helpers become debug logs (no exceptions).

### Suggested Alerts
Examples (pseudo rules):
* Spike in VAT calculations: `increase(vat_calculations_total[5m]) > 1000`
* Low invoice creation during business hours: `sum(invoice_created_total offset 1h) < EXPECTED_MIN`

See `deploy/prometheus.yml` for base Prometheus config.

## Next Steps

## Developer Tooling: Pre-Push Git Hook

Automated local guard that runs backend `pytest` and frontend `vitest` before allowing a push.

1. Enable shared hooks path (one time):
```bash
git config core.hooksPath .githooks
chmod +x .githooks/pre-push
```
2. Attempt a push; if tests fail the push is blocked with a clear message.
3. To override (emergencies only):
```bash
SKIP_PRE_PUSH=1 git push origin main
```

Hook location: `.githooks/pre-push` (bash) – safe, idempotent, installs missing deps on first run.

Slack integration was removed (can be re-added later with a webhook secret).


## License
Proprietary (add appropriate license text).
