# Annual tax identity

Regeneration retains an attached PDF only when report values, income regime,
revenue basis and gross totals are unchanged and regeneration is not forced.

PIT estimates and bands are annual only. Day, week and month reports keep income, expenses and profit but return null PIT, never a zero allowance-based estimate. Regenerate old reports before relying on their contents.

Reports snapshot the regime and CIT mode when generated. Missing or ambiguous legal forms require review. Only PIT profiles get a personal estimate. Company scenarios compare 0% with 30% of nonnegative recorded period profit; they do not grant an exemption. External sales inform annual classification only, not period profit. Estimates exclude unrecorded deductions and are not returns.

Apply Alembic `20261216_tax_identity`. Authenticated `GET` and `PUT /tax/identity?year=2026`
(2020–2100) return the same object as `app.services.tax_identity.get_identity(db, user_id, year)`.
GET is read-only. PUT updates only supplied fields for that account and year:

```json
{"entity":"ltd","external_turnover":"0.00","fixed_assets":"10000.00","professional_services":false,"declared_turnover":null}
```

Amounts are nonnegative NGN (up to 16 integral digits and two decimals); responses
use decimal strings. Assets, professional status and declared total can be cleared
with null. Confirm zero external sales explicitly. Legacy unscoped profile defaults
are not declarations. Matched verified CAC LP/LLP or RC with explicit Ltd/PLC
suffix takes precedence; BN alone does not establish ownership. `source` is
`verified`, `declared` or `unknown`. Individuals (`individual`, `sole_proprietor`)
use PIT, `ltd`/`plc` CIT, `partnership`/`other`/`unknown` require review.

`turnover` = `recorded_turnover` + `external_turnover`; `declared_turnover` is
comparison only. Count each paid revenue invoice once by Lagos payment year,
including storefront and quick sales. Full escrow refunds reverse the original
sale; paid credit/credit_note/refund entries reduce receipts in their own year.
No independent partial-refund ledger is inferred. USD uses collected escrow gross,
USDT checkout proceeds; missing conversions are excluded and flagged. Missing
payment dates use creation date with a warning. Check `alerts` for gaps, changes
since confirmation, discrepancies and proximity (10%) to thresholds.

`size` is analytics only: micro below ₦3m, small through ₦100m, medium through
₦500m, large above; absent evidence, negative totals or incomplete records are
unclassified. `cit_mode` is standard for companies above ₦100m, assets above
₦250m or professional services; otherwise scenarios only with complete inputs,
review when uncertain or not CIT. The >₦50m–₦100m band is disputed. No exemption,
assessment or filing is made. Legacy profile/check/compliance responses show
current analytics size, not confirmed eligibility; exemption flags are null,
benefits are not asserted and the rates map retains only VAT.
