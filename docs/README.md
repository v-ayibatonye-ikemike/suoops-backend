# SuoOps Documentation

For online-enabled merchants, bank transfer is an NGN gateway checkout, not
an instruction to pay the merchant's settlement account. The public pay
endpoint accepts `bank_transfer_only: true` to restrict checkout to transfers.
Never fall back to merchant details when a gateway is unavailable. Offline
merchants retain direct transfer and manual confirmation.

Use `display_number` for customer-facing invoice labels. This is a stable
reference based on the invoice row (e.g. INV-000124), not a per-store
counter. Do not use it for lookups, QR codes, payment URLs or reconciliation;
those continue to use the original `invoice_id`. Only present card payments
when `cards_available` is true.

Apply through `20261219_paid_volume` before starting the API and workers together.
Deploy checkout readers together with the new writers; old readers reject discounted fees.
The invoice's `pricing_paid_count` freezes the number of prior paid sales at creation.
Only cleared manual invoices, Quick Sale and online invoices count per business, based
on `paid_at` since midnight on the first of the month in Africa/Lagos. Exclude storefront,
refunds and payments under review. Changes affect only newly issued invoices.

| Prior paid sales | Manual / Quick Sale (cap) | Online (caps below / from ₦1m) |
| --- | --- | --- |
| 0–14 | 0.2% (₦200) | 1% (₦1,000 / ₦2,000) |
| 15–29 | 0.1% (₦100) | 0.75% (₦750 / ₦1,500) |
| 30–44 | ₦50 | 0.6% (₦600 / ₦1,200) |
| 45–59 | ₦50 | 0.45% (₦450 / ₦900) |
| 60–74 | ₦50 | 0.3% (₦300 / ₦600) |
| 75–89 | ₦50 | 0.15% (₦150 / ₦300) |
| 90+ | ₦50 | ₦50 |

The minimum is ₦50. Only the platform fee changes, not gateway costs.
For `online_fee_kobo`,
NULL means the old billing rules (also used for manual invoices, Quick Sale
and storefront). A non-null `online_fee_kobo` locks the new NGN invoice to
provider checkout, rounded half up to kobo. Honor previously locked fees.
Manual invoices and Quick Sale deduct from the wallet at creation. Storefront fees
are 3% (minimum ₦50): cap ₦2,000 below ₦1m, ₦4,000 exactly at ₦1m, then
₦2,000 more per additional ₦500,000 or part thereof.
Only a verified payment posts `platform_fee_kobo`; the seller pays through
the split or reduced payout, never both. Keep the buyer fee at zero.

Migration `20261217_online_review` leaves all previous activations unaccepted.
Deploy the migration and updated API/workers together; drain old checkout writers
before cutover. Do not roll back to a version that ignores consent. Owners must
POST `{"accepted_terms":"online-collections-v1"}` to `/invoices/enable-online-payments`.
The owner timestamp gates new checkouts, not settlement or reconciliation.
Formerly hidden bank details stay private on pre-migration invoices. New manual
invoices and Quick Sale are wallet-billed without online exposure limits.

For the January 2027 preview, authenticated merchant verification responses include
`remaining_collection_kobo` (null when there is no fixed held limit). Unlike
`order_limit_naira` and `held_limit_naira`, this is in kobo. It is a snapshot
of capacity after outstanding reservations, not a daily allowance, a payout
balance or a promise of approval. Checkout still locks the seller and rechecks
the order, excluding its own reservation on retry. Never expose capacity to buyers.
Unpaid cancellation is final. Do not clear pending payment attempts manually:
confirm provider closure first. Late funds require reconciliation. Do not
roll back to a billing-unaware application after new invoices exist.

This directory contains public-facing documentation for SuoOps platform features and provisional fiscalization readiness (FIRS accreditation pending – no live external gateway integration yet). Any former references to NRS registration are historical and will be phased out; external compliance claims are forward-looking only.

## Files

1. **api-documentation.html** - Complete API reference with authentication, endpoints, rate limits, error handling
2. **service-level-agreement.html** - SLA commitments covering uptime, performance, security, support

## Connected Seller Workflow

The dashboard Inventory page connects existing suppliers and purchase orders to
stock receiving and the shared Expenses records used by dashboard, WhatsApp and
receipt capture. Inventory Adviser drafts open the same purchase-order panel.

- Create a draft with explicit quantities, assign a supplier, then confirm receipt.
  Receiving adds only outstanding quantities, atomically, and retrying does not
  receive goods twice. Stock movements reference the purchase order and supplier.
- Receiving is not payment. After paying a supplier, explicitly record the expense,
  or link an existing expense by the ID shown in Expenses. Linking preserves its
  original channel/source key and does not add spending. One expense links to one
  purchase order; deleting it removes the association without undoing received stock.
- Inventory writes remain owner/admin-only; members can inspect their business's orders.
  Confirmed writes refresh connected inventory, expense, cash, analytics and tax queries.
- Customer activity searches the owner's full saved directory by name, phone or email
  with server-side pagination. Repeat-invoice drafts retain saved phone and email.
  Customer segments keep their existing definitions; page summaries are not global totals.

The API is under `/inventory/purchase-orders`: list/create, supplier assignment via
`PATCH /{id}`, and `POST /{id}/receive`, `/cancel`, `/expense`, `/expense/link`.
Customer search uses `/analytics/customer-insights?search=...&offset=0&limit=20`.
Apply Alembic revision `20261209_purchase_expense` before releasing these API changes,
and release the backend before its matching frontend. Pricing, wallet fees and
ordinary expense-entry behavior are unchanged. This is not a new accrual ledger
or an external bank/accounting integration.

The [WhatsApp business guide](whatsapp-business-guide.md#connected-seller-workspace)
documents the matching confirmed bot commands for purchases, suppliers, receiving,
paid purchase expenses, existing-expense linking, customer search/repeat drafts
and atomic already-paid catalogue sales. Bot actions use the same services and
role checks as the dashboard, with expiring review codes and durable operation
keys for safe retries. Apply the additive `20261209_bot_workflow_keys` migration
before deploying the updated bot.

## Deployment to Public URL

### CAC Registration-Record Lookup

Only FastCAC's [register search](https://docs.fastcac.com/api-reference/lookup/search-cacs-register)
is used, with server-side Bearer authentication. No full-company lookup, officer
check, monitoring, registration or Tax ID operation is performed.

- Set `FASTCAC_API_KEY` securely and enable `FASTCAC_ENABLED` only after account,
  privacy and provider acceptance checks. A live `fc_live_` key is required;
  test keys cannot verify merchant profiles or debit merchant wallets.
- `FASTCAC_CAC_COST_KOBO` defaults to the approved 5,000 kobo (NGN 50).
  `GET /tax/profile/verification-options` supplies availability and the quote.
  `POST /tax/profile/verify-cac` requires `rc_number`, `consent: true` and
  `expected_fee_kobo`. Release the backend before the matching frontend.
- Require one exact register-prefix and number match, a transaction reference,
  and the full saved business name including suffixes. Ignore case and repeated
  or surrounding whitespace only. Reject missing names before lookup and mismatches
  before merchant debit (HTTP 409). Recheck saved records on replay and display;
  a profile rename cannot retain verified status under a different business name.
  Supported registers are BN, RC, IT, LP and
  LLP. Name-only, fuzzy and first-result matching are not accepted. An incomplete
  search without an exact match is unconfirmed, not proof of non-registration.
- This confirms a CAC record exists, not ownership, active status, VAT
  registration or tax compliance. Inactive records can match; their returned
  registry status is included in the immediate result.
- Only confirmed matches debit the merchant. No-match, malformed, ambiguous,
  unavailable and uncertain outcomes do not debit the merchant. FastCAC charges
  completed searches even with no matches; **SuoOps absorbs those provider costs**.
  There are no automatic retries or redirects for this billable GET operation.
- User/profile locks refresh stale ORM state; successful debit and verification
  commit atomically. Confirmed replays return zero charged. Audit records include
  consent time, provider reference/cost and a hashed identifier.
- Historical verification flags are retained, not relabelled as new checks.
  Tax ID entry still accepts current and legacy formats. The compatibility TIN
  endpoint explicitly returns unavailable without a provider call or charge.
  The official [NRS validation portal](https://www.nrs.gov.ng/taxpayer-services/taxpayer-validation)
  can be used separately; a valid Tax ID does not establish VAT liability.

Use the authenticated, non-billable `/v1/ping` for credential acceptance first.
Sandbox searches may access real CAC records despite test-wallet billing; use
only authorised identifiers and keep responses private. Unit tests use mocked
HTTP transports, not provider acceptance or paid live calls.

### International Collections: Integration Boundaries

#### Bitnob live authentication

The read-only Bitnob client verifies a signed `GET /api/whoami` response,
requires `ENV=prod`, and fails closed unless Bitnob reports `live`.
`BITNOB_LIVE_CHECKOUT_ENABLED` defaults to `false`. Keep it off until
reviewed payout and refund reconciliation and the controlled payout pilot are
complete. With the flag off, invoice and storefront checkout do not offer crypto.

For NGN invoices, `crypto_assets` lists the available coins. USDT uses Ethereum.
`BITNOB_BTC_CHECKOUT_ENABLED` (Bitcoin mainnet, 8 decimals) and
`BITNOB_USDC_CHECKOUT_ENABLED` (Ethereum, 6 decimals) default to false.
Apply `20261215_crypto_checkout` before activation. Confirm live quote terms,
address generation, signed deposit format and exact NGN conversion credit for
each new coin in a controlled pilot before enabling public access. A listed
pair alone is not a completed pilot. ETH and SOL are not enabled.

Use `POST /public/invoices/{invoice_id}/crypto/{asset}` or send `crypto_asset`
when placing a storefront order. Continuing locks the coin in the existing
`SUOOPS-{asset}-…` reference. On reload use `crypto_reserved_asset`; never
reinterpret an address or amount as a different coin. Only `awaiting_deposit`
provides an address and `estimated_units` in the coin's smallest units.
Before an NGN deposit, use the selected coin's Bitnob NGN sell rate (maximum
age five minutes), rounding up to the smallest transferable unit. Estimates
refresh on resume and cannot authorize a trade. Request a binding quote only
after a confirmed deposit. Shortfalls require review; only verified NGN
credit can mark an invoice paid. Legacy fixed USDT amounts do not change.
The old `/usdt` endpoint and `usdt_checkout` order field remain USDT-only.
BTC and USDC surplus is recorded for review, never sent via USDT withdrawals.

Store `BITNOB_LIVE_CLIENT_ID` and `BITNOB_LIVE_CLIENT_SECRET` server-side only.
Bitnob must allowlist the application's outbound IP; a successful check from a
developer's workstation does not validate production egress. Never log the
secret, signed headers, or raw provider response. Live authentication confirms
the credential environment, not that any deposit or payout has succeeded.

Migration `20261215_bitnob_reservation` adds a persistent reservation to the
invoice shared by invoice and storefront checkout. A prior online payment
attempt blocks reservation even if initialization failed. A reserved invoice
does not expose transfer instructions or allow alternate provider
initialization. Turning the flag off does not clear a reservation. The
public checkout endpoint is `POST /public/invoices/{invoice_id}/usdt`.

The backend client can validate a short-lived trade quote, request an
Ethereum deposit address under `BITNOB_LIVE_COMPANY_ID`, and validate the raw
body of a `deposit.success` event with `BITNOB_LIVE_WEBHOOK_SECRET`.
Apply `20261215_bitnob_deposits` before configuring `/webhooks/bitnob`. The
webhook records only signed deposits matching the reserved coin, network and
address. It does not convert funds or mark an invoice paid. It can still
record deposits with new Bitnob checkout disabled. Internal assessment
requests a fresh quote and flags shortfalls or multiple deposits for review.
WhatsApp invoice and receipt amounts use the invoice currency, not the seller's
display preference. For example, 200 stored USDT cents displays as USDT 2.00.

Cancelling a pending unfunded USD or USDT reservation closes the SuoOps page
permanently, not a previously copied provider link or blockchain address.
Keep all references. Review late payments using `late_payment_review` on the
Paystack transaction or `deposit_review` on the Bitnob checkout. Do not pay
out, reopen, or ask for another payment while reconciling a late transfer.

New revenue invoices are priced in NGN only. Eligible international card
payments charge NGN; `usd_estimate` uses the CBN checkout rate for display
only and is null when unavailable. The issuer determines the final FX cost.
Eligible buyers can also select an enabled cryptocurrency. Existing USD invoices retain
their signed NGN quote flow.

Legacy fixed USDT invoices require migration `20261215_usdt_invoice` and store
integer USDT cents (10050 = 100.50 USDT, minimum 100 cents). The buyer sends
the exact amount on Ethereum. No prepaid wallet fee applies. For reviewed
conversion supply `expected_usdt_units` (100500000 in this example), a positive
`expected_kobo` minimum gross NGN credit, and the fresh money OTP. Only verified
credit funds escrow; the protection fee is deducted from those proceeds. NGN
invoices retain the original exact `expected_kobo` review contract.

Bitnob's signed dashboard test (`test: true`, the verification message and a
webhook UUID) is accepted either directly or under `data` in a `webhook.test`
event. It returns HTTP 200 with `{"status":"test"}` before any deposit
lookup or write. A successful ping confirms delivery and signature verification,
not payment. Missing or incorrect signatures still return HTTP 400.
Apply `20261215_bitnob_conversion` before the new checkout routes. Reviewed
conversion requires a super-admin and a fresh money-action OTP. It persists one
trade intent, converts only the USDT needed, and records the surplus separately
for review. A failed or ambiguous response does not trigger a retry with a new
reference. A verified NGN balance credit moves the checkout to settlement
review. The invoice is marked paid in the same commit that activates the
buyer-protection hold. Standard payout and refund workers do not process a
Bitnob hold.

For NGN merchant payouts and buyer refunds, deduct the Bitnob transfer fee from
the recipient's gross entitlement. The payout amount plus fee must equal that
entitlement, in kobo. If Bitnob changes the fee after quoting or initialization,
do not finalize. This rule does not authorize an automatic surplus USDT refund.
`20261215_bitnob_bank_transfer` persists the NGN transfer decision and provider
identifiers. The internal bank-transfer endpoint requires a super-admin, a money-action OTP, and an
independently verified ownership case reference. Merchant releases use the
merchant's registered bank details and recheck buyer protection before
finalization. Buyer refunds require a bank account verified against the
recorded buyer. For an ambiguous transfer, use the original reference and
the read-only reconciliation endpoint rather than starting a new transfer.
A confirmed transfer closes the hold as released or refunded; the paid
invoice remains part of the payment history. Keep checkout disabled pending
the controlled live pilot.

Migration `20261215_bitnob_surplus` adds a separate refund intent for the
unconverted USDT. Amounts below 2 USDT remain an open liability for manual
review. At or above 2 USDT, deduct 1 USDT for the documented provider fee.
An independent buyer-wallet verification and evidence record are required;
never use a deposit's sender address as evidence of refund ownership.
The super-admin review endpoint `POST /admin/invoices/{invoice_id}/bitnob-surplus-refund`
requires a fresh money-action OTP. It records the approved withdrawal before
submission. Use its `/reconcile` endpoint after an uncertain result; never send
another withdrawal for the same surplus. Neither operation changes NGN
settlement or the paid invoice.

Keep `BITNOB_SURPLUS_WITHDRAWALS_ENABLED=false` independently of checkout
until Bitnob confirms the live Ethereum fee, amount semantics, and how to get a
settled debit with the chain, destination, and on-chain hash. A sparse ledger
result cannot close a surplus refund. If Bitnob does not provide complete
evidence, reconcile manually without resubmitting.

#### Merchant identity and business eligibility

Apply additive migration `20261212_merchant_verification` before the matching
dashboard and support-console release. CAC checks remain NGN 50 per exact match;
there is no new monthly verification subscription.

- Payment settings expose `/merchant-verification`: CAC lookup, an explicitly
  consented NGN 300 hosted Ninja NIN/selfie/liveness check, authoritative refresh,
  resume and cancellation. SuoOps does not collect/store NIN numbers or selfies.
  The identity fee is **reserved**, not charged, at link creation; ID submission
  makes it billable, including no-match. Unused cancelled/expired links release
  the reservation only after authoritative provider confirmation.
- Before reserving identity fees, match the current account name to the legal
  first and last names and, for businesses, the profile to the CAC name (ignore case
  and extra spaces only). The approval fingerprint now includes the personal
  name; older approvals require re-verification. Only current approval earns
  the storefront badge. Tax ID is optional; local transfers remain available.
- Keep `NINJA_ENABLED=false` until SuoOps has live provider approval, a live
  `sk_` key, approved `vf_` flow, and a per-flow signing secret of at least
  32 characters. The flow must require BVN only for new checks, exact business-sourced legal names,
  age 18+, mandatory face/liveness thresholds of at least 85/90, and no paid AML
  add-ons. Revalidate the actual flow on each operation. Configure the provider's
  signed callback to `/webhooks/ninja`. Existing attempts can still reconcile
  against their original NIN-only flow. During a transition, keep any previously
  used flow and its webhook configuration available for outstanding attempts.
- A provisional registry `outcome=verified` is **not** completed identity.
  Require a completed live session, completion timestamp, matching names and
  actual passing face/liveness scores. On approval, SuoOps rechecks the verified
  identity and the linked payout account name. A platform super-admin records an
  auditable evidence reference and, for businesses, confirms authority and
  director/beneficial owner or proprietor records. Standard business approval
  requires the recorded FastCAC name and registration number match, but does not
  require a fresh registry-status lookup. Opening the admin queue or attempting
  approval never runs a paid registry lookup. A point-in-time registry status
  does not establish how long the business has been operating.
  A personal account for a registered business name still requires sole-proprietor
  evidence. The review queue shows the recorded registry lookup separately; it
  does not override missing biometric proof or a changed payout account.
- Without a verified CAC record, explicitly request `identity_only: true` for
  personal verification against the individual's own payout account. An empty
  `business_rc` denotes this scope. Personal approval never confers business
  status. Adding CAC pauses company payouts until business approval. Owners
  can complete identity before linking the corporate account. Reuse current,
  provider-confirmed identity through `/merchant-verification/business-review`
  with consent and a fresh bank lookup; no new identity fee or expiry extension.
  Personal BN accounts require explicit sole-proprietor evidence.
- A completed `review` outcome is not identity approval. If detail lacks an
  environment flag, require a unique matching verification ID, reference and
  flow in the live-filtered provider list. Webhooks still require an explicit
  live flag. Refresh the existing attempt rather than starting another.
- Hosted limits (per order / outstanding): Basic NGN 200,000 / 500,000;
  Identity NGN 400,000 / 1,000,000. Business approval alone does not confer
  trust exemptions. The dashboard uses server limits. These caps do not
  restrict invoice creation or transfers made directly to a merchant.
- Directory placement does not require verification. Personal approval earns
  Verified Seller; business approval earns Verified Business and is required
  for shopping recommendations.
  A direct storefront link remains usable without approval. Buyers can
  report a merchant via the support email link.
- First Basic payouts and payouts after a bank change require beneficiary
  confirmation. Recheck Identity and Business beneficiaries on new transfers.
  A bank change freezes payouts and holds existing funds for review; do not
  redirect previously held funds to the new beneficiary automatically.
  If bank resolution is unavailable, defer rather than resubmit a transfer.
- Stored names and pending link tokens are encrypted; production rejects
  plaintext fallback. New card collections require current, unexpired approval
  matching business/CAC/bank details and an unflagged account. Approval does not
  override global/provider card controls. Dashboard, WhatsApp and storefronts
  use the same initializer/policy. Local bank transfers do not acquire this
  extra identity requirement, and historical untagged payouts are unchanged.
- Link-creation timeouts retain a durable reservation, never an automatic retry
  or duplicate debit. After two minutes, cancellation can reconcile by reference.
  If still unconfirmed, support must obtain provider no-session/no-charge proof.
  Only a platform super-admin may then release that unconfirmed reservation,
  using `/admin/merchant-verifications/{id}/release-reservation`; the operation
  is audited and idempotent and never approves the merchant.
- Activation still requires an authorised end-to-end live biometric check and
  signed webhook acceptance. Resolve hosted-page analytics forwarding of link
  tokens with the provider before real merchant identities. Sandbox tests alone
  do not satisfy these requirements. No live identity capability is implied by
  shipping this disabled-by-default integration.
- Crypto remains unavailable. Do not enable Bitcoin/stablecoins, advertise
  automatic crypto-to-NGN conversion or switch the collector to Paystack until
  the separate provider, attribution, protected-settlement and refund checks pass.

Paystack supports foreign cards paying NGN-priced transactions, with NGN
settlement net of international fees, subject to international-payment approval.
The customer's issuing bank performs the conversion; this is not USD invoicing
or a platform FX service.

Ordinary invoice links retain bank transfer alongside optional gateway checkout
when the seller has enabled online payments. Storefront orders stay online-only.
The shared web/storefront/WhatsApp initializer explicitly sends NGN and rejects
foreign-priced invoices before creating a transaction or contacting a gateway.
Paystack, not SuoOps, calculates customer processing fees at checkout. Keep
automatic fee pass-through enabled. Wallet top-ups request only the selected
tier. International pricing recommendations cover SuoOps fees only.

Paystack verification must match the recorded principal. Accept a larger
charge only if `requested_amount` equals that principal and the excess exactly
matches `fees` in kobo. `paystack_amounts` separates principal, gross payment,
processor fee, customer share and calculated net; net is not proof of settlement.
International seller deductions exclude the customer share. Preserve the
original principal for existing links, wallet credits and refunds. Before rollout
compare a redacted verification response and matching settlement and refund
records for each payment channel; hold unexplained differences for review.
Settlement membership is keyed by reference, provider transaction ID and
verified gross payment. Conflicting amounts for the same charge block release.
Escrow refunds cover goods, service and delivery once; Paystack's separate
customer surcharge is not added to the refund request.

Keep `PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED=false` until Paystack confirms
international-card approval covers this platform/subaccount use case, card
checkout is enabled, and a live authorised NGN charge and settlement have been
accepted. The flag controls foreign-card availability messaging; Paystack's
account configuration remains authoritative for which cards it accepts.
Fees and settlement timing are not promised as a net invoice amount or instant
bank payout. Do not mark an invoice paid merely from a browser redirect.

Flutterwave also supports international cards after account approval. Our current
Flutterwave collector reuses v3 Standard checkout and the existing held balance
and merchant transfer flow. No new merchant subaccounts or global settlement
preference change is required.

Reuse the existing Flutterwave collection, verification and payout adapters for
the Flutterwave expansion rather than building a separate wallet platform.
Ordinary invoice collections must still be attributed and settled to the correct
seller; a platform payout balance is not a seller settlement by itself.

`ESCROW_COLLECTOR_PROVIDER=flutterwave` selects Flutterwave for online checkout;
it does not change `PRIMARY_PAYMENT_PROVIDER=paystack` for prepaid invoice wallets.
Existing online-payment opt-ins remain valid. Enabling online payments now
records a provider-neutral opt-in after settlement bank details are present.
The same invoice-payment service handles storefront, WhatsApp and dashboard
invoice links. Ordinary checkout first persists a zero-checkout-fee payout record
under refreshed invoice/user locks. Retries reuse it. Storefront records retain
their original service and delivery fees. Ordinary unpaid invoices are not
canceled by the storefront abandoned-order cleanup.
Settings, directory visibility and operator counts recognise both historical
Paystack opt-ins and new Flutterwave opt-ins.

#### Storefront search visibility

With online payments off, a live direct link or QR accepts unpaid carts via
`POST /public/store/{slug}/requests`. The buyer provides a name and phone or email.
`GET /inventory/storefront` distinguishes an active direct link (`link_active`)
from marketplace discovery (`live_in_search`). An active link can have zero listed items.
Physical orders can include `delivery_address` (4–200 characters). This carries
over to the authenticated invoice detail, not the public payment page or alert.
One optional `reference_photo` (base64 JPEG, PNG or WebP, up to 600,000 encoded
characters and 2 MP) illustrates the selected listings without changing prices.
The inbox returns `has_photo`; fetch the sanitized WebP from
`GET /inventory/storefront/requests/{id}/photo` or `storefront_photo` on the
authenticated invoice after conversion.
The seller receives an email (verified WhatsApp fallback) and can review requests
in Customer orders. `GET /inventory/storefront/requests` lists pending requests
without buyer contact details or the full address: it returns `has_phone`,
`has_email` and a `delivery_area` (the address's last parts without numbers).
Converting a request ignores any client-supplied contact and sends the invoice to
the request's phone or email; contacts then appear in active orders.
`DELETE /inventory/storefront/requests/{id}` declines one, clears the buyer's
contact details, address and photo, and emails the buyer when possible. No payment,
inventory reservation, courier booking, escrow or platform fee is triggered by the
request. Only the seller can issue a manual invoice via `POST /invoices/` with
`storefront_request_id`; the normal wallet fee applies and, in that transaction,
the request becomes `invoiced` and links to the invoice. If online payments are
now on, direct the buyer to checkout.

#### Order tracking

Physical requests carry `fulfilment_method` (`pickup` or `delivery`; delivery needs
`delivery_address`; omitted values are inferred from the address). Any request
can carry a timezone-aware `needed_by` within six months. The request response
returns a private `tracking_url` (`/track/{token}`), also exposed as `tracking_url`
on the public invoice. `GET /public/orders/{token}` returns the store's branding,
stage, checklist, items, amount, needed-by time and a payment link while unpaid;
it never returns the buyer's contact details or address. Stages are `received`,
`invoice_sent`, `paid`, `preparing`, `ready` or `out_for_delivery`, `completed`,
`declined` and `cancelled`. Payment comes from the invoice; the seller advances
fulfilment forward only with `POST /inventory/storefront/requests/{id}/progress`
(`preparing`, `ready` for pickup and service orders or `out_for_delivery`, then
`completed`). Buyers with an email are notified at each step.
`GET /inventory/storefront/requests/active` lists invoiced, uncancelled and
incomplete orders, soonest needed first. `GET /inventory/storefront/requests/schedule`
totals listed items per Lagos day for overdue days and the next 14 days.

#### Bookings, deposits, repeat orders and share cards

Booking slots (`app/services/booking_slots.py`): a request whose cart holds only
services, at a store with opening hours, is a booking. Its length is the sum of
each service's `duration_minutes` (default 60) times quantity. Slots start every
30 minutes (Lagos), end by closing time and are at least an hour away.
`GET /public/store/{slug}/slots?date=YYYY-MM-DD&minutes=N` lists free starts; a
slot is free while fewer than the business's `booking_capacity` (default 1)
pending or invoiced bookings overlap it. Declined or cancelled bookings free the
time. The request endpoint requires a free slot and re-checks it under the store
row lock, so two buyers can't take the last place (409 "no longer available").
Times are stored in UTC. The store shows a Book button on service items and a
required day and time picker.

Service-only requests with `needed_by` must start within the store's Lagos opening
hours when hours are set. Converting a request with `deposit_amount` issues a
one-line deposit invoice (deposit and balance each at least the minimum sale; no
discount) and stores the agreed order total and lines on the request. After the
deposit invoice is paid, `POST /invoices/` with `storefront_request_id` and
`request_balance: true` issues the server-computed balance invoice; a cancelled
balance can be reissued. Each invoice charges the normal manual fee. Deposit and
balance amounts sum to the order total for revenue, and product stock moves once
from the agreed lines when the balance invoice is paid. Tracking adds the
`deposit_paid` stage and points `pay_url` at the next unpaid invoice.
`GET`/`PUT /inventory/storefront/requests/{id}/measurements` store up to 30
name/value entries per business and buyer phone (or email); they are never
shared across businesses.
Tracking lines include `product_id`; `/store/{slug}?reorder={token}` refills the
cart, and the completion email carries that link.
Buyer and seller order messages use WhatsApp only inside the free 24-hour
customer-service window (no templates), and email otherwise. A buyer opens the
window by sending SuoOps their tracking code (`TRK-{token}`, prefilled by the
"Get updates on WhatsApp" link), which links that chat to the order
(`whatsapp_updates_to`); a phone buyer already chatting with SuoOps is reached
without linking. Replying `TRACK` lists their open orders and reopens the window.
`storefront.order_reminders` runs hourly: one email to the buyer when an order is
due within 24 hours, one email when an order invoice is unpaid after 48 hours,
and one digest to the seller (email, then verified WhatsApp) for requests waiting
over 12 hours. `GET /inventory/storefront/top-customers` ranks buyers by paid NGN
revenue (default 90 days). `GET /inventory/products/{id}/share-card?layout=story|square`
returns a PNG with the photo, storefront price, brand and an order QR; it needs
an active storefront and a selling price.
`GET /inventory/storefront/share-card?layout=story|square` returns the store's
business card: logo, name, description, city, opening hours, up to three product
photos and a "Scan to order" QR for the store link (Settings, next to QR code).

`GET /admin/storefronts` uses the public directory's SQL checks. Active, enabled,
unflagged stores need a link, logo, description, state, online payments and a
shopper-ready product. `not_live_reasons` is empty only for discoverable stores.
`verification_reasons` separately explains why a basic merchant has no badge.
On storefronts, search and public invoices, `merchant_tier` is `basic` (no badge),
`identity` (Verified Seller) or `business` (Verified Business). The legacy
`merchant_verified` flag remains business-only. Eligibility is recomputed on read.
Listing never grants higher limits, faster settlement, card access or AI access.
Use `criteria=live`, `hidden` or `live_unverified` (a subset of live) before
pagination. Counts reflect the name and moderation filters, before criteria.
`counts.truncated=1` means the admin list cap was reached; narrow the search.
Direct store links and active moderation status do not imply search eligibility.

For eligible personal accounts the bank may include one middle name between
the submitted first and last names. A middle name already on the profile must
match the bank. The saved bank name must match a fresh lookup; provider identity
checks and reviewer approval still apply. Companies require a company account.

#### Transfer references

Every invoice has `payment_reference` (`SUO-` plus its id in Crockford base 32,
at least four characters; see `app/utils/payment_reference.py`), returned on
merchant invoices and on the public invoice for revenue invoices. The payment page
asks buyers to add it to their transfer description. Invoice search
(`GET /invoices/?search=`) recognises a reference anywhere in the text, so a seller
can paste a whole bank narration; matching is limited to the seller's invoices and
tolerates case, spaces, punctuation and O/I/L typed for 0/1. The reference only
helps sellers find invoices; confirming payment stays a seller decision.

#### Part payments and matching transfers

Manual NGN invoices (not online, crypto or USD checkout) can be paid in parts.
`POST /invoices/{id}/payments` records money received (`app/services/invoice_payments.py`);
it updates `amount_paid`, and the payment that clears `balance_due` marks the invoice
paid through the normal status flow (receipt, stock, revenue). Part-paid invoices
stay `pending`, reminders ask only for the balance, and the public pay page shows
the balance and hides online options. Payments can be removed while the invoice is open.

`POST /invoices/match-transfers` takes pasted bank alerts, a bank app list or a CSV
statement and suggests the unpaid invoice for each money-in amount
(`app/services/transfer_matching.py`): a `SUO-` reference first, then a unique
amount (preferring the payer's name), otherwise a short list to choose from,
including part payments by name. It records nothing; the seller records each
payment with the credit text as `source_text`, and a fingerprint stops the same
transfer being recorded twice.

#### Announcements

Admins write announcements at `/admin/announcements` (`app/api/routes_admin_announcements.py`):
subject, headline, a plain-text body (blank line = paragraph, `## ` heading,
`- ` bullet, `**bold**`, `{first_name}`), an optional button to a suoops.com page
and an optional WhatsApp version. `POST /admin/announcements/images` stores an
image (PNG, JPG or WEBP up to 5MB, re-encoded without metadata as JPG or PNG) and
returns its permanent `/public/announcement-images/` address. It is placed with
`![description](address)` on its own line; other image hosts and images without a
description are rejected. Preview and "send test to me" are open to any
admin; sending is super-admin only and must confirm the current recipient count.
Delivery runs in Celery (`announcement.send_admin_announcement`) to every business
with an email that is not flagged, suspended, opted out of business emails or on
the bounce/complaint suppression list, with an unsubscribe link and
`List-Unsubscribe` header. WhatsApp goes only to verified numbers inside the free
24-hour window. `user_email_log` records each delivery, so nobody gets the same
announcement twice and a rerun resumes.

#### Concierge setup

Admins can set up a business's order or booking page for them at
`/admin/concierge?id=<user id>` (linked from Businesses and after Onboard), via
`/admin/concierge/{user_id}` endpoints (`app/api/routes_admin_concierge.py`).
Every write needs a recorded owner agreement (`consent`, with a note) from the
last 48 hours; accounts created through `/admin/sme-onboard` get one
automatically. Admins can edit page settings and opening hours (bookings must
fall inside them), the logo, and products or bookable services, including a
pasted price list (`Chocolate cake – 25000`, `₦18,500`, `5k`). Products added
this way have stock tracking off. Handover sends the owner their link on
WhatsApp inside the free 24-hour window, otherwise by email. Every step is
stored in `concierge_log` and the audit log. Bank, payout, wallet, invoices,
customers and messages are not reachable through concierge.

#### Social share metrics

`GET /admin/metrics/share?period=week|month|half|year&which=last|current`
(`app/api/routes_admin_share.py`) returns the numbers for a branded closing image:
businesses that joined, total and active businesses, invoices created, value of
invoices paid, storefront orders (requests plus paid online orders), expenses
tracked (unflagged) and receipts issued. Periods follow Lagos time; `last` is the
most recent completed week (Monday start), month, half-year (H1/H2) or year, and
`current` runs to now. Test and flagged accounts are excluded from every number,
and SuoOps earnings are never returned. The admin app renders the images at
`/admin/metrics/share` (square, Story and wide; carousels for half-year and year).

#### Automatic merchant routing

Set `ESCROW_TRUSTED_COLLECTOR_PROVIDER=flutterwave` to opt in to trust-based
collection routing. Business-verified merchants use that provider; basic and
identity-only merchants use `ESCROW_COLLECTOR_PROVIDER`. The business tier requires
approved, unexpired identity review, matching CAC/business and payout details,
and no review flag. Eligibility is re-evaluated for each new payment, including
under the checkout lock. Losing verification returns new payments to the default
rail and disables cards; it does not migrate existing payments.

For a Flutterwave-first launch set both collector settings to `flutterwave`.
After Paystack approval and acceptance testing, change only
`ESCROW_TRUSTED_COLLECTOR_PROVIDER=paystack` to move business-verified merchants'
new payments to Paystack while other tiers remain on Flutterwave. Each selected
rail needs its secret and working verification, refund and payout configuration.
Missing configuration fails explicitly; there is no automatic retry on the other
provider after a gateway failure.

With routing enabled, both rails collect into their own platform balance using
the existing escrow/payout records and provider-neutral merchant opt-in. No new
seller subaccount is required when the trusted route changes. Card availability
uses the selected provider's international approval flag and still requires
business verification and `ESCROW_HOLD_BANK_TRANSFER_ONLY=false`.
Each transaction records its collector and merchant tier. Verification, refunds
and payouts continue on the recorded rails even after routing configuration or
merchant eligibility changes. Invoice wallets remain on Paystack.

Paystack verified-business rollout: deploy the settlement checks to API and
payout workers first. Before activation reconcile an authorized live foreign-card
NGN charge against its successful main-account settlement and the corresponding
net Paystack balance credit. The [Settlement API](https://paystack.com/docs/api/settlement/)
proves membership, not the destination. Confirm Settle to Balance separately.
Do not enable if this reconciliation fails or if transfer access is unavailable.

Keep escrow on and the ordinary collector on Flutterwave. Set
`ESCROW_TRUSTED_COLLECTOR_PROVIDER=paystack`,
`PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED=true` and
`ESCROW_HOLD_BANK_TRANSFER_ONLY=false` consistently across API and workers.
Leave Flutterwave card approval off. Verify invoice and storefront readiness
and reconcile one authorized NGN payout to the verified account after holds.
Restore transfer-only mode and prior routing to pause new card checkouts.
Outstanding Paystack cards still require exact live NGN settlement membership
(reference, verified transaction ID and gross kobo) for single and batch payouts.
Only a verified bank_transfer channel skips this additional card check.

Routing does not promise faster processing or instant settlement, shorten existing
buyer-protection windows, or bypass risk, cooldown or settlement-evidence checks.
The existing stronger track-record rules for exposure limits and protection
windows are unchanged. Leave the trusted collector setting unset to preserve
legacy single-provider/subaccount behavior.

Domestic pricing is unchanged. For verified foreign-issued Paystack cards,
deduct the verified processing cost from seller proceeds. Credit the manual
wallet fee up to the storefront commission; storefront checkout already covers
that commission. Preserve gross refund amounts. Missing pricing evidence holds
the payout. The authenticated `/invoices/international-quote` takes `target_kobo`
and `amex`; it estimates 3.9% + NGN 100 or 4.5%, not a guaranteed bank credit.

`USD_NGN_CHECKOUT_ENABLED` (off by default) allows eligible USD revenue invoices
to use the verified-business Paystack balance route. The customer sees the USD
invoice and accepts a five-minute NGN quote before redirecting. Quotes use a
latest published CBN NFEM weighted-average rate, with the rate date shown to the
buyer and no markup or analytics fallback. New quotes pause if the CBN feed is
unavailable or its latest observation is older than the previous weekday (Lagos
time, including after public holidays until a fresh rate is published). Existing
initialized checkouts retain their locked amounts. Paystack
charges NGN; the invoice stays USD, while the verified charge, escrow, refund
and payout use NGN. An initialized checkout keeps its original amount and
reference when resumed. If initialization has an uncertain outcome, reconcile
that reference before replacing the invoice; do not generate a second charge.

Keep `ESCROW_HOLD_BANK_TRANSFER_ONLY=true` until card acceptance is approved.
For the approved account set it to `false` to request exactly `card,banktransfer`,
and set `FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED=true` for foreign-card
messaging. This is separate from the Paystack approval flag. Keep the existing
platform payout-balance settlement preference and customer-borne transaction/
international processing fees; fees and bank FX rates still apply.

Card-enabled collections record their provider identity from authoritative
verification, never webhook assertions. The existing card-risk and buyer-
protection controls remain in force. Both individual and batched payouts require
the exact transaction ID and reference in a completed NGN `wallet`/`autowallet`
settlement before paying out card or unknown-method collections. Missing evidence,
provider failures, pending settlements, foreign balances and bank settlements
do not authorize a payout. There is no T+1 assumption for foreign cards:
Flutterwave documents T+5 business days, with possible holiday extensions.
Authoritatively verified bank transfers retain the existing T+1 gate.
The original collection rail remains authoritative for refunds and payouts.
Bank-change cooldown and disabled opt-ins prevent new checkout.
Paid means collection confirmed, not instant merchant bank credit.

All Flutterwave API calls (checkout initialization, verification, refunds,
bank lookup, balances and payouts) use `PAYSTACK_PROXY` when configured. The
legacy `FLUTTERWAVE_TRANSFER_PROXY` is used only if `PAYSTACK_PROXY` is unset.
This keeps both providers on the same configured egress even if the legacy
setting points at an old proxy. With neither setting configured, connections
are direct; a configured proxy failure never triggers a direct retry.
Whitelist the proxy's actual public egress address in Flutterwave, not the
application server's address or an administrator's browser IP. Verify the live
egress and an authenticated, read-only provider request before activation.
For raw-mode container environment files, clear a proxy with an unquoted empty
value, not literal quote characters. Confirm the effective application settings
after a configuration refresh; a healthy API alone does not validate payouts.

When using per-transaction `payment_options`, disable the dashboard's preferred
payment-method override. Flutterwave's [payment-method guide](https://developer.flutterwave.com/docs/collections-inflow/payment-methods)
requires this for request-level restrictions to apply. Bank-transfer-only mode
must request only `banktransfer`; the explicit card rollout requests only
`card,banktransfer`, never every method by omitting the option.

Flutterwave's separate [stablecoin API](https://developer.flutterwave.com/docs/payout-outflow/stablecoins)
documents USDT, USDC and RLUSD receiving and fiat conversions, including NGN.
Bitcoin is not listed. Existing v3 credentials/integration do not establish v4
wallet access, merchant eligibility or automatic invoice reconciliation. No
stablecoin checkout or production activation is implemented by the CAC change.
Dashboard wallet availability is not proof of automated invoice collection or
conversion. Confirm the account's supported asset/network, minimum deposit,
funding/conversion fees, invoice attribution and NGN payout before offering it
to merchants. Do not publish a shared platform wallet as though it were a
merchant-specific, automatically reconciled invoice address.

### Option 1: GitHub Pages (Lightweight Public Hosting)

```bash
# 1. Create docs branch
git checkout -b gh-pages

# 2. Copy documentation files to root
cp docs/api-documentation.html index.html
cp docs/service-level-agreement.html sla.html

# 3. Create simple index page (optional)
cat > landing.html << 'EOF'
<!DOCTYPE html>
<html>
<head>
    <title>SuoOps Documentation</title>
    <meta charset="UTF-8">
    <style>
        body { font-family: system-ui; max-width: 600px; margin: 100px auto; text-align: center; }
        a { display: block; margin: 20px; padding: 20px; background: #667eea; color: white; text-decoration: none; border-radius: 8px; }
    </style>
</head>
<body>
    <h1>SuoOps Documentation</h1>
    <a href="index.html">API Documentation</a>
    <a href="sla.html">Service Level Agreement</a>
</body>
</html>
EOF

# 4. Push to GitHub
git add .
git commit -m "docs: Deploy documentation to GitHub Pages"
git push origin gh-pages

# 5. Enable GitHub Pages in repository settings
# Settings → Pages → Source: gh-pages branch → Save
```

**Public URLs will be:**
- API Docs: `https://yourusername.github.io/suopay.io/index.html`
- SLA: `https://yourusername.github.io/suopay.io/sla.html`

### Option 2: AWS S3 + CloudFront (Enterprise)

```bash
# 1. Create S3 bucket
aws s3 mb s3://docs.suoops.com

# 2. Upload files
aws s3 sync docs/ s3://docs.suoops.com --acl public-read

# 3. Enable static website hosting
aws s3 website s3://docs.suoops.com --index-document api-documentation.html

# 4. Create CloudFront distribution (optional, for CDN)
aws cloudfront create-distribution --origin-domain-name docs.suoops.com.s3-website-us-east-1.amazonaws.com
```

## Accreditation & External Integration (Forward-Looking)

Public URLs (API docs, SLA) will support future accreditation submissions. Until FIRS accreditation is granted, they represent provisional capabilities only:

1. **API Documentation URL:** `https://docs.suoops.com/api`
2. **SLA Document URL:** `https://docs.suoops.com/sla`
3. **(Optional)** Privacy/Security Policy URLs (to be added pre-accreditation)

## Local Testing

```bash
# Serve locally on port 8000
cd docs
python3 -m http.server 8000

# Open in browser:
# http://localhost:8000/api-documentation.html
# http://localhost:8000/service-level-agreement.html
```

## Maintenance

- **Updates:** Edit HTML files directly, redeploy using chosen method
- **Versioning:** Include version number and date in footer (already added)
- **Compliance:** Review quarterly for evolving FIRS e-invoicing guidance
- **Feedback:** Send updates to support@suoops.com

## Security Notes

- ✅ No sensitive data in public docs
- ✅ API keys shown as examples only (`sk_test_...`)
- ✅ Contact information uses placeholders (+234-xxx-xxx-xxxx)
- ✅ All examples use test data

## Next Steps

1. ✅ Documentation created (api-documentation.html, service-level-agreement.html)
2. ⏳ Deploy to public URL using one of the methods above
3. ⏳ Prepare accreditation dossier (architecture, security, SLA) – pending
4. ⏳ Add actual phone numbers and support emails before production
5. ⏳ Add privacy & security policy pages (pre-accreditation)

---
DISCLAIMER: Documentation describes provisional fiscalization readiness. No live external regulatory transmission occurs until accreditation approval; all gateway references are roadmap items.
