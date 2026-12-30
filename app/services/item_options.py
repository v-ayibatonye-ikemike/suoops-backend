"""Item options (Size, Flavour, Extras...) and checkout questions for storefront items.

A product's ``option_groups`` and ``checkout_questions`` are validated when saved
(``inventory_schemas.ItemOptionsIn``). Here the buyer's picks are checked against
them and priced on the server: a line's unit price is the item's storefront price
plus the add-on of every picked choice. Clients never send prices.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal

from zoneinfo import ZoneInfo

MAX_ANSWER = 300
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


class OptionError(ValueError):
    """The buyer's picks don't match the item's options; shown to the buyer as-is."""


@dataclass
class PricedItem:
    add_on: Decimal = Decimal("0")
    options: list[dict] = field(default_factory=list)
    answers: list[dict] = field(default_factory=list)
    needs_photo: bool = False
    photo_label: str | None = None

    def describe(self, name: str) -> str:
        parts = [f"{o['group']}: {', '.join(o['choices'])}" for o in self.options]
        parts += [f"{a['question']}: {a['value']}" for a in self.answers]
        if not parts:
            return name
        text = f"{name} ({'; '.join(parts)})"
        return text if len(text) <= 480 else text[:479] + "…"

    def snapshot(self) -> dict:
        """Extra keys stored on a request line; empty for plain items so old lines are unchanged."""
        extra: dict = {}
        if self.options:
            extra["options"] = self.options
        if self.answers:
            extra["answers"] = self.answers
        return extra


def has_config(product) -> bool:
    return bool(getattr(product, "option_groups", None) or getattr(product, "checkout_questions", None))


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _clean_text(value: str) -> str:
    return " ".join(_CONTROL.sub(" ", value).split())


def _lagos_today() -> dt.date:
    return dt.datetime.now(ZoneInfo("Africa/Lagos")).date()


def price_item(product, picks: list, answers: list, *, today: dt.date | None = None) -> PricedItem:
    """Validate ``picks`` ([{group_id, choice_ids}]) and ``answers`` ([{question_id, value}]).

    Unknown or duplicate ids, too many/few picks and missing required answers raise
    ``OptionError``. Photo questions are answered by the order's reference photo;
    ``needs_photo`` tells the caller one is required.
    """
    name = product.name
    groups = getattr(product, "option_groups", None) or []
    questions = getattr(product, "checkout_questions", None) or []
    result = PricedItem()

    chosen: dict[str, list[str]] = {}
    for pick in picks or []:
        group_id, choice_ids = _get(pick, "group_id"), list(_get(pick, "choice_ids") or [])
        if group_id in chosen:
            raise OptionError(f"{name}: each option can only be chosen once.")
        if len(set(choice_ids)) != len(choice_ids):
            raise OptionError(f"{name}: each choice can only be picked once.")
        chosen[group_id] = choice_ids
    known = {g.get("id") for g in groups}
    if set(chosen) - known:
        raise OptionError(f"{name}: these options are no longer available. Refresh the store.")

    for group in groups:
        ids = chosen.get(group.get("id"), [])
        by_id = {c.get("id"): c for c in group.get("choices") or []}
        if any(choice_id not in by_id for choice_id in ids):
            raise OptionError(f"{name}: a choice for {group['name']} is no longer available. Refresh the store.")
        required = bool(group.get("required"))
        if group.get("type") == "multi":
            low = int(group.get("min") or 0)
            high = group.get("max")
            if required and not ids:
                raise OptionError(f"{name}: choose {group['name']}.")
            if ids and len(ids) < low:
                raise OptionError(f"{name}: choose at least {low} for {group['name']}.")
            if high is not None and len(ids) > int(high):
                raise OptionError(f"{name}: choose at most {high} for {group['name']}.")
        else:
            if len(ids) > 1:
                raise OptionError(f"{name}: choose only one {group['name']}.")
            if required and not ids:
                raise OptionError(f"{name}: choose {group['name']}.")
        if ids:
            # Keep the seller's order, not the buyer's, so identical picks match.
            picked = [c for c in group.get("choices") or [] if c.get("id") in ids]
            group_price = sum((_money(c.get("price")) for c in picked), Decimal("0"))
            result.add_on += group_price
            result.options.append({
                "group": group["name"], "choices": [c["name"] for c in picked], "price": str(group_price),
            })

    given: dict[str, str] = {}
    for answer in answers or []:
        question_id, value = _get(answer, "question_id"), _get(answer, "value")
        if question_id in given:
            raise OptionError(f"{name}: each question can only be answered once.")
        given[question_id] = value if isinstance(value, str) else ""
    if set(given) - {q.get("id") for q in questions}:
        raise OptionError(f"{name}: these questions are no longer asked. Refresh the store.")
    today = today or _lagos_today()
    for question in questions:
        kind, label = question.get("type", "text"), question["label"]
        if kind == "photo":
            if question.get("required"):
                result.needs_photo, result.photo_label = True, label
            continue
        value = _clean_text(given.get(question.get("id"), ""))
        if not value:
            if question.get("required"):
                raise OptionError(f"{name}: answer “{label}”.")
            continue
        if kind == "date":
            try:
                day = dt.date.fromisoformat(value)
            except ValueError as exc:
                raise OptionError(f"{name}: enter a valid date for “{label}”.") from exc
            if not today <= day <= today + dt.timedelta(days=366):
                raise OptionError(f"{name}: choose a date for “{label}” within the next year.")
            value = day.isoformat()
        elif kind == "choice":
            allowed = {c.lower(): c for c in question.get("choices") or []}
            if value.lower() not in allowed:
                raise OptionError(f"{name}: choose an answer for “{label}” from the list.")
            value = allowed[value.lower()]
        elif len(value) > MAX_ANSWER:
            raise OptionError(f"{name}: keep “{label}” under {MAX_ANSWER} characters.")
        result.answers.append({"question": label, "value": value, "type": kind})
    return result


def _get(obj, key: str):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def carry_over(old_lines: list[dict] | None, new_lines: list[dict]) -> list[dict]:
    """Keep the buyer's options/answers when the seller edits a request's lines before invoicing."""
    by_product: dict[int, dict] = {}
    for line in old_lines or []:
        if line.get("product_id") is not None and (line.get("options") or line.get("answers")):
            by_product.setdefault(line["product_id"], line)
    out = []
    for line in new_lines:
        old = by_product.get(line.get("product_id")) if line.get("product_id") is not None else None
        if old:
            line = {**line, **{k: old[k] for k in ("options", "answers") if old.get(k)}}
        out.append(line)
    return out


def suggested_deposit(lines: list[dict], products: dict[int, object]) -> Decimal | None:
    """Deposit to prefill for a request: each item's ``deposit_percent`` of its line total."""
    total = Decimal("0")
    any_deposit = False
    for line in lines:
        product = products.get(line.get("product_id"))
        percent = getattr(product, "deposit_percent", None) if product is not None else None
        line_total = _money(line.get("unit_price")) * int(line.get("quantity") or 0)
        if percent:
            any_deposit = True
            total += line_total * Decimal(percent) / Decimal(100)
    return total.quantize(Decimal("1")) if any_deposit and total > 0 else None
