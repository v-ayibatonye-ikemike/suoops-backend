# SuoOps Documentation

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
- Only one exact register-prefix **and** number match with a registered name
  and transaction reference counts. Supported registers are BN, RC, IT, LP and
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

Paystack supports foreign cards paying NGN-priced transactions, with NGN
settlement net of international fees, subject to international-payment approval.
The customer's issuing bank performs the conversion; this is not USD invoicing
or a platform FX service.

Ordinary invoice links retain bank transfer alongside optional gateway checkout
when the seller has enabled online payments. Storefront orders stay online-only.
The shared web/storefront/WhatsApp initializer explicitly sends NGN and rejects
foreign-priced invoices before creating a transaction or contacting a gateway.
No domestic-fee gross-up is used for these invoice collections.

Keep `PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED=false` until Paystack confirms
international-card approval covers this platform/subaccount use case, card
checkout is enabled, and a live authorised NGN charge and settlement have been
accepted. The flag controls foreign-card availability messaging; Paystack's
account configuration remains authoritative for which cards it accepts.
Fees and settlement timing are not promised as a net invoice amount or instant
bank payout. Do not mark an invoice paid merely from a browser redirect.

Flutterwave also supports international cards after account approval. Our current
Flutterwave collector reuses v3 Standard checkout for both seller splits and
buyer-protection holds. Keep bank-transfer-only hold protection intact; do not
enable cards on held orders merely to add international payments.

Reuse the existing Flutterwave collection, verification and payout adapters for
the Flutterwave expansion rather than building a separate wallet platform.
Ordinary invoice collections must still be attributed and settled to the correct
seller; a platform payout balance is not a seller settlement by itself.

`ESCROW_COLLECTOR_PROVIDER=flutterwave` selects Flutterwave for protected checkout;
it does not change `PRIMARY_PAYMENT_PROVIDER=paystack` for prepaid invoice wallets.
Existing online-payment opt-ins remain valid. Enabling online payments now
registers a Flutterwave bank subaccount on Flutterwave deployments. Ordinary
checkout lazily confirms the same mapping for previously enabled merchants.
With seller splits enabled, ordinary customer checkout also uses Flutterwave.
Before activation, the rollout deliberately preserves legacy Paystack ordinary
checkout and merchant activation; protected checkout is unchanged. This is a
deployment gate, not a fallback when a Flutterwave request fails.
Settings, directory visibility and operator counts recognise both historical
Paystack opt-ins and new Flutterwave opt-ins.

Non-held checkout uses `transaction_charge_type=flat`: the platform retains the
specified commission and the merchant receives the remainder after provider fees.
Ordinary business invoices already paid their creation fee from the wallet, so
their checkout commission is zero. Never use a full-gross `flat_subaccount`
allocation: fees or stamp duty can make it exceed the settlement amount and send
the entire settlement to the main account instead.

Keep `FLUTTERWAVE_SELLER_SPLITS_ENABLED=false` until automatic subaccount
settlement is confirmed on the live account. Flutterwave documents that splits
require automatic, not manual, settlement. Do not redirect protected-order funds
out of the platform payout balance to achieve this. After provider acceptance,
enable seller splits and set `FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED=true`
only for the approved international-card account. This is separate from the
Paystack approval flag.

Merchant mappings are checked against the exact bank code/account, serialized
under a refreshed user-row lock, and reused without a second provider call.
Changing bank details requires a new confirmed mapping; direct checkout respects
the existing payout security cooldown. An unconfirmed setup never issues a
payable checkout link and never falls back to Paystack or a platform-only charge.
Split transactions record the actual provider and merchant destination.
Webhooks and checkout returns verify the original collection before marking the
invoice paid; only recorded seller splits bypass the escrow-record requirement.
Invoice paid means collection confirmed, not proof the merchant's bank has
received settlement.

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
requires this for request-level restrictions to apply. In particular, keep
protected checkout requests restricted to `banktransfer`; international-card
enablement must not silently broaden their accepted methods.

Flutterwave's separate [v4 stablecoin API](https://developer.flutterwave.com/v4/docs/stablecoins)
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
