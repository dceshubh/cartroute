"""Receipt agent validation, purchase history, preferences (LangGraph Store), market fault tolerance.

All receipt contents and prices here are SYNTHETIC test values.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from langgraph.store.memory import InMemoryStore
from pypdf.errors import PdfReadError

from cartroute.agents import market as mk
from cartroute.agents.market import Brand, BrandScan, PriceCache, build_market_graph, build_view
from cartroute.agents.receipts import ReceiptLineOut, ReceiptOut, extract_receipt, file_to_content, validate
from cartroute.data.world import DEFAULT_CHAINS, load_chains
from cartroute.domain.models import Chain, Store
from cartroute.memory.history import (
    PurchaseHistory,
    hints_for,
    infer_preferences,
    preferences,
    remember_explicit,
)

CHAINS = list(load_chains(DEFAULT_CHAINS).values())


def receipt(
    store="COSTCO REDMOND #1225", when="2026-11-28T14:44:00", subtotal=12.0, lines=None
) -> ReceiptOut:
    lines = lines or [
        ReceiptLineOut(raw_text="KS ORG A2 4C card 4111 1111 1111 1111", item="A2 Milk", line_total=7.0),
        ReceiptLineOut(raw_text="KS PANEER", item="paneer", product="Kirkland paneer 2 lb", line_total=5.0),
    ]
    return ReceiptOut(store_name=store, purchased_at=when, subtotal=subtotal, lines=lines)


def test_validation_reconciles_maps_store_and_redacts_card_numbers():
    r = validate(receipt(), CHAINS)
    assert r.chain_id == "costco" and r.reconciled is True and r.total == 12.0
    assert "4111" not in r.lines[0].raw_text and "[redacted]" in r.lines[0].raw_text
    assert r.lines[0].item == "a2 milk"  # normalised for history
    upc = validate(
        receipt(lines=[ReceiptLineOut(raw_text="SALAD KIT 003022304185", line_total=12.0)]), CHAINS
    )
    assert upc.lines[0].raw_text == "SALAD KIT 003022304185"  # 12-digit UPCs are product codes, kept
    bad = validate(receipt(subtotal=20.0, when="not a date"), CHAINS)
    assert bad.reconciled is False and bad.purchased_at is None and len(bad.notes) == 2
    junk = validate(
        receipt(
            lines=[ReceiptLineOut(raw_text="X", line_total=-3), ReceiptLineOut(raw_text="Y", line_total=2)],
            subtotal=None,
        ),
        CHAINS,
    )
    assert [ln.raw_text for ln in junk.lines] == ["Y"] and junk.reconciled is None


def test_extract_receipt_sends_images_to_the_model_and_rejects_textless_pdfs():
    seen = {}

    class FakeVision:
        def with_structured_output(self, schema):
            return self

        def invoke(self, messages):
            seen["content"] = messages[1].content
            return receipt()

    r = extract_receipt(b"\x89PNG fake", "r.png", FakeVision(), CHAINS)
    assert r.chain_id == "costco" and seen["content"][1]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )
    with pytest.raises((ValueError, PdfReadError)):  # not a valid PDF → a clear error, never a guess
        file_to_content(b"%PDF-1.4 not really", "r.pdf")


def test_history_prices_and_preferences(tmp_path):
    h = PurchaseHistory(tmp_path / "h.sqlite")
    store = InMemoryStore()
    for n in range(3):
        when = (datetime.now(UTC) - timedelta(days=7 * n)).isoformat()
        assert h.add("u", f"r{n}", validate(receipt(when=when), CHAINS)) == 2
    assert h.add("u", "r0", validate(receipt(), CHAINS)) == 0  # same receipt twice is ignored
    assert h.add("someone-else", "r0", validate(receipt(), CHAINS)) == 2  # but another user may add it
    prices = {
        (p["item"], p["chain_id"]): p["price"] for p in h.recent_prices("u", ["a2 milk", "paneer", "eggs"])
    }
    assert prices == {("a2 milk", "costco"): 7.0, ("paneer", "costco"): 5.0}
    remember_explicit(store, "u", "paneer", "Amul paneer only", "planner chat")
    learned = infer_preferences(store, h, "u")
    assert [x["item"] for x in learned] == ["a2 milk"]  # 3 purchases → inferred; paneer stays explicit
    prefs = preferences(store, "u")
    assert prefs["paneer"]["kind"] == "explicit" and prefs["a2 milk"]["usual_chain"] == "costco"
    assert hints_for(store, "u", ["paneer", "eggs"]) == {
        "paneer": {"preference": "Amul paneer only", "kind": "explicit"}
    }
    assert hints_for(store, "u", ["a2 milk"])["a2 milk"]["kind"] == "inferred"
    assert preferences(store, "someone-else") == {}


def _brand(key="safeway") -> Brand:
    chain = next((c for c in CHAINS if c.chain_id == key), Chain(chain_id=key, name=key))
    store = Store(store_id=f"s-{key}", chain_id=key, name=key, lat=47.61, lon=-122.2)
    return Brand(key, chain.name, chain, (store,), 0.5)


def test_receipt_prices_fill_gaps_but_never_beat_todays_price():
    brands = [_brand("safeway"), _brand("costco")]
    live = [
        {
            "brand_key": "safeway",
            "prices": [
                {
                    "item": "paneer",
                    "product_name": "P",
                    "price": 6.0,
                    "per": "each",
                    "source_kind": "store_website",
                    "source_url": "u",
                }
            ],
        }
    ]
    rp = [
        {
            "item": "paneer",
            "chain_id": "costco",
            "product_name": "KS PANEER",
            "price": 5.0,
            "per": "each",
            "purchased_at": "2026-11-28",
            "receipt_id": "r1",
        },
        {
            "item": "paneer",
            "chain_id": "safeway",
            "product_name": "old",
            "price": 1.0,
            "per": "each",
            "purchased_at": "2026-10-01",
            "receipt_id": "r2",
        },
    ]
    view = build_view(brands, live, ["paneer"], receipt_prices=rp)
    assert sorted(view.item_products["paneer"]) == ["paneer@costco", "paneer@safeway"]
    by_store = {o.store_id: (o.price, o.source.value) for o in view.context.prices}
    assert by_store == {"s-safeway": (6.0, "website"), "s-costco": (5.0, "receipt")}


def test_explicit_preference_filters_every_source_including_receipts():
    """'Only Amul paneer': a Kirkland receipt or non-Amul web row can't fill the gap; inferred only ranks."""
    brands = [_brand("safeway"), _brand("costco")]
    row = {"item": "paneer", "per": "each", "source_kind": "store_website", "source_url": "u"}
    live = [
        {
            "brand_key": "safeway",
            "prices": [
                {**row, "product_name": "Amul Malai Paneer 200 g", "price": 4.0},
                {**row, "product_name": "Sach Paneer 8 oz", "price": 3.0},
            ],
        }
    ]
    rp = [
        {
            "item": "paneer",
            "chain_id": "costco",
            "product_name": "KS PANEER",
            "price": 5.0,
            "per": "each",
            "purchased_at": "2026-11-28",
            "receipt_id": "r1",
        }
    ]
    explicit = {"paneer": {"preference": "only Amul paneer", "kind": "explicit"}}
    view = build_view(brands, live, ["paneer"], receipt_prices=rp, hints=explicit)
    assert [(o.store_id, o.price) for o in view.context.prices] == [("s-safeway", 4.0)]
    inferred = {"paneer": {"preference": "Amul paneer", "kind": "inferred"}}
    view = build_view(brands, live, ["paneer"], receipt_prices=rp, hints=inferred)
    assert {o.store_id for o in view.context.prices} == {"s-safeway", "s-costco"}


def test_fault_tolerance_retry_stale_fallback_breaker_and_anomaly(tmp_path, monkeypatch):
    monkeypatch.setattr(mk, "BACKOFF_S", 0)
    cache = PriceCache(tmp_path / "m.sqlite", ttl_s=0)  # everything expires immediately → always re-scan
    key = mk.price_key(mk.nearest_store(_brand(), (47.6, -122.2)))  # prices are cached per target store
    cache.put(
        "safeway",
        "milk",
        {
            "item": "milk",
            "product_name": "Milk",
            "price": 4.0,
            "per": "each",
            "source_kind": "store_website",
            "source_url": "u",
        },
        key,
    )
    calls = {"n": 0}

    def flaky(brand, items, area, search, extract, hints, retries=1, **where):
        calls["n"] += 1
        return BrandScan(brand.key, error="TimeoutError")

    monkeypatch.setattr(mk, "scout_brand_web", flaky)
    graph = build_market_graph(
        {"safeway": _brand()}, "Bellevue", (47.6, -122.2), object(), object(), None, cache
    )
    out = graph.invoke({"brand_keys": ["safeway"], "items": ["milk"], "scans": []})
    [row] = out["scans"][0]["prices"]
    assert row["stale"] and row["price"] == 4.0  # last known price, labelled stale
    for _ in range(2):
        graph.invoke({"brand_keys": ["safeway"], "items": ["milk"], "scans": []})
    assert cache.circuit_open("safeway") and calls["n"] == 3
    graph.invoke({"brand_keys": ["safeway"], "items": ["milk"], "scans": []})
    assert calls["n"] == 3  # breaker open: the failing store is skipped, not hammered

    cache.put("safeway", "eggs", {"item": "eggs", "price": 3.0, "per": "each"})
    cache.put("safeway", "eggs", {"item": "eggs", "price": 9.0, "per": "each"})
    assert "was $3.00" in json.loads(json.dumps(cache.get_stale("safeway", "eggs")))["anomaly"]


def test_retry_recovers_from_one_transient_failure(monkeypatch):
    monkeypatch.setattr(mk, "BACKOFF_S", 0)
    results = iter([BrandScan("safeway", error="503"), BrandScan("safeway", prices=[{"item": "milk"}])])
    monkeypatch.setattr(mk, "_scout_once", lambda *a, **k: next(results))
    scan = mk.scout_brand_web(_brand(), ["milk"], "Bellevue", object(), object())
    assert scan.error is None and scan.prices == [{"item": "milk"}]


def test_hints_match_exactly_or_when_the_list_item_names_the_learned_item():
    store = InMemoryStore()
    remember_explicit(store, "u", "organic a2 milk", "Kirkland Organic A2 4 ct", "receipts")
    remember_explicit(store, "u", "a2 milk", "Simple Truth a2", "chat")
    remember_explicit(store, "u", "almond milk", "Silk unsweetened almond milk", "chat")
    remember_explicit(store, "u", "rice flour", "Swad rice flour", "chat")
    remember_explicit(store, "u", "tomato", "Roma", "chat")
    got = hints_for(store, "u", ["organic a2 milk", "a2 milk", "milk", "rice", "eggs", "tomatoes"])
    assert {k: v["preference"] for k, v in got.items()} == {
        "organic a2 milk": "Kirkland Organic A2 4 ct",  # exact beats the shorter "a2 milk"
        "a2 milk": "Simple Truth a2",
        "tomatoes": "Roma",  # plural on the list, singular learned
    }  # "milk" never takes the almond-milk preference, "rice" never takes rice flour's
    lone = InMemoryStore()
    remember_explicit(lone, "u", "a2 milk", "Simple Truth a2", "chat")
    assert hints_for(lone, "u", ["organic a2 milk"])["organic a2 milk"]["preference"] == "Simple Truth a2"
    remember_explicit(lone, "u", "rice", "Basmati", "chat")
    assert "rice flour" not in hints_for(lone, "u", ["rice flour"])  # a different product, not a kind of rice


class _Kroger:
    """Fake Kroger client; SYNTHETIC prices. `fail_on` raises for one item, like a mid-scan 429."""

    def __init__(self, prices, fail_on=None):
        self.prices, self.fail_on = prices, fail_on

    def locations_near_point(self, *a, **k):
        return [{"locationId": "L1"}]

    def search_products(self, item, loc, limit=10):
        if item == self.fail_on:
            raise RuntimeError("429")
        return [
            {
                "productId": "p",
                "description": f"Kroger {item}",
                "items": [{"price": {"regular": self.prices[item]}, "size": "1 ct"}],
            }
        ]


def test_partial_failure_adds_stale_rows_only_for_items_without_a_fresh_price(tmp_path, monkeypatch):
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(mk.time, "time", lambda: clock["t"])
    cache = PriceCache(tmp_path / "m.sqlite", ttl_s=60)
    brands = {"qfc": _brand("qfc")}
    items = ["milk", "eggs"]
    g = build_market_graph(
        brands, "x", (47.6, -122.2), None, None, _Kroger({"milk": 5.0, "eggs": 4.0}), cache
    )
    g.invoke({"brand_keys": ["qfc"], "items": items, "scans": []})
    clock["t"] += 3 * 86400  # cache expired; today Kroger fails half-way through
    g = build_market_graph(
        brands, "x", (47.6, -122.2), None, None, _Kroger({"milk": 3.0, "eggs": 4.0}, fail_on="eggs"), cache
    )
    out = g.invoke({"brand_keys": ["qfc"], "items": items, "scans": []})
    rows = sorted((r["item"], r["price"], bool(r.get("stale"))) for r in out["scans"][0]["prices"])
    assert rows == [("eggs", 4.0, True), ("milk", 3.0, False)]  # no stale $5 milk next to today's $3
    stale = next(r for r in out["scans"][0]["prices"] if r.get("stale"))
    fresh = next(r for r in out["scans"][0]["prices"] if not r.get("stale"))
    assert datetime.fromisoformat(stale["observed_at"]).timestamp() == 1_000_000.0  # when it was seen
    assert datetime.fromisoformat(fresh["observed_at"]).timestamp() == clock["t"]
    view = build_view([brands["qfc"]], out["scans"], items, now=datetime(2030, 1, 1, tzinfo=UTC))
    at = {o.product_id: o.captured_at.timestamp() for o in view.context.prices}
    assert at == {"eggs@qfc": 1_000_000.0, "milk@qfc": clock["t"]}  # real capture times, not `now`


def test_view_drops_stale_rows_when_a_fresh_one_exists_and_dates_receipts():
    row = {"item": "milk", "product_name": "Milk", "per": "each", "source_kind": "store_website"}
    scans = [
        {
            "brand_key": "safeway",
            "prices": [
                {
                    **row,
                    "price": 5.0,
                    "source_url": "old",
                    "stale": True,
                    "observed_at": "2026-11-01T00:00:00+00:00",
                },
                {**row, "price": 3.0, "source_url": "new", "observed_at": "2026-12-02T00:00:00+00:00"},
            ],
        }
    ]
    rp = [
        {
            "item": "eggs",
            "chain_id": "costco",
            "product_name": "KS EGGS",
            "price": 5.0,
            "per": "each",
            "purchased_at": "2026-11-28T14:44:00",
            "receipt_id": "r1",
        }
    ]
    view = build_view([_brand("safeway"), _brand("costco")], scans, ["milk", "eggs"], receipt_prices=rp)
    milk = [o for o in view.context.prices if o.product_id == "milk@safeway"]
    assert [o.price for o in milk] == [3.0] and "stale" not in view.product_names["milk@safeway"]
    [eggs] = [o for o in view.context.prices if o.product_id == "eggs@costco"]
    assert eggs.captured_at == datetime(2026, 11, 28, 14, 44, tzinfo=UTC)


def test_delivery_app_prices_are_labelled_as_such():
    row = {
        "item": "milk",
        "product_name": "Milk",
        "price": 4.0,
        "per": "each",
        "source_kind": "delivery_app",
        "source_url": "https://instacart.example/x",
    }
    view = build_view([_brand("safeway")], [{"brand_key": "safeway", "prices": [row]}], ["milk"])
    [obs] = view.context.prices
    assert obs.source.value == "delivery_app" and obs.online_only


def test_receipt_text_is_tidied_and_barcodes_are_not_mistaken_for_cards():
    from cartroute.agents.receipts import _clean

    assert _clean("ORG  BANANAS\n 2.19   lb") == "ORG BANANAS 2.19 lb"
    assert _clean("PANEER 8901262150019 5.99") == "PANEER 8901262150019 5.99"  # 13-digit EAN kept
    assert "[redacted]" in _clean("VISA 4111111111111111")  # 16 digits
    assert "[redacted]" in _clean("CARD 4111 1111 1111 1")  # 13 digits written with separators
    assert "[redacted]" in _clean("AMEX 3782 822463 10005")


def test_receipt_id_is_a_content_hash():
    from cartroute.agents.receipts import receipt_id

    assert receipt_id(b"abc") == receipt_id(b"abc") != receipt_id(b"abd")
    assert len(receipt_id(b"abc")) == 64


def test_broader_explicit_preference_only_ranks_a_narrower_item():
    store = InMemoryStore()
    remember_explicit(store, "u", "milk", "Darigold whole milk", "chat")
    hints = hints_for(store, "u", ["milk", "almond milk"])
    assert hints["milk"]["kind"] == "explicit"
    assert hints["almond milk"]["kind"] == "inferred"  # ranks, never filters out almond milk


def test_ie_plurals_singularise_to_the_ie_form():
    from cartroute.agents.market import relevant
    from cartroute.data.world import singular

    assert [singular(w) for w in ("cookies", "brownies", "berries", "apples")] == [
        "cookie",
        "brownie",
        "berry",
        "apple",
    ]
    assert relevant("Oreo Chocolate Sandwich Cookies", "cookie")
