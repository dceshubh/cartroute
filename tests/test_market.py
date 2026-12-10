"""Live market (store discovery → parallel price agents → live catalog), offline with fakes.

Store names below come from the recorded real OSM response; every price is a SYNTHETIC test value.
"""

from __future__ import annotations

import json
from datetime import date

from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from cartroute.accounts.profile import UserProfile
from cartroute.agents.market import (
    BrandPrices,
    FoundPrice,
    MarketService,
    PriceCache,
    build_market_graph,
    build_view,
    group_brands,
    validate_prices,
)
from cartroute.agents.shopping import ItemMention, ShoppingTurn, TripChanges, build_planner_graph
from cartroute.data.discovery import parse_overpass
from cartroute.data.world import DEFAULT_CHAINS, load_chains, load_world
from conftest import DEMO_WORLD

CHAINS = load_chains(DEFAULT_CHAINS)
HOME = (47.6101, -122.2015)
RECORDED = (
    DEMO_WORLD.parents[1]
    / "tests"
    / "fixtures"
    / "recorded"
    / "overpass_bellevue_downtown_5mi_2026-11-29.json"
)
# fakes: the research notes state each price, as the evidence check requires
NOTES = "Notes: tomatoes, a2 milk, milk, eggs, bread at $1.00, $2.00, $2.50, $3.00, $4.00, $5.00."
URL = "https://www.safeway.com/shop/product-details.item.html"  # on Safeway's own domain


def found_stores():
    return parse_overpass(json.loads(RECORDED.read_text()), list(CHAINS.values()))


def test_discovery_keeps_independent_grocers_as_their_own_brands():
    brands = group_brands(found_stores(), CHAINS, HOME, max_brands=50)
    keys = {b.key for b in brands}
    assert {"qfc", "safeway", "whole_foods", "costco", "india_metro", "mayuri"} <= keys
    locals_ = [b for b in brands if b.key.startswith("local-")]
    assert locals_ and all(b.chain.category == "grocery" for b in locals_)
    big = [b for b in brands if b.key in CHAINS]
    assert [b.distance_mi for b in big] == sorted(b.distance_mi for b in big)  # nearest first within a tier
    assert len(group_brands(found_stores(), CHAINS, HOME, max_brands=5)) == 5


def test_price_validation_requires_a_cited_source_and_a_listed_item():
    rows = [
        FoundPrice(
            item="Tomatoes", found=True, product_name="Roma tomatoes", price=1.29, per="lb", source_url=URL
        ),
        FoundPrice(item="onions", found=True, price=2.0, source_url="https://not.cited/x"),
        FoundPrice(item="potatoes", found=False),
        FoundPrice(item="caviar", found=True, price=3.0, source_url=URL),
        FoundPrice(item="a2 milk", found=True, price=999.0, source_url=URL),
    ]
    ok, dropped = validate_prices(rows, ["tomatoes", "onions", "potatoes", "a2 milk"], [URL])
    assert ok == [
        {
            "item": "tomatoes",
            "product_name": "Roma tomatoes",
            "price": 1.29,
            "per": "lb",
            "amount": 1.0,
            "amount_unit": "lb",
            "on_sale": False,
            "source_kind": "other",
            "source_url": URL,
            "location_scope": "unknown",
            "location": None,
        }
    ]
    assert len(dropped) == 3


class FakeSearch:
    """Search LLM stand-in: returns notes with a citation annotation, like the Responses API."""

    def invoke(self, messages):
        return AIMessage(content=[{"type": "text", "text": NOTES, "annotations": [{"url": URL}]}])


class FakeExtract:
    def __init__(self, price_by_brand_word):
        self.prices = price_by_brand_word
        self.calls = 0

    def with_structured_output(self, schema):
        outer = self

        class Runner:
            def invoke(self, messages):
                outer.calls += 1
                store = messages[1].content.split("\n")[0]
                price = next((p for w, p in outer.prices.items() if w in store.lower()), None)
                rows = [
                    FoundPrice(
                        item=i,
                        found=price is not None,
                        price=price,
                        source_url=URL,
                        evidence=f"{i} at ${price or 0:.2f}",
                    )
                    for i in ("tomatoes", "a2 milk")
                ]
                return BrandPrices(prices=rows)

        return Runner()


def test_fan_out_scans_every_brand_and_caches_results(tmp_path):
    brands = {b.key: b for b in group_brands(found_stores(), CHAINS, HOME, max_brands=6)}
    extract = FakeExtract({"safeway": 2.5, "qfc": 2.0, "whole": 3.0})
    cache = PriceCache(tmp_path / "m.sqlite")
    graph = build_market_graph(
        brands, "Bellevue, WA", HOME, FakeSearch(), extract, None, cache, source_order=False
    )
    out = graph.invoke({"brand_keys": list(brands), "items": ["tomatoes", "a2 milk"], "scans": []})
    assert {s["brand_key"] for s in out["scans"]} == set(brands) and extract.calls == len(brands)
    again = graph.invoke({"brand_keys": list(brands), "items": ["tomatoes", "a2 milk"], "scans": []})
    assert extract.calls == len(brands)  # second scan served from the cache, including "not found"
    assert sum(s["from_cache"] for s in again["scans"]) == sum(len(s["prices"]) for s in out["scans"])


class FakeKroger:
    def __init__(self):
        self.closed = False

    def locations_near_point(self, lat, lon, radius_miles=10, chain=None, limit=10):
        return [{"locationId": "70100123"}]

    def search_products(self, term, location_id, limit=10):
        return [
            {
                "productId": "1",
                "description": f"Kroger {term}",
                "items": [{"price": {"regular": 3.0, "promo": 2.5}, "size": "", "soldBy": "UNIT"}],
            }
        ]

    def close(self):
        self.closed = True


def test_kroger_chains_use_the_official_api_and_view_builds_a_catalog(tmp_path):
    class Discovery:
        def discover(self, lat, lon, radius):
            return found_stores()

    kroger = FakeKroger()
    svc = MarketService(
        Discovery(),
        CHAINS,
        FakeSearch(),
        FakeExtract({"safeway": 2.5}),
        None,
        kroger_factory=lambda: kroger,
        max_brands=8,
    )
    view = svc.view(HOME, 5, ["tomatoes", "a2 milk"], "Bellevue, WA")
    assert kroger.closed
    qfc = next(s for s in view.scans if s["brand_key"] == "qfc")
    assert qfc["prices"][0]["price"] == 2.5 and qfc["prices"][0]["source_kind"] == "kroger_api"
    assert set(view.item_products["tomatoes"]) >= {"tomatoes@qfc", "tomatoes@safeway"}
    obs = [p for p in view.context.prices if p.product_id == "tomatoes@qfc"]
    assert obs and all(o.source.value == "kroger_api" for o in obs)


def test_planner_prices_every_item_live_including_ones_never_seen_before():
    world = load_world(DEMO_WORLD)
    brands = group_brands(found_stores(), CHAINS, HOME, max_brands=10)
    scans = [
        {
            "brand_key": "safeway",
            "prices": [
                {
                    "item": i,
                    "product_name": f"{i} (synthetic)",
                    "price": p,
                    "per": "each",
                    "on_sale": False,
                    "source_kind": "store_website",
                    "source_url": URL,
                }
                for i, p in [("tomatoes", 1.5), ("potatoes", 3.0), ("onions", 1.0), ("a2 milk", 4.0)]
            ],
        }
    ]
    view = build_view(brands, scans, ["tomatoes", "potatoes", "onions", "a2 milk"])
    calls = []

    def market(items, home, radius):
        calls.append(items)
        return view

    profile = UserProfile(user_id="u", display_name="u", home_lat=HOME[0], home_lon=HOME[1])
    llm = type("L", (), {})()
    turns = [
        ShoppingTurn(
            intent="plan_trip",
            trip=TripChanges(day="Monday"),
            add_items=[ItemMention(name=n) for n in ("tomatoes", "potatoes", "onions", "a2 milk")],
        )
    ]

    class Scripted:
        def with_structured_output(self, schema):
            return self

        def invoke(self, messages):
            return turns.pop(0)

    g = build_planner_graph(
        world, lambda: profile, Scripted(), InMemorySaver(), date(2026, 11, 30), market=market
    )
    cfg = {"configurable": {"thread_id": "m"}}
    g.invoke({"message": "tomatoes, potatoes, onions, a2 milk; plan for Monday", "history": []}, cfg)
    out = g.invoke(Command(resume={"remove": []}), cfg)
    assert calls == [["tomatoes", "potatoes", "onions", "a2 milk"]] and out["unpriced"] == []
    labels = {ln["label"] for s in out["plan"]["stops"] for ln in s["lines"]}
    assert labels == {"tomatoes", "potatoes", "onions", "a2 milk"}
    assert out["plan_products"]["tomatoes@safeway"] == "tomatoes (synthetic) (each) · location not stated"
    assert "checked live prices at 10 grocery brands" in out["reply"]
    del llm


def test_prices_are_compared_per_pound_and_bulk_packs_cost_the_whole_pack():
    from cartroute.agents.market import comparable_offers, match_item

    rows = [
        {"price": 2.19, "amount": 1, "amount_unit": "lb", "per": "lb"},  # loose, per lb
        {"price": 0.29, "amount": 0.25, "amount_unit": "lb"},  # one tomato ≈ 0.25 lb → $1.16/lb
        {"price": 26.99, "amount": 25, "amount_unit": "lb"},  # 25 lb case: must buy all of it
        {"price": 0.95, "amount": None, "amount_unit": "count"},  # per piece, weight unknown: not comparable
    ]
    got = [(price, qty, label) for _, price, qty, label in comparable_offers(rows)]
    assert got == [(2.19, 1, "per lb"), (1.16, 1, "per lb"), (26.99, 25, "25 lb pack")]
    milk = [
        {"price": 5.49, "amount": 59, "amount_unit": "fl_oz"},
        {"price": 4.69, "amount": None, "amount_unit": None},
    ]
    assert [(p, q, lab) for _, p, q, lab in comparable_offers(milk)] == [(5.49, 1, "each"), (4.69, 1, "each")]
    assert match_item("Tomatoes — loose, common type", ["tomatoes", "a2 milk"]) == "tomatoes"
    assert match_item("a2 milk — common whole-milk carton", ["milk", "a2 milk"]) == "a2 milk"
    assert match_item("caviar", ["tomatoes"]) is None


def test_flaky_store_search_falls_back_to_a_smaller_area_and_says_so():
    class Flaky:
        def __init__(self):
            self.radii = []

        def discover(self, lat, lon, radius):
            self.radii.append(radius)
            if radius > 5:
                raise RuntimeError("HTTP 502")
            return found_stores()

    d = Flaky()
    svc = MarketService(d, CHAINS, FakeSearch(), FakeExtract({"safeway": 2.5}), None, max_brands=3)
    view = svc.view(HOME, 10, ["tomatoes"], "Bellevue, WA")
    assert d.radii == [10, 5.0] and "used stores within 5 mi" in view.note and view.brands


def test_kroger_candidates_skip_dishes_and_honour_brand_preferences():
    from cartroute.agents.market import kroger_candidates

    names = [
        "Private Selection Indian Inspired Palak Paneer",
        "GoodCook Fry Pan",
        "Amul Paneer 200g",
        "Nanak Paneer 14 oz",
        "Fresh Roma Tomato",
        "Hunts Tomato Sauce",
    ]
    ps = [{"description": d} for d in names]
    assert [p["description"] for p in kroger_candidates(ps, "paneer", None)] == [
        "Amul Paneer 200g",
        "Nanak Paneer 14 oz",
    ]
    assert [p["description"] for p in kroger_candidates(ps, "paneer", "only Amul paneer")] == [
        "Amul Paneer 200g"
    ]
    assert [p["description"] for p in kroger_candidates(ps, "tomatoes", None)] == ["Fresh Roma Tomato"]
    assert [p["description"] for p in kroger_candidates(ps, "tomato sauce", None)] == ["Hunts Tomato Sauce"]


def test_singular_forms_match_across_plural_and_singular():
    from cartroute.agents.market import relevant, singular

    pairs = {
        "apples": "apple",
        "tomatoes": "tomato",
        "potatoes": "potato",
        "limes": "lime",
        "berries": "berry",
        "boxes": "box",
        "peaches": "peach",
        "chips": "chip",
        "entrees": "entree",
        "oranges": "orange",
        "hummus": "hummus",
        "asparagus": "asparagus",
        "egg": "egg",
    }
    assert {w: singular(w) for w in pairs} == pairs
    assert relevant("Gala Apples", "apple") and relevant("Apple Gala", "apples")
    assert relevant("Limes", "lime") and relevant("Lime", "limes") and relevant("Navel Oranges", "orange")
    assert relevant("Sabra Classic Hummus", "hummus") and relevant("Asparagus Bunch", "asparagus")


def test_prepared_words_and_hints_match_after_stemming():
    from cartroute.agents.market import kroger_candidates

    ps = [{"description": d} for d in ["Kettle Potato Chip", "Russet Potatoes", "Paneer Entrees Pack"]]
    assert [p["description"] for p in kroger_candidates(ps, "potatoes", None)] == ["Russet Potatoes"]
    assert kroger_candidates(ps, "paneer", None) == []
    limes = [{"description": "Key Limes Bag"}, {"description": "Persian Lime"}]
    assert [p["description"] for p in kroger_candidates(limes, "lime", "key limes")] == ["Key Limes Bag"]


def test_inferred_preferences_rank_but_never_filter_kroger_products():
    from cartroute.agents.market import kroger_candidates

    ps = [{"description": d} for d in ["Simple Truth Organic a2 Milk Whole", "Kroger a2 Milk 2%"]]
    # A learned Costco receipt line shares no words with Kroger's products: still priced, not dropped.
    got = kroger_candidates(ps, "a2 milk", "KS ORG A2 4C", explicit=False)
    assert len(got) == 2
    got = kroger_candidates(ps, "a2 milk", "kroger 2%", explicit=False)
    assert got[0]["description"] == "Kroger a2 Milk 2%"  # shares hint words → ranked first
    assert [p["description"] for p in kroger_candidates(ps, "a2 milk", "Simple Truth", explicit=True)] == [
        "Simple Truth Organic a2 Milk Whole"
    ]
    assert kroger_candidates(ps, "a2 milk", "Horizon", explicit=True) == []
    from cartroute.agents.market import _first_kroger_price

    priced = [{**p, "productId": "1", "items": [{"price": {"regular": 5.0}, "size": "64 fl oz"}]} for p in ps]
    loc = {"locationId": "L1"}
    learned = {"preference": "KS ORG A2 4C", "kind": "inferred"}
    assert _first_kroger_price(priced, "a2 milk", loc, learned) is not None  # the Kroger path ranks only
    assert _first_kroger_price(priced, "a2 milk", loc, {"preference": "Horizon", "kind": "explicit"}) is None


def test_package_weights_do_not_switch_an_item_to_per_pound():
    from cartroute.agents.market import comparable_offers, parse_size

    amount, unit = parse_size("14 oz")
    kroger = {"item": "paneer", "price": 5.99, "per": "each", "amount": amount, "amount_unit": unit}
    web = {"item": "paneer", "price": 3.49, "per": "each", "amount": None, "amount_unit": None}
    assert [(r["price"], p, q, lab) for r, p, q, lab in comparable_offers([kroger, web])] == [
        (5.99, 5.99, 1, "each"),
        (3.49, 3.49, 1, "each"),
    ]


def test_price_cache_keys_include_the_preference(tmp_path):
    from cartroute.agents.market import hint_key

    cache = PriceCache(tmp_path / "m.sqlite")
    amul = {"preference": "Amul paneer", "kind": "explicit"}
    cache.put("qfc", "paneer", {"item": "paneer", "price": 6.0, "per": "each"}, hint=hint_key(amul))
    assert cache.get("qfc", "paneer") == (False, None)  # no preference: a different lookup
    hit, row = cache.get("qfc", "paneer", hint=hint_key(amul))
    assert hit and row["price"] == 6.0
    assert hint_key(None) == "" and len(hint_key(amul)) <= 16
    assert hint_key(amul) != hint_key({"preference": "Amul paneer", "kind": "inferred"})


def test_old_cache_rows_are_ignored_after_the_schema_bump(tmp_path):
    import sqlite3

    path = tmp_path / "m.sqlite"
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE prices_v2 (brand TEXT, item TEXT, row TEXT, at REAL, PRIMARY KEY (brand, item))"
        )
        c.execute("INSERT INTO prices_v2 VALUES ('qfc', 'paneer', '{\"price\": 1.0}', 9e12)")
    assert PriceCache(path).get("qfc", "paneer") == (False, None)


def test_price_prompt_says_which_preferences_are_stated_and_which_learned():
    from cartroute.agents.market import price_prompt

    text = price_prompt(
        "QFC",
        "Bellevue",
        ["paneer", "a2 milk"],
        {
            "paneer": {"preference": "Amul", "kind": "explicit"},
            "a2 milk": {"preference": "KS ORG A2", "kind": "inferred"},
        },
    )
    assert "paneer (this shopper only buys: Amul)" in text
    assert "a2 milk (this shopper usually buys: KS ORG A2" in text
