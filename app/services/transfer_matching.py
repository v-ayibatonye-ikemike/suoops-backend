"""Match pasted bank credits to a business's unpaid manual invoices.

Sellers paste lines copied from their bank app, SMS or email alerts, or a CSV
statement. Each credit is matched by its SUO transfer reference first, then by an
amount equal to one invoice's balance (preferring a customer name in the
narration), then by customer name as a possible part payment. Nothing is recorded
here: the seller confirms each match, which records it through part payments.
The pasted text is not stored.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session

from app.models import models
from app.services.invoice_payments import OPEN_STATUSES, source_fingerprint, transfer_payable
from app.utils.payment_reference import candidate_invoice_pks

MAX_CREDITS = 200
_TAGGED = re.compile(r"(?:₦|NGN|\bN)\s?(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)", re.IGNORECASE)
_FORMATTED = re.compile(r"(?<![\d/.-])(\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+\.\d{2})(?![\d/])")
_DEBIT = re.compile(r"\b(DR|DEBIT|DEBITED|WITHDRAWAL|PURCHASE|POS)\b|-\s?(?:₦|NGN)", re.IGNORECASE)
_BALANCE = re.compile(r"^\W*(bal|balance|avail|available|ledger|book bal)\b", re.IGNORECASE)
_WORD = re.compile(r"[a-z]{3,}")
_CSV_AMOUNT = ("credit", "money in", "deposit", "lodgement", "cr amount", "amount")
_CSV_TEXT = ("narration", "description", "remarks", "details", "transaction details", "particulars")


@dataclass
class Credit:
    index: int
    amount: Decimal
    text: str

    def __post_init__(self) -> None:
        self.text = self.text[:1000]


def _money(raw: str) -> Decimal | None:
    try:
        value = Decimal(raw.replace(",", ""))
    except InvalidOperation:
        return None
    return value.quantize(Decimal("0.01")) if value > 0 else None


def _line_amount(line: str) -> Decimal | None:
    for pattern in (_TAGGED, _FORMATTED):
        for match in pattern.finditer(line):
            if value := _money(match.group(1)):
                return value
    return None


def _csv_credits(text: str) -> list[Credit] | None:
    rows = list(csv.reader(io.StringIO(text.strip())))
    if len(rows) < 2:
        return None
    header = [cell.strip().lower() for cell in rows[0]]
    amount_col = next((i for name in _CSV_AMOUNT for i, cell in enumerate(header) if cell == name), None)
    text_col = next((i for name in _CSV_TEXT for i, cell in enumerate(header) if cell == name), None)
    if amount_col is None or text_col is None:
        return None
    debit_col = next((i for i, cell in enumerate(header) if cell in ("debit", "money out", "withdrawal")), None)
    credits: list[Credit] = []
    for row in rows[1:]:
        if len(row) <= max(amount_col, text_col):
            continue
        if debit_col is not None and debit_col < len(row) and _money(row[debit_col].strip() or "0"):
            continue
        if amount := _money(row[amount_col].strip().lstrip("₦").removeprefix("NGN").strip() or "0"):
            credits.append(Credit(len(credits), amount, " ".join(cell.strip() for cell in row if cell.strip())))
    return credits


def parse_credits(text: str) -> list[Credit]:
    """Credits found in pasted text; debits and lines without an amount are skipped."""
    if (from_csv := _csv_credits(text)) is not None:
        return from_csv[:MAX_CREDITS]
    blocks = [block for block in re.split(r"\n\s*\n", text.strip()) if block.strip()]
    credits: list[Credit] = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        # Balance lines in alerts carry an amount but are not the credit.
        priced = [line for line in lines if not _BALANCE.match(line) and _line_amount(line) is not None]
        # One amount in a block (an SMS alert) keeps the whole block as its narration.
        if len(priced) <= 1:
            entries = [(" ".join(lines), priced[0] if priced else "")]
        else:
            entries = [(line, line) for line in priced]
        for entry, priced_line in entries:
            amount = _line_amount(priced_line)
            if amount is not None and not _DEBIT.search(entry):
                credits.append(Credit(len(credits), amount, entry))
    return credits[:MAX_CREDITS]


def _summary(invoice: models.Invoice) -> dict:
    customer = invoice.customer
    return {
        "invoice_id": invoice.invoice_id, "display_number": invoice.display_number,
        "payment_reference": invoice.payment_reference, "customer_name": getattr(customer, "name", None),
        "amount": str(invoice.amount), "balance_due": str(invoice.balance_due),
        "created_at": invoice.created_at.isoformat() if invoice.created_at else None,
    }


def _names(invoice: models.Invoice) -> set[str]:
    return set(_WORD.findall((getattr(invoice.customer, "name", None) or "").lower()))


def match_credits(db: Session, issuer_id: int, text: str) -> dict:
    issuer = db.get(models.User, issuer_id)
    open_invoices = [
        invoice for invoice in (
            db.query(models.Invoice).filter(
                models.Invoice.issuer_id == issuer_id, models.Invoice.invoice_type == "revenue",
                models.Invoice.status.in_(OPEN_STATUSES), models.Invoice.currency == "NGN",
                models.Invoice.online_fee_kobo.is_(None),
            ).order_by(models.Invoice.id.desc()).limit(500).all()
        )
        if transfer_payable(invoice, issuer) and invoice.balance_due > 0
    ]
    by_pk = {invoice.id: invoice for invoice in open_invoices}
    results = []
    for credit in parse_credits(text):
        fingerprint = source_fingerprint(credit.text, credit.amount)
        recorded = db.query(models.InvoicePayment.id).filter_by(issuer_id=issuer_id, source_hash=fingerprint).first()
        result = {"index": credit.index, "amount": str(credit.amount), "text": credit.text, "match": None,
                  "candidates": [], "confidence": None, "status": "unmatched"}
        if recorded:
            result["status"] = "recorded"
        elif referenced := [by_pk[pk] for pk in candidate_invoice_pks(credit.text) if pk in by_pk]:
            result.update(status="matched", confidence="reference", match=_summary(referenced[0]))
        else:
            words = set(_WORD.findall(credit.text.lower()))
            exact = [inv for inv in open_invoices if inv.balance_due == credit.amount]
            named = [inv for inv in exact if _names(inv) & words]
            if len(named) == 1 or (len(exact) == 1 and not named):
                chosen = (named or exact)[0]
                confidence = "amount_name" if named else "amount"
                result.update(status="matched", confidence=confidence, match=_summary(chosen))
            elif exact:
                result.update(status="choose", candidates=[_summary(inv) for inv in (named or exact)[:5]])
            elif partial := [inv for inv in open_invoices if inv.balance_due > credit.amount and _names(inv) & words]:
                candidates = [_summary(inv) for inv in partial[:5]]
                result.update(status="choose", confidence="part_payment", candidates=candidates)
        results.append(result)
    return {
        "credits": results,
        "unpaid": {
            "count": len(open_invoices),
            "total": str(sum((inv.balance_due for inv in open_invoices), Decimal("0"))),
        },
    }
