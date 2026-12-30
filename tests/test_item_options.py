import datetime as dt
from decimal import Decimal

import pytest

from app.models import models
from app.services.item_options import OptionError, price_item
from tests.test_storefront_checkout_safety import (
    INBOX,
    REQUESTS,
    _invoice_request,
    _track,
    manual_store,  # noqa: F401 - shared fixture
)

CAKE_OPTIONS = {
    "option_groups": [
        {"id": "size", "name": "Size", "type": "single", "required": True, "choices": [
            {"id": "s6", "name": "6 inch", "price": "0"}, {"id": "s8", "name": "8 inch", "price": "5000"},
        ]},
        {"id": "extras", "name": "Extras", "type": "multi", "max": 2, "choices": [
            {"id": "fruit", "name": "Fruit", "price": "1500"}, {"id": "box", "name": "Gift box", "price": "500"},
            {"id": "candle", "name": "Candles", "price": "0"},
        ]},
    ],
    "checkout_questions": [
        {"id": "words", "label": "Inscription", "type": "text", "required": True},
        {"id": "when", "label": "Event date", "type": "date", "required": False},
        {"id": "pic", "label": "Reference photo", "type": "photo", "required": False},
    ],
}


@pytest.fixture
def cake(db_session, manual_store):  # noqa: F811
    owner, product, payload, notify = manual_store
    product.option_groups = CAKE_OPTIONS["option_groups"]
    product.checkout_questions = CAKE_OPTIONS["checkout_questions"]
    product.deposit_percent = 60
    db_session.commit()
    return owner, product, payload, notify


def _item(product, **extra):
    return {"product_id": product.id, "quantity": 2, "options": [{"group_id": "size", "choice_ids": ["s8"]}],
            "answers": [{"question_id": "words", "value": "Happy 5th, Ada"}], **extra}


def test_price_adds_option_add_ons_and_validates_picks():
    class P:
        name = "Cake"
        option_groups = CAKE_OPTIONS["option_groups"]
        checkout_questions = CAKE_OPTIONS["checkout_questions"]

    words = [{"question_id": "words", "value": " Happy\n5th "}]
    priced = price_item(P, [{"group_id": "size", "choice_ids": ["s8"]},
                            {"group_id": "extras", "choice_ids": ["box", "fruit"]}], words)
    assert priced.add_on == Decimal("7000.00")
    assert priced.options[1] == {"group": "Extras", "choices": ["Fruit", "Gift box"], "price": "2000.00"}
    assert priced.describe("Cake") == "Cake (Size: 8 inch; Extras: Fruit, Gift box; Inscription: Happy 5th)"
    today = dt.date(2026, 1, 10)
    for picks, answers in (
        ([], words),  # required size missing
        ([{"group_id": "size", "choice_ids": ["s6", "s8"]}], words),  # two picks for a single choice
        ([{"group_id": "size", "choice_ids": ["s6"]}, {"group_id": "extras", "choice_ids": ["fruit", "box", "candle"]}],
         words),  # over max
        ([{"group_id": "size", "choice_ids": ["huge"]}], words),  # unknown choice
        ([{"group_id": "size", "choice_ids": ["s6"]}, {"group_id": "nope", "choice_ids": []}], words),
        ([{"group_id": "size", "choice_ids": ["s6"]}], []),  # required inscription
        ([{"group_id": "size", "choice_ids": ["s6"]}], [*words, {"question_id": "when", "value": "2025-01-01"}]),
        ([{"group_id": "size", "choice_ids": ["s6"]}], [*words, {"question_id": "bad", "value": "x"}]),
    ):
        with pytest.raises(OptionError):
            price_item(P, picks, answers, today=today)


def test_request_is_priced_on_the_server_and_options_reach_inbox_invoice_and_tracking(
    client, db_session, cake, monkeypatch,
):
    owner, product, payload, _ = cake
    # (₦10,000 - 10% + ₦5,000) × 2
    body = {**payload, "items": [_item(product)], "expected_total_kobo": 2800000}
    stale = client.post(REQUESTS, json={**body, "expected_total_kobo": 1800000})
    assert stale.status_code == 409  # a client can't keep the base price while picking an add-on
    created = client.post(REQUESTS, json=body)
    assert created.status_code == 201, created.text

    row = client.get(INBOX).json()["items"][0]
    line = row["lines"][0]
    assert line["unit_price"] == 14000 and line["description"].startswith("Cake (Size: 8 inch")
    assert line["options"] == [{"group": "Size", "choices": ["8 inch"], "price": "5000.00"}]
    assert line["answers"] == [{"question": "Inscription", "value": "Happy 5th, Ada", "type": "text"}]
    assert row["suggested_deposit"] == "16800"

    tracked = _track(client, created.json()["tracking_url"]).json()
    assert tracked["lines"][0]["answers"][0]["value"] == "Happy 5th, Ada"

    invoice = _invoice_request(client, monkeypatch)
    stored = db_session.query(models.InvoiceLine).filter_by(product_id=product.id).one()
    assert "8 inch" in stored.description and Decimal(invoice["amount"]) == Decimal("28000")
    request = db_session.query(models.StorefrontRequest).one()
    db_session.refresh(request)
    assert request.lines[0]["answers"][0]["value"] == "Happy 5th, Ada"  # kept after the seller's review


def test_tampered_options_and_options_on_plain_items_are_rejected(client, db_session, cake):
    _, product, payload, _ = cake
    bad = [
        _item(product, options=[{"group_id": "size", "choice_ids": ["s8", "s8"]}]),
        _item(product, options=[{"group_id": "size", "choice_ids": ["free"]}]),
        _item(product, answers=[]),
        _item(product, unit_price=1),  # unknown keys can't set a price
    ]
    for item in bad[:3]:
        response = client.post(REQUESTS, json={**payload, "items": [item], "expected_total_kobo": 2800000})
        assert response.status_code == 422, item
    assert client.post(REQUESTS, json={**payload, "items": [bad[3]], "expected_total_kobo": 1800000}).status_code == 409

    product.option_groups = product.checkout_questions = None
    db_session.commit()
    plain = client.post(REQUESTS, json={**payload, "items": [_item(product)], "expected_total_kobo": 1800000})
    assert plain.status_code == 422
    assert client.post(REQUESTS, json=payload).status_code == 201  # old clients unchanged


def test_required_photo_question_needs_the_reference_photo(client, db_session, cake):
    _, product, payload, _ = cake
    product.checkout_questions = [{**q, "required": True} if q["type"] == "photo" else q
                                  for q in CAKE_OPTIONS["checkout_questions"]]
    db_session.commit()
    response = client.post(REQUESTS, json={**payload, "items": [_item(product)], "expected_total_kobo": 2800000})
    assert response.status_code == 422 and "Reference photo" in response.json()["detail"]


def test_product_api_saves_options_and_public_catalog_shows_them(client, cake):
    _, _, _, _ = cake
    created = client.post("/inventory/products", json={
        "name": "Jollof", "selling_price": "3000", "track_stock": False, "allow_repeat": True,
        "option_groups": [{"name": "Protein", "required": True, "choices": [{"name": "Chicken", "price": "1500"},
                                                                            {"name": "Beef"}]}],
        "checkout_questions": [{"label": "Spice level"}], "deposit_percent": 50,
    })
    assert created.status_code == 201, created.text
    body = created.json()
    group = body["option_groups"][0]
    assert group["id"] and all(choice["id"] for choice in group["choices"]) and body["allow_repeat"] is True
    assert group["choices"][0]["price"] == "1500"
    duplicate = client.post("/inventory/products", json={
        "name": "X", "selling_price": "1", "option_groups": [
            {"name": "Size", "choices": [{"name": "Big"}, {"name": "big"}]}],
    })
    assert duplicate.status_code == 422
    cleared = client.patch(f"/inventory/products/{body['id']}", json={"option_groups": []})
    assert cleared.json()["option_groups"] is None

    catalog = client.get("/public/store/teststore").json()["products"]
    cake_out = next(p for p in catalog if p["name"] == "Cake")
    assert cake_out["option_groups"][0]["choices"][1]["price"] == "5000" and cake_out["deposit_percent"] == 60


def test_choice_questions_accept_only_listed_answers(client, cake):
    class P:
        name = "Cake"
        option_groups = None
        checkout_questions = [{"id": "how", "label": "Collection", "type": "choice", "required": True,
                               "choices": ["Pickup", "Delivery"]}]

    priced = price_item(P, [], [{"question_id": "how", "value": "delivery"}])
    assert priced.answers == [{"question": "Collection", "value": "Delivery", "type": "choice"}]
    with pytest.raises(OptionError):
        price_item(P, [], [{"question_id": "how", "value": "Teleport"}])

    saved = client.post("/inventory/products", json={
        "name": "Tray", "selling_price": "3000", "track_stock": False,
        "checkout_questions": [{"label": "Collection", "type": "choice", "choices": ["Pickup", " Delivery "]}],
    })
    assert saved.status_code == 201, saved.text
    assert saved.json()["checkout_questions"][0]["choices"] == ["Pickup", "Delivery"]
    too_few = client.post("/inventory/products", json={
        "name": "Tray 2", "selling_price": "3000",
        "checkout_questions": [{"label": "Collection", "type": "choice", "choices": ["Pickup"]}],
    })
    assert too_few.status_code == 422
