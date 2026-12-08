"""Financial interpretation must be explicit, exact, and shared by text/voice."""

from decimal import Decimal

import pytest

from app.bot.nlp_service import NLPService


@pytest.fixture
def nlp():
    return NLPService()


def test_reported_glued_quantity_requests_clarification(nlp):
    result = nlp.parse_text("Invoice Mr Tonye 08162088344, 6000 shirts4")
    assert result.intent == "create_invoice"
    assert result.entities["customer_name"] == "Mr Tonye"
    assert result.entities["customer_phone"] == "+2348162088344"
    assert result.entities["clarification"] == {
        "kind": "quantity_price",
        "quantity": 4,
        "description": "Shirts",
        "stated_amount": Decimal("6000"),
        "line_index": 0,
    }
    assert result.entities["lines"] == [{"description": "Shirts", "quantity": 4, "unit_price": None}]
    assert result.entities["amount"] == 0
    assert result.confidence < 0.7


@pytest.mark.parametrize("speech", [False, True])
@pytest.mark.parametrize(
    ("items", "quantity", "unit_price", "amount"),
    [
        ("4 shirts at 6000 each", 4, "6000", "24000"),
        ("four shirts at six thousand each", 4, "6000", "24000"),
        ("four shirts for 6000", 4, "1500", "6000"),
        ("4 shirts total 6000", 4, "1500", "6000"),
        ("6000 for 4 shirts", 4, "1500", "6000"),
        ("4 shirts @ ₦6,000.50 each", 4, "6000.50", "24002.00"),
        ("shirts qty 4 at 6000", 4, "6000", "24000"),
        ("4 x shirts at 6k", 4, "6000", "24000"),
        ("4 shirts at6000", 4, "6000", "24000"),
        ("4shirts at 6000", 4, "6000", "24000"),
        ("6000 each shirts4", 4, "6000", "24000"),
        ("6000 for shirts4", 4, "1500", "6000"),
        ("6k shirts", 1, "6000", "6000"),
        ("6.5k shirts", 1, "6500", "6500"),
        ("NGN 6,000 shirts", 1, "6000", "6000"),
        ("N6000 shirts", 1, "6000", "6000"),
        ("shirts 6000", 1, "6000", "6000"),
        ("4 shirts at 6000 total 24000", 4, "6000", "24000"),
        ("4 shirts at 6000, total 24000", 4, "6000", "24000"),
    ],
)
def test_explicit_quantity_price_semantics(nlp, speech, items, quantity, unit_price, amount):
    result = nlp.parse_text(f"Invoice Mr Tonye 08162088344, {items}", is_speech=speech)
    assert "clarification" not in result.entities
    assert result.entities["amount"] == Decimal(amount)
    assert result.entities["lines"] == [
        {"description": "Shirts", "quantity": quantity, "unit_price": Decimal(unit_price)}
    ]


@pytest.mark.parametrize(
    "command",
    [
        "Bill Tonye",
        "Charge Tonye",
        "Make invoice for Tonye",
        "Please create an invoice for Tonye",
        "Abeg bill Tonye",
        "Oya make invoice for Tonye",
        "I wan invoice Tonye",
        "Help me invoice Tonye",
        "Can you make an invoice for Tonye",
        "Inovice Tonye",
        "Invioce Tonye",
        "Invoce Tonye",
    ],
)
def test_english_pidgin_and_command_typos(nlp, command):
    result = nlp.parse_text(f"{command} 08162088344, 4 shirts at 6k each")
    assert result.intent == "create_invoice"
    assert result.entities["customer_name"] == "Tonye"
    assert result.entities["amount"] == Decimal("24000")


@pytest.mark.parametrize(
    "phone",
    [
        "08162088344",
        "+2348162088344",
        "2348162088344",
        "8162088344",
        "0816 208 8344",
        "0816-208-8344",
        "081 6208 8344",
    ],
)
def test_phones_are_not_prices(nlp, phone):
    result = nlp.parse_text(f"Invoice Tonye {phone}, 4 shirts")
    assert result.entities["customer_phone"] == "+2348162088344"
    assert result.entities["amount"] == 0
    assert result.entities["lines"] == [{"description": "Shirts", "quantity": 4, "unit_price": None}]


@pytest.mark.parametrize("description", ["iPhone15", "A4 paper", "4kg", "PS5 console", "Model X100"])
def test_product_identifiers_are_not_quantities_or_prices(nlp, description):
    result = nlp.parse_text(f"Invoice Tonye, 6000 {description}")
    assert result.entities["amount"] == Decimal("6000")
    assert result.entities["lines"] == [
        {"description": description.lower().capitalize(), "quantity": 1, "unit_price": Decimal("6000")}
    ]
    assert "clarification" not in result.entities


@pytest.mark.parametrize("marker", ["$", "USD ", "usd"])
def test_usd_minor_units_and_quantities(nlp, marker):
    result = nlp.parse_text(f"Invoice Jane, 4 stickers at {marker}6.25 each")
    assert result.entities["currency"] == "USD"
    assert result.entities["amount"] == Decimal("25.00")
    assert result.entities["lines"][0]["unit_price"] == Decimal("6.25")


def test_global_usd_currency_keeps_small_legacy_amounts(nlp):
    result = nlp.parse_text("Invoice Jane, 6.25 stickers", caller_currency="USD")
    assert result.entities["amount"] == Decimal("6.25")
    assert result.entities["currency"] == "USD"


@pytest.mark.parametrize(
    ("items", "amount"),
    [
        ("1000 wig, 2000 shoe", "3000"),
        ("1000 wig 2000 shoe", "3000"),
        ("1000, wig, 2000, shoe", "3000"),
        ("wig 1000, shoe 2000", "3000"),
        ("wig 1000 shoe 2000", "3000"),
        ("4 shirts at 6000 each, 2 shoes for 10000", "34000"),
        ("$1,500.25 consulting; $25.50 delivery", "1525.75"),
        ("4 shirts at 6000 each and 2 shoes for 10000", "34000"),
    ],
)
def test_multi_item_totals(nlp, items, amount):
    result = nlp.parse_text(f"Invoice Jane, {items}")
    assert "clarification" not in result.entities
    assert len(result.entities["lines"]) == 2
    assert result.entities["amount"] == Decimal(amount)
    assert sum(line["quantity"] * line["unit_price"] for line in result.entities["lines"]) == result.entities["amount"]


def test_partially_missing_prices_do_not_drop_unpriced_lines(nlp):
    result = nlp.parse_text("Invoice Jane, 1000 wig, 2 shoes")
    assert result.entities["amount"] == 0
    assert len(result.entities["lines"]) == 2
    assert result.entities["lines"][1]["unit_price"] is None
    assert result.confidence < 0.9


def test_legacy_unpunctuated_quantity_only_items(nlp):
    result = nlp.parse_text("Invoice Jane, 5 wig 10 shoe 20 pack")
    assert result.entities["amount"] == 0
    assert "clarification" not in result.entities
    assert result.entities["lines"] == [
        {"description": "Wig", "quantity": 5, "unit_price": None},
        {"description": "Shoe", "quantity": 10, "unit_price": None},
        {"description": "Pack", "quantity": 20, "unit_price": None},
    ]


@pytest.mark.parametrize("items", ["4 shirts 6000", "6000 shirts 4", "6000 shirts4", "4 shirts na 6000"])
def test_unmarked_quantity_price_is_ambiguous(nlp, items):
    result = nlp.parse_text(f"Invoice Tonye, {items}")
    assert result.entities["clarification"]["kind"] == "quantity_price"
    assert result.entities["clarification"]["quantity"] == 4
    assert result.entities["clarification"]["stated_amount"] == Decimal("6000")
    assert result.entities["amount"] == 0


@pytest.mark.parametrize(
    "items",
    [
        "-4 shirts at 6000",
        "0 shirts at 6000",
        "2.5 shirts at 6000",
        "shirts qty -2 at 6000",
        "shirts qty 1000001 at 6000",
        "6000 shirts0",
        "6000 shirts4.5",
        "6000 shirts99999999999999999999999",
        "4 shirts at -6000",
        "4 shirts at - 6000",
        "4 shirts at −6000",
        "4 shirts at 0",
        "4 shirts at 6.001",
        "4 shirts at 20,00",
        "4 shirts at 6000 total 25000",
        "4 shirts at 6000, total 25000",
        "4 shirts at 6000, total 24000, 1000 wig",
        "4 shirts for 6000 each",
        "3 shirts for 10",
        "6000 shirts4 qty5",
        "4 shirts at $6000, ₦1000 wig",
    ],
)
def test_invalid_or_contradictory_financial_data_requires_clarification(nlp, items):
    result = nlp.parse_text(f"Invoice Tonye, {items}")
    assert result.intent == "create_invoice"
    assert result.entities["clarification"]["kind"] == "invalid_invoice"
    assert result.entities["issues"]
    assert result.entities["amount"] == 0
    assert result.confidence < 0.7


def test_multiple_ambiguous_items_are_not_silently_resolved(nlp):
    result = nlp.parse_text("Invoice Joy, 6000 shirts4, 5000 shoes2")
    clarification = result.entities["clarification"]
    assert clarification["kind"] == "multiple_items"
    assert len(clarification["items"]) == 2
    assert [item["line_index"] for item in clarification["items"]] == [0, 1]
    assert result.entities["amount"] == 0


@pytest.mark.parametrize(
    ("items", "indices"),
    [
        ("1000 wig, 6000 shirts4", [1]),
        ("1000 wig, 6000 shirts4, 2000 belt, 5000 shoes2", [1, 3]),
        ("1000 wig 6000 shirts4 5000 shoes2", [1, 2]),
        ("1000 wig, 6000 shirts4 5000 shoes2, 2000 belt", [1, 2]),
    ],
)
def test_ambiguity_indices_preserve_clear_lines_in_mixed_invoices(nlp, items, indices):
    entities = nlp.parse_text(f"Invoice Joy, {items}").entities
    clarification = entities["clarification"]
    records = clarification["items"] if clarification["kind"] == "multiple_items" else [clarification]
    assert [record["line_index"] for record in records] == indices
    assert entities["lines"][0] == {
        "description": "Wig",
        "quantity": 1,
        "unit_price": Decimal("1000"),
    }
    for record in records:
        line = entities["lines"][record["line_index"]]
        assert line["description"] == record["description"]
        assert line["quantity"] == record["quantity"]
        assert line["unit_price"] is None
    assert entities["amount"] == 0


def test_speech_phone_and_amount_words(nlp):
    result = nlp.parse_text(
        "umm invoice Jane zero eight one six two zero eight eight three four four, "
        "four shirts at six thousand each due tomorrow",
        is_speech=True,
    )
    assert result.entities["customer_phone"] == "+2348162088344"
    assert result.entities["amount"] == Decimal("24000")
    assert result.entities["due_date"] is not None


def test_email_name_and_due_date(nlp):
    result = nlp.parse_text("Invoice Mrs. Mary-Jane O'Neil jane@example.com, 6000 shirts due in 7 days")
    assert result.entities["customer_name"] == "Mrs. Mary-Jane O'Neil"
    assert result.entities["customer_email"] == "jane@example.com"
    assert result.entities["due_date"] is not None
    assert result.entities["lines"][0]["description"] == "Shirts"


@pytest.mark.parametrize(
    "text",
    ["How do I invoice someone?", "Can I create invoice in dollars?", "What is an invoice?", "show invoice INV-123"],
)
def test_questions_and_invoice_mentions_are_not_creation_commands(nlp, text):
    assert nlp.parse_text(text).intent == "unknown"
