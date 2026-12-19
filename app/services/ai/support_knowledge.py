"""Reviewed product guidance. Providers select entries; they cannot invent fixes."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SupportArticle:
    title: str
    answer: str
    href: str
    pattern: str


ARTICLES = {
    "charged": SupportArticle(
        "Charged but not credited",
        "If you were charged but your wallet or payment status has not updated, do not pay again. "
        "Refresh Billing once and check your payment history. A bank debit alone does not prove "
        "SuoOps received a verified settlement. Contact support with the payment reference, approximate "
        "time and amount so the team can check verification and settlement. Never share card details, "
        "PINs, passwords or OTPs. I cannot verify settlement or change a balance.",
        "/articles/troubleshooting#charged",
        r"\b(charged|debited|paid twice|double payment|not credited|payment missing|payment failed)\b",
    ),
    "wallet": SupportArticle(
        "Prepaid wallet and invoice fees",
        "SuoOps uses a prepaid wallet, not monthly subscriptions or paid feature tiers. "
        "Minimum sale ₦100, minimum platform fee ₦50. Fees lock at creation based on prior paid sales "
        "this Lagos calendar month. Count manual, Quick Sale and online together per business, excluding "
        "refunds, payments under review and storefront. Manual invoices and Quick Sale charge the wallet "
        "at creation: 0.2% capped at ₦200, after 15 paid 0.1% capped at ₦100, after 30 flat ₦50. "
        "Online invoices deduct from proceeds on payment: 1%, then 0.75%, 0.6%, 0.45%, 0.3%, 0.15% "
        "after each 15 paid, flat ₦50 after 90. Caps ₦1,000 below ₦1m or ₦2,000 from ₦1m scale "
        "with the rate. Processor fees are separate. "
        "See Billing for caps. Storefront online payments use a separate 3% fee taken from "
        "the customer's payment. Check Settings → Billing for your balance and transaction history. "
        "If you were already charged, do not pay again; ask support to check the reference.",
        "/articles/billing/plans",
        r"\b(wallet|subscription|invoice credit|insufficient balance|top.?up|pricing|invoice fee)\b",
    ),
    "whatsapp": SupportArticle(
        "WhatsApp troubleshooting",
        "Check that the WhatsApp number matches the phone number on your SuoOps account, including "
        "country code. Send HELP to see supported commands. If a request appeared to fail, check "
        "your dashboard before sending it again to avoid duplicate invoices. Keep any BOT- reference "
        "and give it to support. I cannot confirm that a message was delivered.",
        "/articles/whatsapp/setup",
        r"\b(whatsapp|bot|text command)\b",
    ),
    "payment_status": SupportArticle(
        "Understand payment status",
        "Open the invoice and inspect its current status and payment history. A customer payment "
        "report is not the same as verified online settlement. Only confirm a manual payment after "
        "checking your own bank records. I cannot mark invoices paid, verify bank deposits or "
        "change balances. If charged online without an update, do not pay again; contact support.",
        "/articles/invoicing/track-payments",
        r"\b(payment status|not paid|still pending|awaiting confirmation|bank transfer|payment issue)\b",
    ),
    "account": SupportArticle(
        "Account access",
        "Use the same sign-in method and phone or email as your existing account. Check your "
        "connection and request a fresh code only after the cooldown. Never share an OTP or password "
        "with support. Team members may need their workspace admin for restricted settings. "
        "If you cannot sign in, use the public contact form; it does not grant access to private tickets.",
        "/articles/account",
        r"\b(login|log in|sign in|otp|permission|access denied|account locked)\b",
    ),
    "invoice": SupportArticle(
        "Invoice troubleshooting",
        "Check required customer details, line items and your prepaid wallet in Billing. "
        "If creation timed out, check your invoice list before retrying. For a sending problem, "
        "check the invoice's available delivery information; creating an invoice does not prove "
        "email or WhatsApp delivery. Contact support if it persists. I have not created or sent anything.",
        "/articles/troubleshooting#invoices",
        r"\b(invoice|email|delivery|send|sending)\b",
    ),
}

SUPPORT_INTENT = re.compile(
    r"\b(error|bug|broken|problem|issue|fail(?:ed|ing|ure)?|not working|can't|cannot|"
    r"unable|stuck|charged|debited|not credited|help with|troubleshoot|support|"
    r"wallet|subscription|pricing|otp|paid twice|still pending)\b", re.I,
)


def retrieve(message: str) -> tuple[str, SupportArticle] | None:
    return next(
        ((key, article) for key, article in ARTICLES.items() if re.search(article.pattern, message, re.I)),
        None,
    )
