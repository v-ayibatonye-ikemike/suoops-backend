# Dashboard invoice drafts

`POST /invoices/interpret` is authenticated and limited to 30 requests per minute.
It reuses the WhatsApp invoice grammar and shared exact quantity/price resolution.
It does not create invoices or customers, debit wallets, send notifications, or
call an external AI provider.

The request contains `text` (1-4000 characters), the explicitly selected `currency`
(`NGN` or `USD`), and optional `choices` keyed by line index (`total` or `each`).
Unknown fields and stale choices are rejected. Text mentioning a different
currency requires the user to select the matching currency; prices are never
silently converted.

The response contains a `draft`, `ambiguities`, `missing_fields`, and `guidance`.
Money is serialized as decimal strings. Partial drafts preserve missing values.
Ambiguous quantity/price combinations offer separate line-total and price-each
options. Totals that cannot be split to two decimal places are unavailable, not
silently rounded. Explicit inconsistent totals and invalid quantities/prices
return actionable validation errors.

The dashboard previews the draft before applying it to empty native form fields.
Existing customer details, dates and item rows are preserved, including edits
made while interpretation is pending. Changing text/currency, resetting the form,
or closing it invalidates stale results. Only the normal, explicit create action
saves the reviewed invoice and uses the existing wallet and durable delivery flow.

## Dashboard hierarchy

Money figures are shown before onboarding guidance or operational nudges. Recent
invoices come before status summaries on mobile. Business briefings, account
health and product tips remain available under an expandable section and are
loaded only when opened. Wallet-blocking alerts and account setup remain visible.
Desktop navigation prioritizes invoices, collections and inventory, with other
destinations under More. Help remains visible in the header on all screen sizes.
The invoice drawer has one compact WhatsApp alternative, not repeated promotional
cards above the web form.

## Validation

Run the invoice interpretation, natural-language, guided edit, pending-price and
WhatsApp outbox tests. Frontend coverage includes description-helper and form
integration, dashboard hierarchy, navigation, cash totals and activation tests.
No live customer data, messages or financial transactions are required.
