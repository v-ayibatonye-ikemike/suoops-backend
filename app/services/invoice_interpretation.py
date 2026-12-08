"""Read-only dashboard adapter for the WhatsApp invoice grammar."""

import re
from decimal import Decimal

from app.bot.nlp_service import NLPService
from app.models.schemas.invoice_interpretation import (
    DraftLine,
    InvoiceDraft,
    InvoiceInterpretIn,
    InvoiceInterpretOut,
    PriceAmbiguity,
    PriceOption,
)
from app.services.invoice_pricing import resolve_unit_price


def interpret_invoice(request: InvoiceInterpretIn) -> InvoiceInterpretOut:
    # The explicit form currency is authoritative; never reinterpret NGN as USD.
    usd = bool(re.search(r"\$|\busd(?=\s|\d)|\bdollars?\b", request.text, re.I))
    ngn = bool(re.search(r"₦|\bngn(?=\s|\d)|\bnaira\b|\bn(?=\d)", request.text, re.I))
    if (usd and request.currency != "USD") or (ngn and request.currency != "NGN"):
        raise ValueError("The text currency differs from the form. Select the matching currency and try again.")

    parser = NLPService()
    parsed = parser.parse_text(request.text, caller_currency=request.currency)
    if parsed.intent != "create_invoice":
        parsed = parser.parse_text(f"Invoice {request.text}", caller_currency=request.currency)
    entities = parsed.entities
    if entities.get("issues"):
        issues = ", ".join(entities["issues"])
        raise ValueError(
            f"Please correct the description ({issues}). Use one item per line, "
            "with a positive whole quantity and an explicit price each or total. "
            "Totals must agree and split evenly to two decimal places."
        )
    clarification = entities.get("clarification") or {}
    questions = clarification.get("items", [clarification]) if clarification else []
    questions = [question for question in questions if question.get("kind") == "quantity_price"]
    valid_keys = {str(question["line_index"]) for question in questions}
    if request.choices.keys() - valid_keys:
        raise ValueError("The price choices no longer match this description. Interpret it again.")

    lines = [
        DraftLine(
            description=None if line["description"] == "Item" else line["description"],
            quantity=line["quantity"],
            unit_price=line["unit_price"],
            line_total=None,
        )
        for line in entities.get("lines", [])
    ]
    ambiguities = []
    for question in questions:
        index = question["line_index"]
        options = []
        for basis in ("total", "each"):
            try:
                price = resolve_unit_price(question["stated_amount"], question["quantity"], basis)
                options.append(PriceOption(basis=basis, unit_price=price, line_total=price * question["quantity"]))
            except ValueError as exc:
                options.append(PriceOption(basis=basis, unit_price=None, line_total=None, unavailable_reason=str(exc)))
        selected = request.choices.get(str(index))
        if selected:
            option = next(option for option in options if option.basis == selected)
            if option.unavailable_reason:
                raise ValueError(option.unavailable_reason)
            lines[index].unit_price = option.unit_price
        else:
            ambiguities.append(PriceAmbiguity(
                line_index=index,
                description=question["description"],
                quantity=question["quantity"],
                stated_amount=question["stated_amount"],
                options=options,
            ))
    missing = []
    name = entities.get("customer_name")
    if name == "Customer":
        name = None
    if not name:
        missing.append("customer_name")
    for index, line in enumerate(lines):
        if not line.description:
            missing.append(f"lines.{index}.description")
        if line.unit_price is None:
            missing.append(f"lines.{index}.unit_price")
        else:
            line.line_total = line.unit_price * line.quantity
            # Native dashboard price inputs use JavaScript numbers.
            if line.line_total > Decimal("9999999999.99"):
                raise ValueError("The amount is too large for a dashboard draft. Enter a smaller amount.")
    complete = bool(lines) and all(line.line_total is not None for line in lines)
    total = sum((line.line_total for line in lines), Decimal("0")) if complete else None
    due = entities.get("due_date")
    return InvoiceInterpretOut(
        draft=InvoiceDraft(
            customer_name=name,
            customer_phone=entities.get("customer_phone"),
            customer_email=entities.get("customer_email"),
            currency=request.currency,
            due_date=due.date() if due else None,
            lines=lines,
            total=total,
        ),
        ambiguities=ambiguities,
        missing_fields=missing,
        guidance=[
            "Review the editable fields before creating. Nothing has been saved or sent.",
            *(["Choose whether each ambiguous amount is a line total or a price each."] if ambiguities else []),
            *(["Fill any missing details in the form."] if missing else []),
        ],
    )
