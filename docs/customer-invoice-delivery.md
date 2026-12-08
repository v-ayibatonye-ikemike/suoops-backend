# 📬 How Customers Receive Invoices & Receipts

## Current delivery contract (December 2026)

- Creating a revenue invoice with a valid WhatsApp number requests automatic
  customer notification from both the dashboard and the WhatsApp bot. Nigerian
  local numbers are normalized; invalid numbers are rejected before charging.
- Dashboard creation commits its WhatsApp dispatch intent in the same database
  transaction as the invoice and wallet debit. Outbox recovery resumes interrupted
  preparation without recreating or recharging the invoice. Retrying an existing
  dispatch cannot send the same customer message twice.
- Approved document-header templates are preferred for all customers, including
  returning customers: an old opt-in does not prove that Meta's 24-hour freeform
  messaging window is still open. If only a basic approved invitation is available,
  the customer must reply before the PDF can be sent. This is disclosed separately
  from the invitation's delivery receipt.
- PDF preparation can be retried for up to ten minutes before falling back to an
  approved invitation. Provider acceptance is not customer delivery; ambiguous
  provider failures are not blindly retried.
- `GET /invoices/{invoice_id}/whatsapp-delivery` is authenticated and scoped to the
  business/team data owner. It returns `status`, `pdf_awaiting_reply`, and
  `confirmed_at` (when the system observed a verified delivered/read receipt).
  Statuses are `not_requested`, `not_confirmed`, `queued`, `sending`, `sent`,
  `delivered`, `read`, `failed`, `uncertain`, and `test`.
- The dashboard displays delivery independently of invoice payment, refreshes
  receipts automatically for a bounded period, and offers status-only refresh and
  support. A delivery/read receipt never marks an invoice paid.
- Historical untracked sends remain unconfirmed; they are not automatically
  resent. Test-mode messages are explicitly labeled and never count as real sends.
- Queued invoice PDFs are re-signed immediately before provider submission so a
  delayed outbox does not reuse an expired stored download link.
- Customer-reply PDFs are linked to the saved invoice for dashboard receipt
  tracking. Missing/rejected PDF sends leave the reply wait pending and offer the
  actual saved invoice link, rather than claiming the PDF was sent.
  Paying an invoice before replying does not prevent receiving its promised PDF;
  cancelled invoices remain excluded.
- Receipt updates are serialized per outbound message so concurrent callbacks
  cannot regress a read/delivered status. Receipts without a valid message
  identifier are logged and ignored, never matched to unsent messages.
- Invoice and receipt messages use the invoice's own currency without converting
  a stored USD amount or labeling it as naira.
- Once an actual PDF is queued, its delivery evidence takes precedence over an
  older invitation or dispatch-preparation failure. A recovered PDF is not
  incorrectly reported as failed because its original invitation failed.

The examples below illustrate messages and journeys, not delivery-time or
success-rate guarantees. Actual content depends on approved templates and payment
settings.

## Complete Customer Journey from Invoice to Receipt

---

## 🎯 **Invoice Delivery Channels**

### **Channel 1: WhatsApp Direct Message** 💬 (Primary)

**When**: Business creates invoice with customer's phone number  
**Delivery Time**: Queued automatically; provider and recipient availability determine delivery.

**Confirmation**: Only verified Meta delivery/read receipts confirm arrival.

**What Customer Receives**:
```
┌─────────────────────────────────────────┐
│ Hello Jane! 👋                          │
│                                         │
│ You have a new invoice.                 │
│                                         │
│ 📄 Invoice: INV-1761167126307-ED7F62    │
│ 💰 Amount: ₦50,000.00                   │
│                                         │
│ 💳 Payment Details (Bank Transfer):     │
│ Bank: Access Bank                       │
│ Account: 1234567890                     │
│ Name: Mike's Business                   │
│                                         │
│ 📝 After payment, your receipt will be  │
│ sent automatically.                     │
└─────────────────────────────────────────┘

[📄 Invoice_INV-123456.pdf] ← PDF attached
```

**Code Implementation**: `app/services/invoice_whatsapp.py`, `app/bot/message_delivery.py`,
and `app/services/notification/channels/whatsapp.py`

---

### **Channel 2: Email with PDF Attachment** 📧 (Professional)

**When**: Business creates invoice with customer's email  
**Delivery Time**: Provider dependent; request acceptance is not inbox confirmation.

**Provider**: Configured SMTP transport or Brevo API.

**What Customer Receives**:
```
From: Mike's Business <noreply@suoops.com>
To: jane@example.com
Subject: Invoice from Mike's Business

──────────────────────────────────────────

Hello Jane,

You have received a new invoice from Mike's Business.

Invoice Details:
• Invoice ID: INV-1761167126307-ED7F62
• Amount: ₦50,000.00
• Description: Logo Design
• Due Date: Oct 30, 2025

Payment Options:

1. Bank Transfer:
   Bank: Access Bank
   Account: 1234567890
   Name: Mike's Business

2. Pay Online:
   https://suoops.com/pay/INV-123456

Your invoice is attached as PDF.

Thank you for your business!

Best regards,
Mike's Business

──────────────────────────────────────────

Attachment: Invoice_INV-123456.pdf (125 KB)
```

**Code Implementation**: `app/services/notification_service.py`  
**Current Status**: Implemented; requires valid configured sender credentials.

---

### **Channel 3: Payment Page Link** 🌐 (Always Available)

Every invoice automatically gets a payment page:

```
https://suoops.com/pay/INV-1761167126307-ED7F62
```

**What Customer Sees**:
```
┌─────────────────────────────────────────┐
│          Mike's Business Logo           │
│                                         │
│         INVOICE #INV-123456             │
│                                         │
│  Customer: Jane Smith                   │
│  Date: Oct 22, 2025                     │
│  Due: Oct 30, 2025                      │
│                                         │
│  Items:                                 │
│  • Logo Design     ₦50,000.00           │
│                                         │
│  Total: ₦50,000.00                      │
│                                         │
│  [💳 Pay with Card]                     │
│  [🏦 View Bank Details]                 │
│  [📄 Download PDF]                      │
└─────────────────────────────────────────┘
```

**Access Methods**:
- Link in WhatsApp message
- Link in email
- QR code on PDF
- Direct URL sharing

---

## 📋 **Invoice PDF Features**

Every invoice PDF includes:
- ✅ Business logo (if uploaded)
- ✅ Invoice ID and date
- ✅ Customer details
- ✅ Itemized breakdown
- ✅ Total amount
- ✅ Bank transfer instructions
- ✅ QR code for payment link
- ✅ Business contact info

**PDF Generation**: `app/services/pdf_service.py`  
**Template**: `templates/invoice.html`

---

## 🧾 **Receipt Delivery (After Payment)**

### **Automatic Receipt Flow**:

```
Customer pays ₦50,000
       ↓
Business confirms payment
   (or Paystack webhook)
       ↓
Invoice status → "paid"
       ↓
Receipt generated (PDF)
       ↓
┌──────┴───────┐
│              │
WhatsApp   Email (if available)
       ↓
Customer receives:
┌─────────────────────────────────────────┐
│ 🎉 Payment Received!                    │
│                                         │
│ Thank you for your payment!             │
│                                         │
│ 📄 Invoice: INV-123456                  │
│ 💰 Amount Paid: ₦50,000.00              │
│ ✅ Status: PAID                         │
│                                         │
│ Your receipt has been generated and     │
│ sent to you.                            │
└─────────────────────────────────────────┘

[📄 Receipt_INV-123456.pdf] ← Receipt PDF
```

**Code Implementation**: `app/services/invoice_service.py` lines 239-274  
**Trigger Points**:
1. Manual confirmation in dashboard
2. Paystack payment webhook
3. API status update to "paid"

---

## 🎨 **Visual Customer Journey**

### **Scenario: Mike sends invoice to Jane for logo design**

```
┌─────────────────────────────────────────────────────────┐
│ STEP 1: Mike creates invoice (via WhatsApp bot)         │
└────────────────┬────────────────────────────────────────┘
                 │
        Mike sends WhatsApp:
        "Invoice Jane 50000 for logo design"
                 │
                 ▼
┌─────────────────────────────────────────────────────────┐
│ STEP 2: Bot processes & creates invoice                 │
└────────────────┬────────────────────────────────────────┘
                 │
    ┌────────────┴────────────┐
    │                         │
    ▼                         ▼
┌─────────────┐         ┌─────────────┐
│ Mike gets:  │         │ Jane gets:  │
│ ✅ Invoice  │         │ 💬 WhatsApp │
│    created! │         │    Invoice  │
│             │         │    details  │
│ 💰 ₦50,000  │         │             │
│ 👤 Jane     │         │ 🏦 Bank     │
│ ✅ Pending  │         │    details  │
└─────────────┘         └──────┬──────┘
                               │
                        Jane receives
                        WhatsApp message
                               │
                               ▼
┌─────────────────────────────────────────────────────────┐
│ STEP 3: Jane pays via bank transfer                     │
└────────────────┬────────────────────────────────────────┘
                 │
         Jane transfers ₦50,000
         to Mike's bank account
                 │
                 ▼
┌─────────────────────────────────────────────────────────┐
│ STEP 4: Mike confirms payment in dashboard              │
└────────────────┬────────────────────────────────────────┘
                 │
    Mike clicks "Mark as Paid"
                 │
                 ▼
┌─────────────────────────────────────────────────────────┐
│ STEP 5: Receipt automatically sent                      │
└────────────────┬────────────────────────────────────────┘
                 │
    ┌────────────┴────────────┐
    │                         │
    ▼                         ▼
┌─────────────┐         ┌─────────────┐
│ Mike sees:  │         │ Jane gets:  │
│ ✅ Invoice  │         │ 🎉 Payment  │
│    paid!    │         │    received!│
│             │         │             │
│ 💰 ₦50,000  │         │ 📄 Receipt  │
│ ✅ PAID     │         │    PDF      │
└─────────────┘         └─────────────┘
```

---

## 📊 **Delivery Methods Comparison**

| Method | Speed | Cost | Reliability | PDF Support | Nigeria-Friendly |
|--------|-------|------|-------------|-------------|------------------|
| **WhatsApp** | ⚡ Instant | Free | 95%+ | ✅ Yes | ⭐⭐⭐⭐⭐ |
| **Email** | 🚀 30s | ~₦0.04 | 90%+ | ✅ Yes | ⭐⭐⭐⭐ |
| **SMS** | ⚡ Instant | ₦5-10 | 99%+ | ❌ Link only | ⭐⭐⭐ |
| **Payment Link** | 🌐 Always | Free | 100% | ✅ Download | ⭐⭐⭐⭐⭐ |

---

## 🔧 **Current Implementation Status**

| Feature | Status | Notes |
|---------|--------|-------|
| WhatsApp Invoice Delivery | ✅ Implemented | Requires WhatsApp Business setup |
| Email Invoice Delivery | ✅ Implemented | SES in sandbox (verify recipient emails) |
| Payment Page | ✅ Working | Public URL for each invoice |
| PDF Generation | ✅ Working | HTML → PDF with business branding |
| WhatsApp Receipt | ✅ Implemented | Auto-sent on payment confirmation |
| Email Receipt | ⚠️ Partial | Needs implementation |
| SMS Notifications | ❌ Not yet | Future enhancement |

---

## 🚀 **How to Enable for Mike's Business**

### **For WhatsApp Delivery**:
1. Set up Meta WhatsApp Business API
2. Configure webhook URL in Meta dashboard
3. Set environment variables on Render:
   ```bash
   WHATSAPP_API_KEY=your_key
   WHATSAPP_PHONE_NUMBER_ID=your_id
   ```
4. Customers automatically receive WhatsApp invoices

### **For Email Delivery**:
1. ✅ Already configured (Amazon SES)
2. ⚠️ Currently in sandbox mode (limited recipients)
3. **To remove limits**: Request production access in AWS SES Console
4. Once approved: Send to ANY email address

### **For Payment Page**:
- ✅ Already working! Every invoice has a public URL
- Share link via any channel (WhatsApp, email, SMS)

---

## 💡 **Best Practices for Nigerian Market**

### **Recommended Priority**:
1. **WhatsApp** (Primary) - 95% of Nigerians use WhatsApp
2. **Payment Link** (Backup) - Always available, shareable
3. **Email** (Professional) - For corporate clients
4. **SMS** (Future) - For critical notifications

### **Customer Preferences**:
- 🥇 WhatsApp: Instant, familiar, supports PDF
- 🥈 Payment Page: Clean, professional, mobile-friendly
- 🥉 Email: Good for records, may go to spam

### **Payment Methods**:
- 🏦 Bank Transfer: Most common (70% of transactions)
- 💳 Paystack: Cards, USSD, bank transfer (30%)

---

## 📝 **Example: Complete Flow for Mike's Customer**

**Mike (Business Owner)**:
```
WhatsApp → "Invoice Jane 50000 for logo design"
```

**Jane (Customer) receives**:
```
WhatsApp Message:
┌──────────────────────────────────────┐
│ Hello Jane! 👋                       │
│ You have a new invoice.              │
│ 📄 INV-123456                        │
│ 💰 ₦50,000.00                        │
│ 🏦 Access Bank 1234567890            │
└──────────────────────────────────────┘

[Invoice PDF attached]
```

**Jane pays** → Mike marks as paid → **Jane receives**:
```
WhatsApp Message:
┌──────────────────────────────────────┐
│ 🎉 Payment Received!                 │
│ Thank you!                           │
│ 📄 INV-123456                        │
│ 💰 ₦50,000.00                        │
│ ✅ PAID                              │
└──────────────────────────────────────┘

[Receipt PDF attached]
```

---

## 🎯 **Next Steps**

To fully enable customer delivery:

1. **WhatsApp Setup** (1-2 hours):
   - Create Meta Business Account
   - Apply for WhatsApp Business API
   - Configure webhook

2. **Email Production Access** (1-2 days):
   - Request SES production access
   - Remove sandbox limitations
   - Send to any email

3. **Test End-to-End** (30 minutes):
   - Create invoice with phone + email
   - Verify both WhatsApp and email delivery
   - Test payment confirmation flow

---

## ❓ **FAQs**

**Q: What if customer doesn't have WhatsApp?**  
A: Use email or share payment page link via SMS

**Q: Can customers download invoice without WhatsApp?**  
A: Yes! Every invoice has a public URL with download button

**Q: What if email goes to spam?**  
A: DKIM/SPF configured to prevent spam. SES has 95%+ inbox delivery rate

**Q: Can customers pay directly from WhatsApp?**  
A: They click payment link → redirected to Paystack → pay with card

**Q: Is receipt different from invoice?**  
A: Same PDF, but status changes to "PAID" and shows payment date

---

**Ready to test customer delivery?** Let me know and I'll help you set up! 🚀
