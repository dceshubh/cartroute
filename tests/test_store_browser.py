from types import SimpleNamespace

from cartroute.agents.market import (
    build_market_graph,
    build_view,
    offer_note,
    relevant,
    split_offer,
)
from cartroute.agents.store_browser import (
    BOT_CHECK,
    SHOP_HERE,
    BrowserScan,
    PagePrice,
    PageRead,
    address_marks,
    check_rows,
    find_store_page,
    on_site,
    page_shows,
)
from cartroute.domain.models import Chain, Store

MILK = "Lucerne Whole Milk 1 Gallon"
OTHER = "Organic Valley Whole Milk"
PAGE = """Pickup at 300 Bellevue Way NE
Lucerne Whole Milk 1 Gallon
$4.29
Buy 2, Save $1
Kirkland Signature Organic A2 Whole Milk, Half Gallon, 3-count
Warehouse Only Warehouse Price $11.99
Kirkland Signature Evaporated Milk 12-count Online Price $14.99
Bananas $0.18 each
"""


def _read(*rows):
    return PageRead(products=[PagePrice(**r) for r in rows])


def test_rows_must_be_on_the_page_and_be_the_item():
    best, dropped = check_rows(_read({"product_name": MILK, "price": 4.29}), PAGE, "milk",
                               relevant)  # fmt: skip
    assert best and best.price == 4.29 and not dropped
    best, dropped = check_rows(_read({"product_name": MILK, "price": 3.99}), PAGE, "milk",
                               relevant)  # fmt: skip
    assert best is None and "not on the page" in dropped[0]  # a price the page doesn't show
    best, dropped = check_rows(_read({"product_name": OTHER, "price": 4.29}), PAGE, "milk",
                               relevant)  # fmt: skip
    assert best is None and "name not on the page" in dropped[0]


def test_online_and_delivered_prices_are_not_shelf_prices():
    row = {
        "product_name": "Kirkland Signature Evaporated Milk 12-count",
        "price": 14.99,
        "price_label": "Online Price",
    }
    best, dropped = check_rows(_read(row), PAGE, "evaporated milk", relevant)
    assert best is None and "not the in-store price" in dropped[0]
    row = {"product_name": "Kirkland Signature Organic A2 Whole Milk, Half Gallon, 3-count", "price": 11.99,
           "price_label": "Warehouse Price"}  # fmt: skip
    assert check_rows(_read(row), PAGE, "milk", relevant)[0] is not None


def test_store_is_confirmed_only_by_its_address_or_name_on_the_page():
    marks = address_marks("300 Bellevue Way Northeast Bellevue", "Safeway")
    assert marks == ["300 Bellevue Way"]
    assert page_shows(PAGE, marks)
    assert not page_shows("Pickup at 5100 Broadway", marks)
    assert address_marks(None, "Costco Kirkland") == ["Kirkland"]


def test_store_controls_bot_checks_and_domains():
    for text in ("Shop Now", "Make This My Store", "Set as My Warehouse", "Shop this store"):
        assert SHOP_HERE.search(text), text
    assert not SHOP_HERE.search("Weekly Ad")
    assert BOT_CHECK.search("Press & Hold to confirm you are a human")
    assert on_site("https://local.safeway.com/x.html", ["safeway.com"])
    assert not on_site("https://www.instacart.com/store/safeway", ["safeway.com"])


STORE_URL = "https://local.safeway.com/safeway/wa/bellevue/300-bellevue-way-ne.html"


def test_store_page_comes_from_a_domain_restricted_search():
    class Search:
        def for_domains(self, domains):
            assert domains == ["safeway.com"]
            return self

        def invoke(self, _):
            return SimpleNamespace(content=f"See https://www.safeway.com/ and {STORE_URL}.")

    store = Store(
        store_id="s1", chain_id="safeway", name="Safeway", lat=47.6, lon=-122.2, address="300 Bellevue Way NE"
    )
    url = find_store_page(Search(), "Safeway", ["safeway.com"], store)
    assert (
        url == "https://local.safeway.com/safeway/wa/bellevue/300-bellevue-way-ne.html"
    )  # not the home page


def test_offers_reach_the_plan_label_and_a_sale_becomes_the_promo_price():
    row = {"item": "milk", "product_name": "Lucerne Whole Milk 1 gal", "price": 3.99, "regular_price": 4.29,
           "offers": ["Buy 2, Save $1"], "per": "each", "source_kind": "store_browser",
           "source_url": "https://www.safeway.com/shop/x?q=milk", "location_scope": "store"}  # fmt: skip
    assert offer_note(row) == " · offer: sale $3.99, regular $4.29; Buy 2, Save $1"
    chain = Chain(chain_id="safeway", name="Safeway", category="grocery", websites=("safeway.com",))
    store = Store(store_id="s1", chain_id="safeway", name="Safeway", lat=47.6, lon=-122.2)
    brand = SimpleNamespace(key="safeway", name="Safeway", chain=chain, stores=(store,), distance_mi=1.0)
    view = build_view([brand], [{"brand_key": "safeway", "prices": [row]}], ["milk"])
    [obs] = view.context.prices
    assert obs.price == 4.29 and obs.promo_price == 3.99 and obs.source == "store_browser"
    name, offer = split_offer(view.product_names[obs.product_id])
    assert "this store" in name and offer == "sale $3.99, regular $4.29; Buy 2, Save $1"


def test_browser_tier_runs_before_web_search_and_fills_only_what_it_found():
    chain = Chain(chain_id="target", name="Target", category="superstore", websites=("target.com",))
    store = Store(store_id="t1", chain_id="target", name="Target", lat=47.6, lon=-122.2)
    brand = SimpleNamespace(key="target", name="Target", chain=chain, stores=(store,), distance_mi=1.0)
    asked = {}

    class Browser:
        def scan(self, b, s, items, hints):
            asked["browser"] = list(items)
            return BrowserScan("target", prices=[{"item": "milk", "product_name": "Good & Gather Milk 1 gal",
                                "price": 3.59, "source_kind": "store_browser", "location_scope": "store",
                                "source_url": "https://www.target.com/s?searchTerm=milk"}])  # fmt: skip

    import cartroute.agents.market as market

    def fake_web(brand, items, *a, **k):
        asked["web"] = list(items)
        return market.BrandScan(brand.key)

    orig = market.scout_brand_web
    market.scout_brand_web = fake_web
    try:
        g = build_market_graph({"target": brand}, "Bellevue", (47.6, -122.2), object(), object(), None, None,
                               browser=Browser())  # fmt: skip
        out = g.invoke({"brand_keys": ["target"], "items": ["milk", "eggs"], "scans": []})
    finally:
        market.scout_brand_web = orig
    assert asked == {"browser": ["milk", "eggs"], "web": ["eggs"]}
    assert out["scans"][0]["prices"][0]["source_kind"] == "store_browser"
