"""Turn a pasted WhatsApp/DM chat or a typed call summary into an order DRAFT.

The draft is only a suggestion for the seller to review: nothing is saved here.
A rule-based reader always runs (and is the whole answer when AI is off or
fails); AI, when available, improves items, time and addresses. Phone numbers
and emails are always taken from the original text because the AI only ever
sees a redacted copy.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Literal, cast

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.models.inventory_models import Product

logger = logging.getLogger(__name__)
LAGOS = ZoneInfo("Africa/Lagos")
MAX_ITEMS = 20

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(r"(?<![\d+])(?:\+?234[\s-]?|0)[789][01]\d(?:[\s-]?\d){7}(?!\d)")
# WhatsApp export prefixes: "[29/12/2026, 9:41 AM] Ada: hi" or "29/12/26, 09:41 - Ada: hi".
_EXPORT = re.compile(
    r"^\s*\[?\d{1,2}/\d{1,2}/\d{2,4},?\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:[AaPp]\.?[Mm]\.?)?\]?\s*-?\s*"
    r"(?P<sender>[^:\n]{1,40}):\s*(?P<body>.*)$"
)
_NAME = re.compile(
    r"(?:\bmy name is|\bname\s*:|\bi am|\bi'm|\bthis is|\bcustomer\s*:)\s*"
    r"(?P<name>[A-Za-z][A-Za-z'-]+(?:\s+[A-Za-z][A-Za-z'-]+)?)", re.I,
)
_NOT_NAMES = {"coming", "here", "interested", "available", "ready", "fine", "good", "okay", "ok", "in", "at", "on"}
_MONEY = re.compile(
    r"(?P<cur>₦|\bngn\s?|\bn(?=\d)|#)?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d+)?)\s?"
    r"(?P<k>k\b|thousand\b)?", re.I,
)
_TIME = re.compile(
    r"\b(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ampm>am|pm)\b|\b(?P<h24>[01]?\d|2[0-3]):(?P<m24>[0-5]\d)\b", re.I,
)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DATE_NUM = re.compile(r"\b(?P<d>\d{1,2})[/.-](?P<m>\d{1,2})(?:[/.-](?P<y>\d{2,4}))?\b")
_DATE_WORD = re.compile(
    r"\b(?:(?P<d1>\d{1,2})(?:st|nd|rd|th)?(?:\s+of)?\s+(?P<m1>[a-z]{3,9})|(?P<m2>[a-z]{3,9})\s+(?P<d2>\d{1,2})(?:st|nd|rd|th)?)\b",
    re.I,
)
_WORD_QTY = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
             "nine": 9, "ten": 10, "a": 1, "an": 1, "dozen": 12}
_ADDRESS_STOP = (
    r"(?=$|\n|\.\s|;|\bby\b|\bon\b\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"|,?\s+(?:and|then)\s+(?:drop|deliver|send|take|bring)\b)"
)
_PICKUP_AT = re.compile(
    r"\b(?:pick\s?-?up|collect|pick it up)\s+(?:from|at)\s*:?\s*(?P<a>[^\n]+?)" + _ADDRESS_STOP, re.I,
)
_PICKUP_LABEL = re.compile(r"\bpick\s?-?up(?:\s+address)?\s*:\s*(?P<a>[^\n]+)", re.I)
_DROP = re.compile(
    r"\b(?:deliver(?:y)?\s+(?:it\s+)?to|drop(?:\s|-)?off\s+(?:at|to)|drop\s+(?:it\s+)?(?:at|to)|send\s+(?:it\s+)?to|"
    r"take\s+(?:it\s+)?to|bring\s+(?:it\s+)?to)\s*:?\s*(?P<a>[^\n]+?)" + _ADDRESS_STOP, re.I,
)
_DROP_LABEL = re.compile(
    r"\b(?:delivery\s+address|drop(?:\s|-)?off(?:\s+address)?|address)\s*(?:is|:)\s*(?P<a>[^\n]+)", re.I,
)
_PACKAGE = re.compile(r"\b(?:package|parcel|item|goods)s?\s*(?:is|are|:)\s*(?P<p>[^\n.]+)", re.I)
_SKIP_LINE = re.compile(r"\b(total|account|acct|bank|paid|transfer|balance|sent the money)\b", re.I)


class DraftItem(BaseModel):
    product_id: int | None = None
    description: str = Field(min_length=1, max_length=200)
    quantity: int = Field(default=1, ge=1, le=999)
    unit_price: Decimal | None = Field(default=None, ge=0)


class OrderDraft(BaseModel):
    customer_name: str | None = None
    customer_phone: str | None = None
    customer_email: str | None = None
    items: list[DraftItem] = Field(default_factory=list)
    needed_by_local: str | None = None  # "YYYY-MM-DDTHH:MM" in Lagos time
    fulfilment_method: Literal["pickup", "delivery"] | None = None
    delivery_address: str | None = None
    pickup_address: str | None = None
    notes: str | None = None


class _AIItem(BaseModel):
    product_id: int | None = None
    description: str = Field(min_length=1, max_length=200)
    quantity: int = Field(default=1, ge=1, le=999)
    unit_price: float | None = Field(default=None, ge=0)


class _AIDraft(BaseModel):
    customer_name: str | None = Field(default=None, max_length=100)
    items: list[_AIItem] = Field(default_factory=list, max_length=MAX_ITEMS)
    needed_by_local: str | None = None
    fulfilment_method: Literal["pickup", "delivery"] | None = None
    delivery_address: str | None = Field(default=None, max_length=200)
    pickup_address: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=500)


def _money(match: re.Match) -> Decimal | None:
    try:
        value = Decimal(match.group("num").replace(",", ""))
    except InvalidOperation:
        return None
    if match.group("k"):
        value *= 1000
    priced = match.group("cur") or match.group("k") or "," in match.group("num") or value >= 100
    return value if priced and value > 0 else None


def _clean_address(text: str) -> str | None:
    value = re.sub(r"\s+", " ", text).strip(" .,;:-")
    return value[:200] if len(value) >= 4 else None


def _split_messages(text: str, seller_names: set[str]) -> tuple[list[str], list[str]]:
    """Message bodies and the senders who are not the seller, in order."""
    bodies, senders = [], []
    for raw in text.splitlines():
        match = _EXPORT.match(raw)
        if not match:
            bodies.append(raw)
            continue
        sender = match.group("sender").strip()
        if sender.lower() not in seller_names and sender not in senders and not _PHONE.fullmatch(sender):
            senders.append(sender)
        bodies.append(match.group("body"))
    return bodies, senders


def _when(text: str, now: dt.datetime) -> str | None:
    lower = text.lower()
    day: dt.date | None = None
    today = now.date()
    if "day after tomorrow" in lower:
        day = today + dt.timedelta(days=2)
    elif re.search(r"\b(tomorrow|tmrw|tmr|2moro)\b", lower):
        day = today + dt.timedelta(days=1)
    elif re.search(r"\b(today|tonight|this evening|this afternoon)\b", lower):
        day = today
    else:
        for index, name in enumerate(_WEEKDAYS):
            if re.search(rf"\b{name}\b", lower):
                ahead = (index - today.weekday()) % 7 or 7
                day = today + dt.timedelta(days=ahead)
                break
    if day is None:
        for match in _DATE_WORD.finditer(lower):
            month_word = (match.group("m1") or match.group("m2") or "")[:3]
            if month_word in _MONTHS:
                number = int(match.group("d1") or match.group("d2"))
                try:
                    day = dt.date(today.year, _MONTHS.index(month_word) + 1, number)
                except ValueError:
                    continue
                break
    if day is None:
        for match in _DATE_NUM.finditer(lower):
            try:
                year = int(match.group("y")) if match.group("y") else today.year
                day = dt.date(year + 2000 if year < 100 else year, int(match.group("m")), int(match.group("d")))
            except ValueError:
                continue
            break
    if day is not None and day < today and day.year == today.year:
        day = day.replace(year=today.year + 1)
    time: dt.time | None = None
    match = _TIME.search(lower)
    if match:
        if match.group("h"):
            hour = int(match.group("h")) % 12 + (12 if match.group("ampm").lower() == "pm" else 0)
            minute = int(match.group("m") or 0)
        else:
            hour, minute = int(match.group("h24")), int(match.group("m24"))
        if hour < 24 and minute < 60:
            time = dt.time(hour, minute)
    if day is None and time is None:
        return None
    if day is None:
        day = today if dt.datetime.combine(today, time, LAGOS) > now else today + dt.timedelta(days=1)
    return dt.datetime.combine(day, time or dt.time(12, 0)).strftime("%Y-%m-%dT%H:%M")


def _quantity_before(text: str) -> int | None:
    match = re.search(r"(\d{1,3}|[a-z]+)\s*(?:x|×|pcs|pieces?|packs?|portions?|trays?|nos)?\s*(?:of\s+)?$", text)
    if not match:
        return None
    token = match.group(1)
    if token.isdigit():
        return int(token) or None
    return _WORD_QTY.get(token)


def _match_products(text: str, products: list[Product]) -> list[DraftItem]:
    lower = text.lower()
    taken = [False] * len(lower)
    found: dict[int, DraftItem] = {}
    for product in sorted(products, key=lambda p: len(p.name), reverse=True):
        name = re.escape(product.name.lower().strip())
        if len(name) < 3:
            continue
        singular = name[:-1] if name.endswith("s") and len(name) > 4 else name
        for match in re.finditer(rf"\b{singular}(?:e?s)?\b", lower):
            if any(taken[match.start():match.end()]):
                continue
            for index in range(match.start(), match.end()):
                taken[index] = True
            before = lower[max(0, match.start() - 20):match.start()]
            after = re.match(r"\s*(?:x|×)\s*(\d{1,3})\b", lower[match.end():])
            quantity = int(after.group(1)) if after else (_quantity_before(before) or 1)
            item = found.get(product.id)
            if item:
                item.quantity = min(999, item.quantity + quantity)
            else:
                found[product.id] = DraftItem(
                    product_id=product.id, description=product.name[:200], quantity=max(1, min(999, quantity)),
                    unit_price=Decimal(product.selling_price or 0),
                )
    return list(found.values())[:MAX_ITEMS]


def _free_items(lines: list[str], products: list[Product]) -> list[DraftItem]:
    """Lines like "Jollof rice tray - 25k" or "2 cakes @ 15,000" when nothing matched the catalogue."""
    items: list[DraftItem] = []
    for line in lines:
        clean = _PHONE.sub(" ", _EMAIL.sub(" ", line))
        clean = _TIME.sub(" ", clean)
        if _SKIP_LINE.search(clean):
            continue
        prices = [(m, _money(m)) for m in _MONEY.finditer(clean)]
        prices = [(m, value) for m, value in prices if value is not None]
        if not prices:
            continue
        match, price = prices[-1]
        text = (clean[:match.start()] + " " + clean[match.end():]).strip()
        quantity = 1
        lead = re.match(r"\s*(\d{1,3})\s*(?:x|×|pcs|pieces?)?\s+(?=[a-z])", text, re.I)
        if lead:
            quantity = int(lead.group(1)) or 1
            text = text[lead.end():]
        text = re.sub(r"\b(each|per|for|at|is|costs?|price|=)\b|[@:=\-–]", " ", text, flags=re.I)
        description = re.sub(r"\s+", " ", text).strip(" ,.")
        if len(description) < 2 or len(description) > 80:
            continue
        items.append(DraftItem(description=description[:1].upper() + description[1:], quantity=quantity,
                               unit_price=price))
        if len(items) >= MAX_ITEMS:
            break
    return items


def rule_based_draft(text: str, products: list[Product], seller_names: set[str], now: dt.datetime) -> OrderDraft:
    bodies, senders = _split_messages(text, seller_names)
    joined = "\n".join(bodies)
    draft = OrderDraft()
    emails = _EMAIL.findall(text)
    phones = _PHONE.findall(text)
    draft.customer_email = emails[0].lower() if emails else None
    draft.customer_phone = re.sub(r"[\s-]", "", phones[0]) if phones else None
    named = next((m.group("name") for m in _NAME.finditer(joined)
                  if m.group("name").split()[0].lower() not in _NOT_NAMES), None)
    draft.customer_name = (named or (senders[0] if senders else None))
    if draft.customer_name:
        draft.customer_name = draft.customer_name.strip().title()[:100]

    pickup = _PICKUP_AT.search(joined) or _PICKUP_LABEL.search(joined)
    drop = _DROP.search(joined) or _DROP_LABEL.search(joined)
    draft.pickup_address = _clean_address(pickup.group("a")) if pickup else None
    draft.delivery_address = _clean_address(drop.group("a")) if drop else None
    lower = joined.lower()
    if draft.delivery_address or re.search(r"\b(deliver|delivery|dispatch|drop off|send it)\b", lower):
        draft.fulfilment_method = "delivery"
    elif re.search(r"\b(pick\s?-?up|come and pick|collect it|i'?ll come for it)\b", lower):
        draft.fulfilment_method = "pickup"

    draft.needed_by_local = _when(_EMAIL.sub(" ", _PHONE.sub(" ", joined)), now)
    draft.items = _match_products(joined, products) or _free_items(bodies, products)
    package = _PACKAGE.search(joined)
    if draft.pickup_address and draft.delivery_address and package:
        draft.notes = f"Package: {package.group('p').strip()}"[:500]
        if not draft.items:
            prices = [p for p in (_money(m) for m in _MONEY.finditer(_PHONE.sub(" ", joined))) if p]
            draft.items = [DraftItem(description=f"Delivery: {package.group('p').strip()}"[:200],
                                     unit_price=prices[-1] if prices else None)]
    return draft


class OrderChatDraftService:
    def __init__(self, db: Session, *, gateway=None) -> None:
        self._db = db
        self._gateway = gateway

    def _products(self, owner_id: int) -> list[Product]:
        return (
            self._db.query(Product)
            .filter(Product.user_id == owner_id, Product.is_active.is_(True))
            .order_by(Product.name).limit(500).all()
        )

    async def draft(self, text: str, *, owner, actor_user_id: int, now: dt.datetime | None = None) -> dict:
        now = (now or dt.datetime.now(dt.UTC)).astimezone(LAGOS)
        products = self._products(owner.id)
        names = {n.lower() for n in (owner.business_name, owner.name, "you") if n}
        draft = rule_based_draft(text, products, names, now)
        ai_generated, notice = False, None
        if settings.AI_ORDER_DRAFT_ENABLED:
            try:
                ai = await self._ai_draft(text, products, owner.id, actor_user_id, now)
                draft = _merge(draft, ai, {p.id: p for p in products})
                ai_generated = True
            except Exception as exc:  # noqa: BLE001 - the rule-based draft is always a usable answer
                notice = "We filled what we could find. Check every field before saving."
                logger.info("Order chat draft AI unavailable: %s", getattr(exc, "code", type(exc).__name__))
        warnings = []
        if not draft.items:
            warnings.append("No items found. Add what the customer ordered.")
        elif any(item.unit_price in (None, Decimal(0)) for item in draft.items):
            warnings.append("Some items have no price. Add the agreed price.")
        if not (draft.customer_phone or draft.customer_email):
            warnings.append("No phone number or email found. Add one so the customer gets the invoice.")
        return {"draft": draft.model_dump(mode="json"), "ai_generated": ai_generated, "notice": notice,
                "warnings": warnings}

    async def _ai_draft(self, text, products, owner_id, actor_user_id, now) -> _AIDraft:
        from app.services.ai.gateway import AIGateway
        from app.services.ai.types import AIMessage, AIRequest

        gateway = self._gateway or AIGateway(self._db)
        catalogue = [{"id": p.id, "name": p.name, "price": float(p.selling_price or 0)} for p in products[:150]]
        system = (
            "You read a Nigerian small business's chat or call notes with ONE customer and extract a draft order. "
            "Use only what the text says; never invent items, prices, dates or addresses. "
            "Match items to the catalogue by id when they clearly refer to a catalogue product and use the "
            "catalogue price unless the chat agrees a different price. Prices are naira; '15k' means 15000. "
            f"Now in Lagos: {now.strftime('%A %Y-%m-%d %H:%M')}. Give needed_by_local as 'YYYY-MM-DDTHH:MM' "
            "Lagos time for when the customer needs it, or null. fulfilment_method is 'pickup', 'delivery' or "
            "null. For a dispatch/delivery job, pickup_address is where to collect and delivery_address where "
            "to drop off; put the package description in notes. Return JSON with customer_name, items "
            "(product_id, description, quantity, unit_price), needed_by_local, fulfilment_method, "
            "delivery_address, pickup_address, notes."
        )
        payload = json.dumps({"catalogue": catalogue, "chat": text[:4000]}, ensure_ascii=False)
        result = await gateway.generate_structured(
            AIRequest(
                feature="order_chat_draft", prompt_version="order-chat-draft-v1",
                messages=[AIMessage(role="system", content=system), AIMessage(role="user", content=payload)],
                max_tokens=900,
            ),
            _AIDraft, actor_user_id=actor_user_id, data_owner_id=owner_id,
        )
        return cast(_AIDraft, result)


def _valid_local(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value[:16]).strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def _merge(rules: OrderDraft, ai: _AIDraft, products: dict[int, Product]) -> OrderDraft:
    items: list[DraftItem] = []
    for item in ai.items[:MAX_ITEMS]:
        product = products.get(item.product_id) if item.product_id is not None else None
        price = Decimal(str(item.unit_price)) if item.unit_price is not None else None
        if product is not None and price is None:
            price = Decimal(product.selling_price or 0)
        items.append(DraftItem(
            product_id=product.id if product else None,
            description=(product.name if product else item.description)[:200],
            quantity=item.quantity, unit_price=price,
        ))
    redacted = {"[phone_redacted]", "[email_redacted]"}
    name = ai.customer_name if ai.customer_name and ai.customer_name.lower() not in redacted else None
    return OrderDraft(
        customer_name=name or rules.customer_name,
        customer_phone=rules.customer_phone, customer_email=rules.customer_email,
        items=items or rules.items,
        needed_by_local=_valid_local(ai.needed_by_local) or rules.needed_by_local,
        fulfilment_method=ai.fulfilment_method or rules.fulfilment_method,
        delivery_address=_clean_address(ai.delivery_address or "") or rules.delivery_address,
        pickup_address=_clean_address(ai.pickup_address or "") or rules.pickup_address,
        notes=ai.notes or rules.notes,
    )
