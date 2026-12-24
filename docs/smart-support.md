# Smart support

The web assistant and help center reuse `support_tickets` and its existing
admin queue/response workflow. There is no separate incident service or provider.

## Release order

Apply migration `20261208_smart_support` **after**
`20261208_invoice_delivery` (the delivery workstream's migration), then release
the frontend. The nullable ownership fields preserve existing tickets.
Downgrade refuses to discard account ownership or incident metadata; archive
account-linked tickets before attempting it. Do not backfill ownership
by email: public contact email is not proof of account ownership.

## Customer APIs

All private routes use the existing access-token dependency and rate limiter:

| Route | Request | Result |
| --- | --- | --- |
| `GET /support/tickets` | authenticated, 30/minute | newest 50 tickets owned by the actor |
| `POST /support/tickets` | `{subject, message, category?}`, 5/minute | 201, persisted ticket; identical retries within 10 minutes reuse it |
| `POST /support/tickets/{id}/details` | `{message}`, 5/minute | actor-owned ticket with appended details, reopened for triage; last identical retry is idempotent |
| `POST /support/incidents` | `{source: "web_error", location}`, 5/minute | `{reference: "WEB-123"}` only after persistence; 429 if capture cannot create/associate a ticket |

Customer ticket responses contain only `id`, `reference`, `subject`, `message`,
`status`, `response`, and `created_at`. Other owners' IDs return 404 on update.
Internal notes, email, assignment and private admin context are never returned.
The existing public `POST /support/contact` still works without authentication,
returns a numeric receipt, and now deduplicates identical ten-minute retries
without resending email. Its tickets cannot be retrieved by guessing an email.

## Automatic capture and safety

Unexpected authenticated dashboard exceptions and HTTP/application 5xx failures
create or associate a ticket in a separate database session. Responses preserve
the failure status and add `cid`, nullable `support_reference`, `support_url`
and `reporting_status`. Capture failure is logged and explicitly reported as
unavailable; it must never claim a ticket exists. Client API errors show this
reference without reporting the same failure a second time.

Deliberate public checkout, auth, webhook, admin, health and metrics error
contracts remain unchanged. Public/bot traffic, validation/auth failures and
the support reporter itself do not open automatic tickets. Dashboard render
errors use the authenticated incident endpoint; reporting that endpoint's
failure never recursively reports itself.

Capture stores only an allowlisted source, normalized dashboard section,
server-generated correlation ID and occurrence count. It never accepts exception
text, stack traces, headers, request bodies, URL parameters, invoice IDs, payment
details or customer text. Each actor/source/section associates with an active
ticket for 24 hours, with at most five new automatic tickets per actor per
rolling day. Resolved tickets are not silently reused. PostgreSQL transaction
advisory locks serialize deduplication across workers; SQLite tests validate the
functional contract, not production lock contention. Every new incident is
visible in the existing admin support queue. New tickets trigger a support alert
and a confirmation when the requester has a valid email; repeat occurrences
do not send new messages. Email alerts omit private diagnostic details.

The shared WhatsApp outbox also reports committed invoice failures, exhausted
retries, ambiguous provider outcomes, failed delivery receipts and interrupted
senders. The owner is looked up from the persisted invoice, never a request-supplied
ID or recipient number. Provider classifications are allowlisted; provider bodies,
PDF links, invoice IDs and recipient details are not copied into tickets. Only
Meta's numeric error code from a failed receipt is kept, as `provider_code` in
the internal notes. Code 131026 (undeliverable) also tells the merchant to check
the customer's number; other codes keep the general review message.
Queued retries, test sends, merchant acknowledgements and delayed PDFs do not
open tickets. Duplicate failed receipts do not increase the occurrence count.
Later PDF delivery takes precedence over an older failed invitation. An uncertain
send opens a review ticket, not an automatic resend or a duplicate invoice.

Saving a ticket emails the admin response only when its text is new or its last
email failed. Saving other edits does not resend it or change the chosen status.

The dashboard has a persistent **Help & tickets** link on desktop and mobile,
plus a notice on server failures and render-error recovery screens. Customers
can create requests, add details to the same reference, see their tickets and
read staff responses. An independent public contact link remains available when
the dashboard itself cannot load. A browser/API reporting failure is explicitly
shown as unconfirmed, never as a successful ticket.

## Grounded assistance

`support_knowledge.py` contains reviewed product guidance and source links.
Deterministic retrieval runs before navigation matching for issue-oriented
questions. For unknown issues, the existing governed `web_navigation` gateway
may select only a reviewed article ID (or `unknown`), never unrestricted fixes.
AI opt-outs, workspace preferences, provider configuration and quotas continue
to apply. Only the question is sent through the gateway's existing redaction;
account records are not sent to the provider.

Wallet context is a read-only lookup for the actor's own data-owner account;
team members do not receive another owner's wallet balance. Unresolved issues,
explicit human escalation and provider/response-validation failures get a
deduplicated support reference when persistence succeeds. The existing navigation
shortcuts remain available after provider failure.

Answers explain uncertainty, use prepaid-wallet terminology, tell already-charged
customers **not to pay again**, and never verify settlement, change balances,
mark invoices paid, send messages or bypass ownership. Public support pages do
not copy tokens across domains: account guidance and private tickets open in the
signed-in main dashboard. Old public/BOT receipts remain referenceable to staff,
but are not automatically claimed as private account tickets.

## Validation

Run `pytest tests/test_smart_support.py tests/test_web_assistant.py` with the
project environment. Tests mock all AI providers and support email sends.
Shared error-handler compatibility is covered by
`test_storefront_checkout_safety.py`, `test_seller_dispatch.py`, and
`test_admin_auth_coverage.py`. No test requires real customer data or payments.
