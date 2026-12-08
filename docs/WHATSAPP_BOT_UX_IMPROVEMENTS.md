# WhatsApp Bot UX Improvements

## Conversational invoicing and reliable processing (December 2026)

This supersedes the older format-guide behavior documented below. Internal
failures must not be described as mistakes in the customer's message.

### Merchant experience

- Text and transcribed voice use the same conversation router, linked account,
  currency, drafts, and corrections. A short voice reply can answer a draft question.
- Natural invoices accept common punctuation, currency formats, shorthand amounts,
  quantities, explicit unit prices/totals, and supported Nigerian Pidgin.
  Product identifiers such as `iPhone15` are not treated as quantities.
- `4 shirts at 6000 each` means four units and a total of 24,000.
  `6000 shirts4` instead asks whether 6,000 is the total or unit price.
  Nothing is created or charged until the ambiguity is resolved.
- Multiple ambiguous items are clarified one at a time without discarding clear
  lines. Conflicting or indivisible monetary values require correction, not guessing.
- Guided drafts and carts keep unrelated fields when editing. `continue` resumes
  the next step; `cancel draft` removes drafts, not previously created invoices.
- Clarification and guided-review buttons are scoped to the displayed draft and
  question. Old buttons cannot confirm a newer draft or changed total; the bot
  shows the current choices instead. Plain-text answers still work.
- Editing an ambiguous item keeps clear items, customer details and the due date.
  Draft dates remain serializable until actual invoice creation.
- Creation produces one merchant summary with a view/share link. Creation,
  notification queuing, provider acceptance, delivery, and failure are distinct.
  Send `delivery` to check the latest WhatsApp-created invoice's customer notification.

### Processing and delivery guarantees

- Apply migration `20261208_whatsapp_reliability` before starting updated API,
  worker, and beat services. Keep Celery beat running.
- Signed Meta callbacks are split into individual messages and receipts and stored
  before HTTP acknowledgement. Broker outages leave durable pending work; there is
  no synchronous webhook execution or process-local fallback queue.
- Database leases prevent concurrent handling of the same message and serialize
  each business/phone conversation. Recovery runs every minute and reclaims expired
  leases. Unexpected bugs are not automatically replayed five times.
- A merchant-scoped source-message key makes invoice creation idempotent beyond the
  old content-matching window. The invoice and wallet charge commit together.
  Distinct invoice requests represent distinct sales, even with identical text.
  Replies and retries within one draft keep a stable operation identity, including
  retries after invoice creation but before the merchant receipt is completed.
- Bot replies use a durable outbox and stable operation/purpose keys across retries.
  Outgoing text, templates, documents, images, buttons, and lists are covered.
  OTP APIs that require an immediate provider message ID retain their direct API.
  Invoice notifications retain the draft's operation identity across later replies,
  so retrying the conversation does not queue the same customer notification again.
- Explicit rate-limit rejection and connection-establishment timeouts can retry.
  A read timeout, lost response, interrupted sender, or ambiguous server response
  becomes `uncertain`: do not blindly resend it. Status callbacks reconcile the
  provider ID and opaque outbox reference. `sent` means provider acceptance, not delivery.
- Inspect `whatsapp_inbound` states/errors and `whatsapp_outbound` states/errors
  during incidents. Resolve `uncertain` outcomes with provider receipts/logs before
  any operator-approved resend; never ask merchants to recreate an existing invoice.
  Customer templates and messaging-window requirements still apply.
- Completed/failed callback content and known delivery content are cleared after
  seven days. Completed/failed inbox identities and all outbox records expire after
  thirty days. Pending/processing inbox records remain until resolved, so monitor
  overdue work and storage growth. Invoice source keys remain with invoices.
  Drafts have their own TTL.
  Do not put customer payloads or access tokens into incident reports.

### Regression coverage

Focused suites cover the reported input, quantity/price arithmetic, input replay,
concurrent claims, expired leases, atomic wallet effects, distinct identical sales,
delivery uncertainty, receipt reconciliation, account ownership, persistent drafts,
and correction behavior. Run them with the repository's existing pytest runner.

Cold-worker checks run in a separate Python process without loading the API.
This catches missing model registrations, including the invoice reviewer's
`admin_users` foreign key that caused BOT-22 despite API-preloaded tests passing.

---

## Historical format-guidance implementation

**Date:** December 30, 2024  
**Status:** ✅ Implemented and Tested

## Overview

Enhanced the WhatsApp bot to provide helpful, detailed guidance when users attempt to create invoices using incorrect formats. This improves user experience by showing them exactly how to fix their mistakes instead of leaving them confused.

## Problem Statement

Previously, when users tried to create invoices with wrong formats (missing amount, missing customer name, wrong structure), they would receive generic error messages that didn't clearly show the correct format or provide helpful examples.

## Solution

### Changes Made

#### 1. **Enhanced Error Messages in Invoice Intent Processor**
**File:** `suoops-backend/app/bot/invoice_intent_processor.py`

- **Lines 125-179:** Comprehensive error handling with detailed guidance
- **Improved error scenarios:**
  - Zero or missing amount
  - Missing or default customer name
  - Database constraint violations
  - Network errors
  - Generic fallback with full guide

**Example Error Message:**
```
❌ I couldn't find a valid amount in your message.

━━━━━━━━━━━━━━━━━━━━━
✅ *CORRECT FORMAT:*
━━━━━━━━━━━━━━━━━━━━━

`Invoice [Name] [Phone], [Amount] [Item]`

📱 *WITH PHONE:*
• `Invoice Joy 08012345678, 12000 wig`
• `Invoice Ada 08098765432, 5000 braids, 2000 gel`

📝 *WITHOUT PHONE:*
• `Invoice Joy 12000 wig`
• `Invoice Mike 8000 shirt`

💡 *TIP:* The amount must be at least ₦100
```

#### 2. **Catch-All Handler for Malformed Invoice Messages**
**File:** `suoops-backend/app/bot/whatsapp_adapter.py`

- **Lines 133-157:** New catch-all logic
- **Scenario:** When a message contains "invoice" keyword but NLP can't parse it correctly
- **Action:** Sends comprehensive format guide with multiple examples

**Example Catch-All Message:**
```
🤔 I see you're trying to create an invoice, but I couldn't understand the format.

━━━━━━━━━━━━━━━━━━━━━
✅ *CORRECT FORMAT:*
━━━━━━━━━━━━━━━━━━━━━

`Invoice [Name] [Phone], [Amount] [Item]`

📱 *WITH PHONE NUMBER:*
• `Invoice Joy 08012345678, 12000 wig`
• `Invoice Ada 08098765432, 5000 braids, 2000 gel`

📝 *WITHOUT PHONE:*
• `Invoice Joy 12000 wig`
• `Invoice Mike 25000 consulting`

━━━━━━━━━━━━━━━━━━━━━
💡 *TIPS:*
━━━━━━━━━━━━━━━━━━━━━

• Start with the word 'Invoice'
• Include customer name right after 'Invoice'
• Add phone number (optional, but enables WhatsApp notifications)
• Specify amount and item description
• Type *help* for more examples
```

#### 3. **Removed Generic "I didn't catch that" Message**
**File:** `suoops-backend/app/bot/invoice_intent_processor.py`

- **Lines 22-24:** Simplified to return early for non-invoice intents
- **Benefit:** Prevents confusing messages when users aren't trying to create invoices

## Message Flow

### Scenario 1: Zero or Missing Amount
```
User: "invoice for john"
NLP: Parses as create_invoice with amount=0
System: Catches ValueError during invoice creation
Response: Shows detailed format with amount examples
```

### Scenario 2: Missing Customer Name
```
User: "invoice 5000"
NLP: Parses as create_invoice with customer_name="Customer" (default)
System: Catches ValueError during invoice creation
Response: Shows format with emphasis on customer name placement
```

### Scenario 3: Truly Malformed (Rare)
```
User: "pls invoice help"
NLP: Might parse as unknown or create_invoice with missing data
System: Catch-all in whatsapp_adapter catches it
Response: Comprehensive guide with tips and multiple examples
```

### Scenario 4: Valid Format
```
User: "Invoice Joy 08012345678, 12000 wig"
NLP: Parses correctly with all required fields
System: Creates invoice successfully
Response: Confirmation with invoice details
```

## Error Message Design Principles

1. **Clear Problem Statement** - Start with what went wrong
2. **Visual Formatting** - Use separators, emojis, and formatting for readability
3. **Correct Format Shown** - Always show the template with placeholders
4. **Multiple Examples** - Provide 2-3 real examples covering different scenarios
5. **Helpful Tips** - Include context-specific tips
6. **Next Steps** - Guide user on what to do (retry, type help, etc.)

## Testing

Created comprehensive test suite:
- `test_bot_error_messages.py` - Unit tests for NLP parsing
- `test_bot_ux_improvements.py` - Integration tests for error messages

**Test Results:** ✅ All tests passed

### Test Coverage:
1. ✓ Zero amount triggers helpful error message
2. ✓ Missing customer triggers helpful error message
3. ✓ Catch-all logic works for unknown formats
4. ✓ NLP parsing behavior verified
5. ✓ Integration with invoice processor confirmed

## Benefits

### For Users
- **Clarity:** Immediately understand what went wrong
- **Self-Service:** Can fix their own mistakes without contacting support
- **Confidence:** Multiple examples show flexibility in format
- **Speed:** Get back on track faster with clear guidance

### For Business
- **Reduced Support Load:** Fewer "how do I create an invoice?" support tickets
- **Better Onboarding:** New users learn the format through helpful errors
- **Higher Success Rate:** Users successfully create invoices on first/second try
- **Professional Image:** Polished error handling reflects well on product quality

## Future Enhancements

Potential improvements for future iterations:
1. **Contextual Examples:** Show examples based on user's business type
2. **Smart Suggestions:** If NLP partially succeeds, suggest correction
3. **Video Tutorial Link:** Include link to video guide for complex cases
4. **Progressive Hints:** Start with brief hint, escalate to full guide on repeated errors
5. **Localization:** Support for Nigerian Pidgin or other local languages

## Deployment

These changes are backward compatible and can be deployed immediately:
- No database migrations required
- No breaking API changes
- Only improves error messaging, doesn't affect success path

## Related Files

- `suoops-backend/app/bot/invoice_intent_processor.py` - Main error handling
- `suoops-backend/app/bot/whatsapp_adapter.py` - Message routing and catch-all
- `suoops-backend/app/bot/nlp_service.py` - Intent parsing (no changes)
- `test_bot_error_messages.py` - Unit tests
- `test_bot_ux_improvements.py` - Integration tests

---

**Impact:** High - Significantly improves user experience and reduces friction in invoice creation process.

**Risk:** Low - Changes only affect error handling paths, success path unchanged.

**Testing Status:** ✅ Comprehensive tests passing
