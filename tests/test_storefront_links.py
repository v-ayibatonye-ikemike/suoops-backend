import pytest

from app.services.storefront_links import LinkError, clean_links, public_links, stored_links
from tests.test_storefront_checkout_safety import manual_store as manual_store  # noqa: F401


def test_handles_and_urls_normalise_to_https_on_the_network_domain():
    links = clean_links({
        "instagram": "@my.store", "tiktok": "tiktok.com/@mystore", "facebook": "https://m.facebook.com/mystore",
        "x": "@my_store", "youtube": "https://youtu.be/abc123", "whatsapp": "0803 123 4567",
        "website": "mystore.ng/shop?ref=bio", "custom": [{"label": "Menu", "url": "https://menu.example.com/a"},
                                                         {"label": "", "url": ""}],
    })
    assert links == {
        "instagram": "https://www.instagram.com/my.store", "tiktok": "https://tiktok.com/@mystore",
        "facebook": "https://m.facebook.com/mystore", "x": "https://x.com/my_store",
        "youtube": "https://youtu.be/abc123", "whatsapp": "2348031234567",
        "website": "https://mystore.ng/shop?ref=bio", "custom": [{"label": "Menu", "url": "https://menu.example.com/a"}],
    }
    assert public_links(links)["whatsapp"] == "https://wa.me/2348031234567"
    assert clean_links({"instagram": " ", "custom": []}) is None


@pytest.mark.parametrize("payload", [
    {"instagram": "https://evilinstagram.com/me"},
    {"instagram": "https://instagram.com.evil.com/me"},
    {"instagram": "http://instagram.com/me"},
    {"instagram": "https://instagram.com/"},
    {"tiktok": "my store"},
    {"x": "javascript:alert(1)"},
    {"website": "javascript:alert(1)//x.com"},
    {"website": "http://mystore.ng"},
    {"website": "https://user:pw@mystore.ng"},
    {"website": 'https://mystore.ng/"><script>'},
    {"whatsapp": "12345"},
    {"custom": [{"label": "Menu", "url": "data:text/html,hi"}]},
    {"custom": [{"label": "", "url": "https://ok.com"}]},
    {"custom": [{"label": f"L{i}", "url": "https://ok.com"} for i in range(4)]},
])
def test_unsafe_or_off_domain_links_are_rejected(payload):
    with pytest.raises(LinkError):
        clean_links(payload)


def test_tampered_stored_links_are_dropped_on_read():
    assert stored_links({"instagram": "javascript:alert(1)", "x": "https://x.com/ok", "custom": "bad"}) == {
        "x": "https://x.com/ok"}


def test_seller_saves_links_and_unlisted_store_shows_them_publicly(client, manual_store):  # noqa: F811
    response = client.patch("/inventory/storefront", json={"links": {"instagram": "@fruit", "whatsapp": "08031234567"}})
    assert response.status_code == 200, response.text
    assert response.json()["links"] == {"instagram": "https://www.instagram.com/fruit", "whatsapp": "2348031234567"}
    assert response.json()["live_in_search"] is False

    store = client.get("/public/store/teststore").json()
    assert not store.get("offline") and store["products"]
    assert store["links"] == {"instagram": "https://www.instagram.com/fruit", "whatsapp": "https://wa.me/2348031234567"}

    bad = client.patch("/inventory/storefront", json={"links": {"website": "http://fruit.ng"}})
    assert bad.status_code == 400 and "https://" in bad.json()["detail"]
    assert client.patch("/inventory/storefront", json={"description": "Fruit"}).json()["links"]["instagram"]
    assert client.patch("/inventory/storefront", json={"links": {}}).json()["links"] == {}
