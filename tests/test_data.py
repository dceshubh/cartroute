import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from cartroute.data.discovery import OsmDiscovery, map_chain, overpass_query, parse_overpass, to_stores
from cartroute.data.providers import (
    ExtractedReceipt,
    KrogerClient,
    KrogerProvider,
    ReceiptLine,
    ReceiptPriceProvider,
    SnapshotProvider,
    kroger_store_from_location,
    load_receipts,
)
from cartroute.data.world import (
    DEFAULT_CHAINS,
    ShoppingList,
    load_chains,
    load_world,
    normalize,
    resolve_list,
)
from cartroute.domain.models import PriceSource, Product, Unit
from conftest import DEMO_WORLD, product, store

# --- world loading & resolution -------------------------------------------------------------


def test_demo_world_loads_and_is_flagged_synthetic():
    w = load_world(DEMO_WORLD)
    assert w.synthetic
    assert {"costco", "walmart", "qfc"} <= set(w.chains)
    assert all(p.source is PriceSource.SYNTHETIC for p in w.prices)
    assert w.profile.default_store_id in w.stores


def test_resolve_list_reports_unresolved():
    w = load_world(DEMO_WORLD)
    lst = next(x for x in w.lists if x.list_id == "indian-pantry")
    res = resolve_list(lst, w.products)
    assert res.unresolved == ("cardamom",)
    assert {i.label for i in res.items} == {"paneer", "basmati rice", "spinach", "milk"}


def test_resolve_by_explicit_product_ids_and_unknown_id_errors():
    prods = {"x": product("x")}
    ok = ShoppingList(
        list_id="l", source="t", captured_at="2026-11-29", items=[{"label": "a", "product_ids": ["x"]}]
    )
    assert resolve_list(ok, prods).items[0].acceptable_product_ids == ("x",)
    bad = ShoppingList(
        list_id="l", source="t", captured_at="2026-11-29", items=[{"label": "a", "product_ids": ["y"]}]
    )
    with pytest.raises(ValueError, match="unknown product"):
        resolve_list(bad, prods)


def test_normalize():
    assert normalize("  Dave's   Killer-Bread! ") == "dave s killer bread"


def test_world_rejects_price_for_unknown_store(tmp_path):
    for name in ["stores.yaml", "products.jsonl", "profile.yaml", "cards.yaml"]:
        (tmp_path / name).write_text((DEMO_WORLD / name).read_text())
    (tmp_path / "prices").mkdir()
    row = {
        "product_id": "bananas-lb",
        "store_id": "nope",
        "price": 1.0,
        "source": "synthetic",
        "captured_at": "2026-11-29T00:00:00Z",
    }
    (tmp_path / "prices" / "x.jsonl").write_text(json.dumps(row) + "\n")
    with pytest.raises(ValueError, match="unknown store"):
        load_world(tmp_path)


# --- providers -----------------------------------------------------------------------------------


def test_snapshot_provider_filters():
    w = load_world(DEMO_WORLD)
    prov = SnapshotProvider(w.prices)
    rows = prov.get_prices([w.products["paneer-14oz"]], [w.stores["demo-costco"]])
    assert len(rows) == 1 and rows[0].pack_qty == 2


def test_receipt_provider_uses_per_pack_price_and_skips_unmatched():
    r = ExtractedReceipt(
        receipt_id="r1",
        store_id="s1",
        purchased_at=datetime(2026, 11, 20, tzinfo=UTC),
        source="test",
        lines=[
            ReceiptLine(raw_text="KS EGGS 24CT", product_id="eggs", packs=2, pack_qty=2, line_total=13.98),
            ReceiptLine(raw_text="MYSTERY", line_total=3.0),
        ],
    )
    obs = ReceiptPriceProvider([r]).get_prices([product("eggs")], [store("s1", "g", 0, 0)])
    assert len(obs) == 1
    assert obs[0].price == pytest.approx(6.99) and obs[0].pack_qty == 2
    assert obs[0].source is PriceSource.RECEIPT and obs[0].source_ref == "r1#L1"


def test_load_receipts_roundtrip(tmp_path):
    payload = {
        "receipt_id": "r",
        "store_id": "s",
        "purchased_at": "2026-11-20T10:00:00Z",
        "source": "photo",
        "lines": [{"raw_text": "X", "product_id": "p", "line_total": 2.5}],
    }
    (tmp_path / "r.json").write_text(json.dumps(payload))
    assert load_receipts(tmp_path)[0].lines[0].line_total == 2.5


@respx.mock
def test_kroger_provider_parses_regular_and_promo():
    respx.post("https://api.kroger.com/v1/connect/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 1800})
    )
    route = respx.get("https://api.kroger.com/v1/products/0001").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "productId": "0001",
                    "items": [{"size": "1 gal", "price": {"regular": 4.29, "promo": 3.99}}],
                }
            },
        )
    )
    prod = Product(
        product_id="milk",
        name="m",
        category="milk",
        size=1,
        unit=Unit.GALLON,
        external_ids={"kroger": "0001"},
    )
    st = store("qfc1", "g", 0, 0).model_copy(update={"external_ids": {"kroger": "70100"}})
    rows = KrogerProvider(KrogerClient("id", "secret")).get_prices([prod], [st])
    assert route.calls.last.request.url.params["filter.locationId"] == "70100"
    assert route.calls.last.request.headers["Authorization"] == "Bearer tok"
    assert rows[0].price == 4.29 and rows[0].promo_price == 3.99 and rows[0].source is PriceSource.KROGER_API


@respx.mock
def test_kroger_no_price_at_location_yields_no_row_and_promo_zero_ignored():
    respx.post("https://api.kroger.com/v1/connect/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 1800})
    )
    respx.get("https://api.kroger.com/v1/products/0002").mock(
        return_value=httpx.Response(
            200, json={"data": {"productId": "0002", "items": [{"price": {"regular": 2.0, "promo": 0}}]}}
        )
    )
    respx.get("https://api.kroger.com/v1/products/0003").mock(
        return_value=httpx.Response(200, json={"data": {"productId": "0003", "items": [{"size": "1 ct"}]}})
    )
    st = store("qfc1", "g", 0, 0).model_copy(update={"external_ids": {"kroger": "70100"}})
    prods = [
        Product(product_id=p, name=p, category="c", size=1, unit=Unit.EACH, external_ids={"kroger": k})
        for p, k in [("a", "0002"), ("b", "0003")]
    ]
    rows = KrogerProvider(KrogerClient("id", "secret")).get_prices(prods, [st])
    assert len(rows) == 1 and rows[0].promo_price is None


@respx.mock
def test_kroger_token_failure_raises():
    respx.post("https://api.kroger.com/v1/connect/oauth2/token").mock(return_value=httpx.Response(401))
    from cartroute.data.providers import KrogerError

    with pytest.raises(KrogerError):
        KrogerClient("id", "bad").locations_near_zip("98004")


def test_kroger_location_to_store():
    loc = {
        "locationId": "70100123",
        "chain": "QFC",
        "name": "QFC Bellevue",
        "address": {"addressLine1": "1 Main St", "city": "Bellevue", "state": "WA", "zipCode": "98004"},
        "geolocation": {"latitude": 47.61, "longitude": -122.2},
    }
    s = kroger_store_from_location(loc, "qfc")
    assert s.store_id == "kroger-70100123" and s.external_id("kroger") == "70100123"


# --- discovery -------------------------------------------------------------------------------------

OVERPASS_FIXTURE = {
    "elements": [  # synthetic payload in Overpass JSON shape
        {
            "type": "node",
            "id": 1,
            "lat": 47.61,
            "lon": -122.20,
            "tags": {"shop": "supermarket", "name": "QFC", "brand": "QFC"},
        },
        {
            "type": "way",
            "id": 2,
            "center": {"lat": 47.60, "lon": -122.18},
            "tags": {"shop": "wholesale", "name": "Costco Wholesale", "addr:street": "NE 4th"},
        },
        {
            "type": "node",
            "id": 3,
            "lat": 47.62,
            "lon": -122.19,
            "tags": {"shop": "supermarket", "name": "Apna Bazar"},
        },
        {
            "type": "node",
            "id": 4,
            "lat": 47.62,
            "lon": -122.19,
            "tags": {"shop": "supermarket"},
        },  # no name → dropped
    ]
}


def test_parse_overpass_maps_known_chains():
    chains = list(load_chains(DEFAULT_CHAINS).values())
    found = parse_overpass(OVERPASS_FIXTURE, chains)
    assert [(d.osm_ref, d.chain_id) for d in found] == [
        ("node/1", "qfc"),
        ("node/3", None),
        ("way/2", "costco"),
    ]
    assert [s.chain_id for s in to_stores(found)] == ["qfc", "costco"]


def test_map_chain_prefers_brand():
    chains = list(load_chains(DEFAULT_CHAINS).values())
    assert map_chain("Some Store", "Walmart", chains) == "walmart"
    assert map_chain("Fred Meyer Bellevue", None, chains) == "fred_meyer"
    assert map_chain("Corner Market", None, chains) is None


def test_overpass_query_radius_in_meters():
    assert "around:8046,47.6,-122.2" in overpass_query(47.6, -122.2, 5)


@respx.mock
def test_discovery_uses_cache_and_falls_back_to_second_endpoint(tmp_path):
    chains = list(load_chains(DEFAULT_CHAINS).values())
    a = respx.post("https://a.example/api").mock(return_value=httpx.Response(504))
    b = respx.post("https://b.example/api").mock(return_value=httpx.Response(200, json=OVERPASS_FIXTURE))
    disc = OsmDiscovery(chains, tmp_path, endpoints=("https://a.example/api", "https://b.example/api"))
    first = disc.discover(47.615, -122.201, 5)
    second = disc.discover(47.615, -122.201, 5)
    assert a.call_count == 1 and b.call_count == 1  # second call served from cache
    assert [d.osm_ref for d in first] == [d.osm_ref for d in second]


RECORDED = DEMO_WORLD.parents[1] / "tests" / "fixtures" / "recorded"


def test_parse_recorded_overpass_response_bellevue():
    """Real OSM response (2026-11-29, current query): chain stores mapped, other department stores dropped."""
    payload = json.loads((RECORDED / "overpass_bellevue_downtown_5mi_2026-11-29.json").read_text())
    assert "remark" not in payload and len(payload["elements"]) == 61
    chains = list(load_chains(DEFAULT_CHAINS).values())
    found = parse_overpass(payload, chains)
    counts: dict = {}
    for d in found:
        counts[d.chain_id] = counts.get(d.chain_id, 0) + 1
    assert counts == {
        None: 33,
        "india_metro": 1,  # India Metro Hypermarket, 156th Ave NE
        "mayuri": 1,  # Mayuri International Foods
        "qfc": 7,
        "safeway": 6,
        "target": 2,
        "trader_joes": 2,
        "walmart": 1,
        "fred_meyer": 1,
        "whole_foods": 1,
        "costco": 1,
    }
    assert all(d.shop != "department_store" for d in found if d.chain_id is None)
    assert all(d.chain_id is None for d in found if "pcc" in d.name.lower())


def test_department_store_kept_only_when_it_is_a_known_chain():
    chains = list(load_chains(DEFAULT_CHAINS).values())
    payload = {
        "elements": [
            {
                "type": "node",
                "id": 10,
                "lat": 47.6,
                "lon": -122.2,
                "tags": {"shop": "department_store", "name": "Target", "brand": "Target"},
            },
            {
                "type": "node",
                "id": 11,
                "lat": 47.6,
                "lon": -122.2,
                "tags": {"shop": "department_store", "name": "Macy's"},
            },
        ]
    }
    assert [(d.name, d.chain_id) for d in parse_overpass(payload, chains)] == [("Target", "target")]


# --- regressions from the data-layer review ------------------------------------------------------


def _token_route():
    return respx.post("https://api.kroger.com/v1/connect/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 1800})
    )


def _kroger_world():
    st = store("qfc1", "g", 0, 0).model_copy(update={"external_ids": (("kroger", "70100"),)})
    prods = [
        Product(product_id=p, name=p, category="c", size=1, unit=Unit.EACH, external_ids={"kroger": k})
        for p, k in [("a", "0001"), ("b", "0404"), ("c", "0500")]
    ]
    return prods, st


@respx.mock
def test_kroger_one_failure_does_not_discard_other_prices(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    _token_route()
    ok = {"data": {"items": [{"price": {"regular": 2.0}}]}}
    respx.get("https://api.kroger.com/v1/products/0001").mock(return_value=httpx.Response(200, json=ok))
    respx.get("https://api.kroger.com/v1/products/0404").mock(return_value=httpx.Response(404))
    respx.get("https://api.kroger.com/v1/products/0500").mock(return_value=httpx.Response(500))
    prods, st = _kroger_world()
    rows = KrogerProvider(KrogerClient("id", "secret", max_retries=1)).get_prices(prods, [st])
    assert [r.product_id for r in rows] == ["a"]


@respx.mock
def test_kroger_retries_429_and_refreshes_token_on_401(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    tok = _token_route()
    route = respx.get("https://api.kroger.com/v1/locations").mock(
        side_effect=[
            httpx.Response(401),
            httpx.Response(429, headers={"Retry-After": "3"}),
            httpx.Response(200, json={"data": [{"locationId": "1"}]}),
        ]
    )
    with KrogerClient("id", "secret") as client:
        assert client.locations_near_zip("98004") == [{"locationId": "1"}]
    assert route.call_count == 3 and tok.call_count == 2 and sleeps == [3.0]


@respx.mock
def test_kroger_token_without_access_token_is_a_clean_error():
    from cartroute.data.providers import KrogerError

    respx.post("https://api.kroger.com/v1/connect/oauth2/token").mock(
        return_value=httpx.Response(200, json={})
    )
    with pytest.raises(KrogerError, match="access_token"):
        KrogerClient("id", "secret").locations_near_zip("98004")


def test_kroger_secrets_not_in_repr():
    c = KrogerClient("id", "very-secret")
    assert "very-secret" not in repr(c)
    c.close()


def test_kroger_skips_weight_sold_items():
    from cartroute.data.providers import _kroger_observation

    data = {"items": [{"soldBy": "WEIGHT", "price": {"regular": 1.99}}]}
    assert _kroger_observation(data, "p", "s", datetime(2026, 1, 1, tzinfo=UTC), "ref") is None


@respx.mock
def test_overpass_partial_result_is_not_cached(tmp_path):
    chains = list(load_chains(DEFAULT_CHAINS).values())
    partial = {"remark": "runtime error: Query timed out", "elements": OVERPASS_FIXTURE["elements"][:1]}
    respx.post("https://a.example/api").mock(return_value=httpx.Response(200, json=partial))
    respx.post("https://b.example/api").mock(return_value=httpx.Response(200, json=OVERPASS_FIXTURE))
    disc = OsmDiscovery(chains, tmp_path, endpoints=("https://a.example/api", "https://b.example/api"))
    assert len(disc.discover(47.615, -122.201, 5)) == 3  # fell through to the complete answer


@respx.mock
def test_overpass_corrupt_or_expired_cache_is_refetched(tmp_path):
    import os

    chains = list(load_chains(DEFAULT_CHAINS).values())
    route = respx.post("https://a.example/api").mock(return_value=httpx.Response(200, json=OVERPASS_FIXTURE))
    disc = OsmDiscovery(chains, tmp_path, endpoints=("https://a.example/api",))
    disc.discover(47.615, -122.201, 5)
    (cache,) = tmp_path.glob("osm_*.json")
    cache.write_text("{not json")
    disc.discover(47.615, -122.201, 5)
    assert route.call_count == 2
    old = cache.stat().st_mtime - 8 * 24 * 3600
    os.utime(cache, (old, old))
    disc.discover(47.615, -122.201, 5)
    assert route.call_count == 3 and not list(tmp_path.glob("*.tmp"))


def test_chain_patterns_are_case_insensitive_and_excludes_veto():
    from cartroute.domain.models import Chain

    costco = Chain(
        chain_id="costco", name="Costco", name_patterns=("COSTCO",), exclude_patterns=("Business Center",)
    )
    assert map_chain("Costco Wholesale", None, [costco]) == "costco"
    assert map_chain("Costco Business Center", None, [costco]) is None


def _copy_demo(tmp_path):
    import shutil

    dst = tmp_path / "w"
    shutil.copytree(DEMO_WORLD, dst)
    return dst


def test_duplicate_store_ids_fail_loudly(tmp_path):
    w = _copy_demo(tmp_path)
    text = (w / "stores.yaml").read_text()
    (w / "stores.yaml").write_text(text + text.split("stores:\n", 1)[1].splitlines(keepends=True)[0])
    with pytest.raises(ValueError, match="duplicate store_id 'demo-qfc'"):
        load_world(w)


def test_reward_rule_unknown_chain_and_row_context(tmp_path):
    w = _copy_demo(tmp_path)
    cards = (w / "cards.yaml").read_text().replace("chain_id: costco,", "chain_id: costcoo,")
    (w / "cards.yaml").write_text(cards)
    with pytest.raises(ValueError, match="unknown chain costcoo"):
        load_world(w)
    (w / "profile.yaml").write_text("home_lat: 47\nhome_lon: -122\nmax_stops: 0\n")
    with pytest.raises(ValueError, match="profile.yaml"):
        load_world(w)


def test_naive_receipt_time_becomes_utc_and_duplicate_receipts_rejected(tmp_path):
    payload = {
        "receipt_id": "r",
        "store_id": "s",
        "purchased_at": "2026-11-20T10:00:00",
        "source": "photo",
        "lines": [{"raw_text": "X", "product_id": "p", "packs": 3, "line_total": 5.0}],
    }
    (tmp_path / "a.json").write_text(json.dumps(payload))
    (r,) = load_receipts(tmp_path)
    assert r.purchased_at.tzinfo is not None
    obs = ReceiptPriceProvider([r]).observations()[0]
    assert obs.price == pytest.approx(5.0 / 3)  # not rounded to 1.67 per pack
    (tmp_path / "b.json").write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="duplicate receipt_id"):
        load_receipts(tmp_path)
