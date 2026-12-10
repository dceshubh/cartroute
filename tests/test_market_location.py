"""Which stores a live scan covers, and which store location each price is for (Dec 8 fixes)."""

from __future__ import annotations

import json

from langchain_core.messages import AIMessage

from cartroute.agents import market as mk
from cartroute.agents.market import (
    BrandPrices,
    FoundPrice,
    PriceCache,
    build_market_graph,
    build_view,
    city_of,
    group_brands,
    location_note,
    price_prompt,
)
from cartroute.data.discovery import parse_overpass
from cartroute.data.world import DEFAULT_CHAINS, load_chains
from conftest import DEMO_WORLD

CHAINS = load_chains(DEFAULT_CHAINS)
HOME = (47.6101, -122.2015)
RECORDED = DEMO_WORLD.parents[1] / "tests/fixtures/recorded/overpass_bellevue_downtown_5mi_2026-11-29.json"
# fakes: the research notes state each price, as the evidence check requires
NOTES = "Notes: tomatoes, a2 milk, milk, eggs, bread at $1.00, $2.00, $2.50, $3.00, $4.00, $5.00."
URL = "https://www.safeway.com/shop/product-details.item.html"  # on Safeway's own domain


def found_stores():
    return parse_overpass(json.loads(RECORDED.read_text()), list(CHAINS.values()))


# --- which brands are scanned ---------------------------------------------------------------------------


def test_known_chains_are_never_crowded_out_by_nearer_independents():
    """Real Overpass data for downtown Bellevue: 15 brands used to be the 15 nearest, dropping Walmart and
    Costco (3–4 mi) behind a dozen small grocers. Known chains now come before independents."""
    everything = group_brands(found_stores(), CHAINS, HOME, max_brands=999)
    known_here = {b.key for b in everything if b.key in CHAINS}
    assert {"walmart", "costco"} <= known_here
    kept = [b.key for b in group_brands(found_stores(), CHAINS, HOME, max_brands=15)]
    assert known_here <= set(kept)  # every known chain in range is scanned
    first_local = next(i for i, k in enumerate(kept) if k.startswith("local-"))
    assert all(k.startswith("local-") for k in kept[first_local:])  # independents only fill what's left


def test_the_shoppers_own_chains_come_first():
    """Memberships and chains on the shopper's receipts are scanned even when the cap is tight."""
    kept = [
        b.key for b in group_brands(found_stores(), CHAINS, HOME, max_brands=3, preferred={"india_metro"})
    ]
    assert kept[0] == "india_metro" and len(kept) == 3
    local = next(b.key for b in group_brands(found_stores(), CHAINS, HOME, 999) if b.key.startswith("local-"))
    assert group_brands(found_stores(), CHAINS, HOME, max_brands=1, preferred={local})[0].key == local


# --- which location a price is for ----------------------------------------------------------------------


def test_city_of_reads_the_city_out_of_a_home_label():
    assert city_of("98004, Bellevue, King County") == "Bellevue"
    assert city_of("Bellevue, WA") == "Bellevue"
    assert city_of("Redmond") == "Redmond"


def test_price_prompt_searches_the_store_then_the_city_then_the_radius():
    prompt = price_prompt(
        "Whole Foods Market", "98004, Bellevue, King County", ["milk"], store="Whole Foods, 888 116th Ave NE",
        radius_miles=10, tier="website", domains=("wholefoodsmarket.com",),
    )  # fmt: skip
    store_at = prompt.index("888 116th Ave NE")
    city_at = prompt.index("another Whole Foods Market store in Bellevue")
    area_at = prompt.index("within 10 miles of 98004, Bellevue, King County")
    assert store_at < city_at < area_at
    assert "own website or weekly ad (wholefoodsmarket.com)" in prompt and "no delivery apps" in prompt
    assert "Never use a price from a Whole Foods Market store outside that area" in prompt
    delivery = price_prompt("Safeway", "Bellevue", ["milk"], tier="delivery", domains=mk.DELIVERY_DOMAINS)
    assert "delivery-app listings for Safeway (instacart.com, doordash.com, ubereats.com)" in delivery


# --- strict source order (ADR-029) ------------------------------------------------------------------------


class PassSearch:
    """Answers each pass with the pages its domains allow: records which domains each pass was limited to."""

    def __init__(self, pages):
        self.pages, self.passes = pages, []

    def for_domains(self, domains):
        self.passes.append(tuple(domains))
        outer = self

        class _M:
            def invoke(self, msgs):
                urls = [u for u in outer.pages if mk.on_domains(u, domains)]
                return AIMessage(
                    content=[{"type": "text", "text": NOTES, "annotations": [
                        {"type": "url_citation", "url": u} for u in urls]}]
                )  # fmt: skip

        return _M()


class PassExtract:
    """Prices whatever is on the cited pages: `found` maps URL → {item: price}."""

    def __init__(self, found):
        self.found = found

    def with_structured_output(self, _schema):
        outer = self

        class _S:
            def invoke(self, msgs):
                text = msgs[-1].content
                rows = [
                    FoundPrice(
                        item=i, found=True, price=p, source_url=u, evidence=f"{i} at ${p:.2f}"
                    )
                    for u, prices in outer.found.items() if u in text for i, p in prices.items()
                ]  # fmt: skip
                return BrandPrices(prices=rows)

        return _S()


SAFEWAY_PAGE = "https://www.safeway.com/shop/product-details.milk.html"
DOORDASH_PAGE = "https://www.doordash.com/convenience/store/safeway-bellevue/eggs"
REVIEW_PAGE = "https://www.restaurantguru.com/safeway-bellevue"


def _safeway():
    return {b.key: b for b in group_brands(found_stores(), CHAINS, HOME, 999) if b.key == "safeway"}


def test_own_website_first_then_delivery_apps_and_nothing_else():
    search = PassSearch([SAFEWAY_PAGE, DOORDASH_PAGE, REVIEW_PAGE])
    extract = PassExtract(
        {SAFEWAY_PAGE: {"milk": 3.0}, DOORDASH_PAGE: {"eggs": 5.0, "milk": 4.5}, REVIEW_PAGE: {"bread": 1.0}}
    )
    out = build_market_graph(_safeway(), "Bellevue", HOME, search, extract, None, None).invoke(
        {"brand_keys": ["safeway"], "items": ["milk", "eggs", "bread"], "scans": []}
    )
    assert search.passes == [("safeway.com",), mk.DELIVERY_DOMAINS]  # website pass, then delivery apps
    rows = {r["item"]: r for r in out["scans"][0]["prices"]}
    assert rows["milk"]["price"] == 3.0 and rows["milk"]["source_kind"] == "store_website"  # site wins
    assert rows["eggs"]["source_kind"] == "delivery_app"  # only because the site had no eggs
    assert "bread" not in rows  # a review site is never a price source


def test_a_price_cited_off_the_allowed_domains_is_rejected_by_code():
    rows = [
        FoundPrice(item="milk", found=True, price=3.0, source_url=REVIEW_PAGE, source_kind="store_website")
    ]
    ok, dropped = mk.validate_prices(rows, ["milk"], [REVIEW_PAGE], ("safeway.com",), "website")
    assert ok == [] and "restaurantguru.com is not allowed in the website pass" in dropped[0]
    rows = [FoundPrice(item="milk", found=True, price=3.0, source_url=SAFEWAY_PAGE, source_kind="weekly_ad")]
    ok, _ = mk.validate_prices(rows, ["milk"], [SAFEWAY_PAGE], ("safeway.com",), "website")
    assert ok[0]["source_kind"] == "weekly_ad"
    assert mk.on_domains("https://shop.mayuriseattle.com/x", ["mayuriseattle.com"])
    assert not mk.on_domains("https://notsafeway.com/x", ["safeway.com"])


def test_brands_without_a_known_site_go_straight_to_delivery_apps_and_osm_sites_count():
    assert mk.shop_sites(["https://www.facebook.com/indiametro", None]) == ()
    assert mk.shop_sites(["https://shop.example-grocer.com/"]) == ("shop.example-grocer.com",)
    india = next(b for b in group_brands(found_stores(), CHAINS, HOME, 999) if b.key == "india_metro")
    assert mk.source_passes(india) == [("delivery", mk.DELIVERY_DOMAINS)]


def test_receipts_come_before_the_last_cached_price_and_a_live_price_beats_both(tmp_path):
    cache = PriceCache(tmp_path / "m.sqlite", ttl_s=0)  # everything already expired: re-search
    brands = _safeway()
    key = mk.price_key(mk.nearest_store(brands["safeway"], HOME))
    last = {"item": "milk", "product_name": "Milk", "price": 2.0, "per": "each",
            "source_kind": "store_website", "source_url": SAFEWAY_PAGE}  # fmt: skip
    cache.put("safeway", "milk", last, key)
    nothing = PassSearch([])
    out = build_market_graph(brands, "Bellevue", HOME, nothing, PassExtract({}), None, cache).invoke(
        {"brand_keys": ["safeway"], "items": ["milk"], "scans": []}
    )
    [stale] = out["scans"][0]["prices"]
    assert stale["stale"] and stale["price"] == 2.0  # neither source had it: the last price, labelled
    assert cache.get_stale("safeway", "milk", key)["price"] == 2.0  # "not found" kept the last price
    receipt = {"item": "milk", "chain_id": "safeway", "product_name": "Lucerne milk", "price": 2.6,
               "per": "each", "purchased_at": "2026-01-01T00:00:00+00:00", "receipt_id": "r1"}  # fmt: skip
    view = build_view(list(brands.values()), out["scans"], ["milk"], receipt_prices=[receipt])
    [pid] = view.item_products["milk"]
    assert "your receipt" in view.product_names[pid]  # an old receipt still beats a cached price
    live = [{"brand_key": "safeway", "prices": [{**stale, "stale": False, "price": 3.1}]}]
    view = build_view(list(brands.values()), live, ["milk"], receipt_prices=[receipt])
    assert "your receipt" not in view.product_names[view.item_products["milk"][0]]


def test_costco_website_prices_count_as_online_prices():
    costco = next(b for b in group_brands(found_stores(), CHAINS, HOME, 999) if b.key == "costco")
    row = {"item": "eggs", "product_name": "Eggs 24ct", "price": 8.0, "per": "each",
           "source_kind": "store_website", "source_url": "https://www.costco.com/eggs.html"}  # fmt: skip
    view = build_view([costco], [{"brand_key": "costco", "prices": [row]}], ["eggs"])
    assert view.context.prices and all(o.online_only for o in view.context.prices)


def test_nearest_store_is_the_target_and_the_cache_key():
    wf = next(b for b in group_brands(found_stores(), CHAINS, HOME, 999) if b.key == "costco")
    near = mk.nearest_store(wf, HOME)
    assert all(
        mk.haversine_miles(HOME, (near.lat, near.lon)) <= mk.haversine_miles(HOME, (s.lat, s.lon))
        for s in wf.stores
    )
    assert mk.price_key(near).startswith(near.store_id + "|")
    assert mk.price_key(near) != mk.price_key(
        near, {"preference": "Kirkland Signature milk", "kind": "explicit"}
    )


def test_location_scope_flows_from_the_agent_to_the_plan(tmp_path):
    """The extractor's scope reaches the row, the cache and the product label; it also scales confidence."""
    brands = {
        b.key: b for b in group_brands(found_stores(), CHAINS, HOME, max_brands=999) if b.key == "safeway"
    }
    prompts = []

    class Search:
        def invoke(self, messages):
            prompts.append(messages[0].content)
            return AIMessage(content=[{"type": "text", "text": NOTES, "annotations": [{"url": URL}]}])

    class Extract:
        def with_structured_output(self, schema):
            return self

        def invoke(self, messages):
            assert "Target store:" in messages[1].content
            return BrandPrices(
                prices=[
                    FoundPrice(
                        item="milk",
                        found=True,
                        price=4.0,
                        evidence="milk at $4.00",
                        source_url=URL,
                        location_scope="store",
                    ),
                    FoundPrice(
                        item="eggs",
                        found=True,
                        price=3.0,
                        evidence="eggs at $3.00",
                        source_url=URL,
                        location_scope="city",
                        location="Safeway, 15000 NE 24th St, Bellevue",
                    ),  # fmt: skip
                    FoundPrice(
                        item="bread", found=True, price=2.0, evidence="bread at $2.00", source_url=URL
                    ),
                ]
            )

    cache = PriceCache(tmp_path / "m.sqlite")
    graph = build_market_graph(
        brands, "98004, Bellevue, King County", HOME, Search(), Extract(), None, cache, radius_miles=10
    )
    out = graph.invoke({"brand_keys": ["safeway"], "items": ["milk", "eggs", "bread"], "scans": []})
    target = mk.nearest_store(brands["safeway"], HOME)
    assert (target.address or target.name) in prompts[0] and "within 10 miles" in prompts[0]
    rows = {r["item"]: r for r in out["scans"][0]["prices"]}
    assert [rows[i]["location_scope"] for i in ("milk", "eggs", "bread")] == ["store", "city", "unknown"]
    assert cache.get("safeway", "eggs", mk.price_key(target))[1]["location"].startswith("Safeway, 15000")

    view = build_view(list(brands.values()), out["scans"], ["milk", "eggs", "bread"])
    names = view.product_names
    assert names["milk@safeway"].endswith("· this store")
    assert names["eggs@safeway"].endswith("· price from Safeway, 15000 NE 24th St, Bellevue")
    assert names["bread@safeway"].endswith("· location not stated")
    conf = {o.product_id: o.confidence for o in view.context.prices}
    assert conf["milk@safeway"] > conf["eggs@safeway"] > conf["bread@safeway"]


def test_kroger_prices_are_for_the_named_store():
    row = mk._first_kroger_price(
        [
            {
                "productId": "1",
                "description": "Kroger 2% Milk",
                "items": [{"price": {"regular": 3.49}, "size": "1 gal"}],
            }
        ],
        "milk",
        {
            "locationId": "70500808",
            "name": "QFC - Bellevue Village",
            "address": {"addressLine1": "1 Main St"},
        },
    )
    assert row["location_scope"] == "store" and row["location"] == "QFC - Bellevue Village (1 Main St)"


def test_location_note_wording():
    assert location_note({"location_scope": "nearby"}) == " · price from a nearby store"
    assert location_note({}) == " · location not stated"  # rows cached before Dec 8 carry no scope


def test_judge_is_told_which_location_the_row_claims():
    from cartroute.evals.judge import judge

    seen = []

    class Judge:
        def with_structured_output(self, schema):
            return self

        def invoke(self, messages):
            seen.append(messages[1].content)
            return {"reasoning": "ok", "verdict": "SUPPORTED"}

    row = {"item": "bananas", "product_name": "Dole 3 lb", "price": 2.21, "per": "each"}
    judge(Judge(), {"brand": "costco", "notes": "n", "row": row})
    judge(
        Judge(),
        {"brand": "costco", "notes": "n", "row": {**row, "location_scope": "nearby", "location": "Redmond"}},
    )
    assert "Claimed location" not in seen[0]  # older rows: unchanged claim
    assert "Claimed location: a store of this chain elsewhere in the search area (Redmond)" in seen[1]


# --- review findings (Dec 8) ------------------------------------------------------------------------------


def test_a_failed_website_pass_stops_before_delivery_apps():
    class Boom:
        def __init__(self):
            self.passes = []

        def for_domains(self, domains):
            self.passes.append(tuple(domains))
            return self

        def invoke(self, messages):
            raise RuntimeError("search down")

    search = Boom()
    scan = mk.scout_brand_web(_safeway()["safeway"], ["milk"], "Bellevue", search, PassExtract({}), retries=0)
    assert scan.error and search.passes == [("safeway.com",)]  # never answered by a delivery app instead


def test_shop_sites_and_configured_websites_are_normalised():
    assert mk.shop_sites(
        ["https://www.instacart.com/store/x", "https://a.com;https://b.com", "not a url"]
    ) == (
        "a.com",
        "b.com",
    )
    from cartroute.domain.models import Chain

    assert Chain(chain_id="s", name="S", websites=("https://www.Safeway.com/",)).websites == ("safeway.com",)
    assert mk.on_domains("https://www.safeway.com./x", ["safeway.com"])


def test_pages_that_are_not_a_products_page_are_rejected():
    for url in (
        "https://www.safeway.com/bundles/grinch-fruit-skewers",
        "https://www.walmart.com/store/3098-bellevue-wa/shopping-services",
        "https://shop.mayuriseattle.com/",
        "https://www.safeway.com/?FullSite=Y&reloaded=true",
        "https://www.wholefoodsmarket.com/alm/category?x=1",
        "https://www.ubereats.com/brand-city/kirkland-wa/costco",
        "https://www.target.com/sl/bellevue/3275/grocery",
        "https://www.traderjoes.com/home?stream=top&utm_source=openai",
        "https://www.example-grocer.com/en-us/",
    ):
        assert mk.not_a_price_page(url), url
    for url in (
        "https://www.target.com/p/-/A-14713534",
        "https://www.traderjoes.com/home/products/pdp/bananas-048053",
        "https://www.uwajimaya.com/wp-content/uploads/2026/12/WeeklyAd-12.02.26-V2.pdf",
        "https://www.doordash.com/convenience/store/pcc-community-markets-bellevue-24769423/",
        "kroger-api:products/0000000004011@70500808",
    ):
        assert mk.not_a_price_page(url) is None, url


def test_an_extracted_price_must_be_quoted_from_the_notes():
    notes = "Safeway lists Lucerne Large Cage Free Eggs, 12 count, at $1.99 this week."
    good = FoundPrice(
        item="eggs", found=True, price=1.99, evidence="Lucerne Large Cage Free Eggs, 12 count, at $1.99"
    )
    assert mk.evidence_problem(good, notes) is None
    wrong = good.model_copy(update={"price": 3.99})  # the Dec 8 extraction error
    assert "does not state 3.99" in mk.evidence_problem(wrong, notes)
    made_up = good.model_copy(update={"evidence": "Organic eggs 18 count for $1.99 at the Redmond store"})
    assert mk.evidence_problem(made_up, notes) == "evidence is not in the notes"
    assert mk.evidence_problem(good.model_copy(update={"evidence": None}), notes) == "no evidence sentence"


def test_counted_packs_compare_per_common_pack_and_unknown_counts_are_left_out():
    def egg(price, n):
        return {"item": "eggs", "product_name": "Eggs", "price": price, "per": "each",
                "amount": n, "amount_unit": "count" if n else None}  # fmt: skip

    offers = mk.comparable_offers([egg(1.49, 12), egg(12.49, 30), egg(5.44, None), egg(3.79, 12)])
    by_price = {round(o[1], 2): o[3] for o in offers}
    assert set(by_price) == {1.49, 3.79, 5.0}  # 30 eggs for $12.49 = $5.00 per 12; unknown count dropped
    assert "30-count pack at $12.49" in by_price[5.0]


def test_anomaly_flag_compares_like_with_like_and_does_not_stick(tmp_path):
    cache = PriceCache(tmp_path / "m.sqlite")
    base = {"item": "milk", "product_name": "Milk", "per": "each", "source_url": SAFEWAY_PAGE}
    cache.put("safeway", "milk", {**base, "price": 2.0, "source_kind": "delivery_app"})
    cache.put("safeway", "milk", {**base, "price": 4.0, "source_kind": "store_website"})
    assert "anomaly" not in cache.get("safeway", "milk")[1]  # a website price isn't a "change" from an app
    cache.put("safeway", "milk", {**base, "price": 9.0, "source_kind": "store_website"})
    assert "anomaly" in cache.get("safeway", "milk")[1]
    cache.put("safeway", "milk", None)
    assert "anomaly" not in cache.get_stale("safeway", "milk")


def test_a_stores_own_delivery_storefront_counts_as_a_delivery_price():
    url = "https://sameday.costco.com/store/costco/products/3308878-kirkland-signature-cage-free-eggs"
    rows = [FoundPrice(item="eggs", found=True, price=4.98, source_url=url, source_kind="store_website")]
    ok, _ = mk.validate_prices(rows, ["eggs"], [url], ("costco.com",), "website")
    assert ok[0]["source_kind"] == "delivery_app"


def test_a_cached_price_from_a_non_product_page_is_not_served(tmp_path):
    cache = mk.PriceCache(tmp_path / "m.sqlite")
    bad = {"item": "paneer", "price": 4.99, "per": "each", "source_kind": "store_website",
           "source_url": "https://www.traderjoes.com/home?stream=top"}  # fmt: skip
    good = {
        **bad,
        "item": "basmati rice",
        "source_url": "https://www.traderjoes.com/home/products/pdp/x-025880",
    }
    cache.put("trader_joes", "paneer", bad)
    cache.put("trader_joes", "basmati rice", good)
    assert cache.get("trader_joes", "paneer") == (False, None)
    hit, row = cache.get("trader_joes", "basmati rice")
    assert hit and row["price"] == 4.99
