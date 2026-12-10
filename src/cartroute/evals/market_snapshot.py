"""Recorded live-market snapshots, and the planning problem built from one (shared by E1 and E2).

A snapshot is one live scan of the market (OSM discovery → parallel web-search price agents → validation)
for a few shopping lists, frozen to JSON so experiments can replay identical prices, stores and distances.

    evals/datasets/real/market_snapshots/<snapshot_id>.json
        prices are REAL (each row: cited source_url, captured_at); the lists are SYNTHETIC (labelled)

The planning problem uses the nearest store of each brand, the real card set from the card-research gold
file (issuer-published rates), Costco + Prime memberships, and the solver's default stop and mile costs.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

from cartroute.agents.market import Brand, build_market_graph, build_view, group_brands
from cartroute.domain.models import (
    Card,
    CardNetwork,
    Chain,
    ItemRequest,
    PlanRequest,
    RewardRule,
    Store,
)
from cartroute.evals.card_research import GOLD as CARD_GOLD
from cartroute.evals.harness import DatasetRef
from cartroute.solver.context import ShoppingContext
from cartroute.solver.travel import haversine_miles

REPO = Path(__file__).resolve().parents[3]
LISTS = REPO / "evals" / "datasets" / "synthetic" / "e1_e2_shopping_lists.yaml"
SNAPSHOT_DIR = REPO / "evals" / "datasets" / "real" / "market_snapshots"
HOME = (47.6101, -122.2015)  # downtown Bellevue, WA
AREA = "Bellevue, WA"
MEMBERSHIPS = frozenset({"costco", "prime"})


# --- lists ---------------------------------------------------------------------------------------------


def load_lists(path: Path = LISTS) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text())
    if data.get("synthetic") is not True:
        raise ValueError(f"{path}: experiment lists must declare synthetic: true")
    return data


# --- snapshot I/O --------------------------------------------------------------------------------------


@dataclass
class Snapshot:
    snapshot_id: str
    captured_at: datetime
    home: tuple[float, float]
    area: str
    radius_miles: float
    brands: list[Brand]
    lists: dict[str, list[str]]  # list_id → items
    scans: dict[str, list[dict[str, Any]]]  # list_id → BrandScan dicts
    raw: dict[str, Any]


def brand_to_json(b: Brand) -> dict[str, Any]:
    return {
        "key": b.key,
        "name": b.name,
        "distance_mi": round(b.distance_mi, 4),
        "chain": b.chain.model_dump(mode="json"),
        "stores": [s.model_dump(mode="json") for s in b.stores],
    }


def brand_from_json(d: dict[str, Any]) -> Brand:
    return Brand(
        key=d["key"],
        name=d["name"],
        chain=Chain.model_validate(d["chain"]),
        stores=tuple(Store.model_validate(s) for s in d["stores"]),
        distance_mi=float(d["distance_mi"]),
    )


def load_snapshot(path: Path) -> Snapshot:
    raw = json.loads(path.read_text())
    if raw.get("prices_synthetic") is not False:
        raise ValueError(f"{path}: a market snapshot must hold real prices (prices_synthetic: false)")
    return Snapshot(
        snapshot_id=raw["snapshot_id"],
        captured_at=datetime.fromisoformat(raw["captured_at"]),
        home=(raw["home"][0], raw["home"][1]),
        area=raw["area"],
        radius_miles=raw["radius_miles"],
        brands=[brand_from_json(b) for b in raw["brands"]],
        lists={x["list_id"]: list(x["items"]) for x in raw["lists"]},
        scans=raw["scans"],
        raw=raw,
    )


def latest_snapshot(directory: Path = SNAPSHOT_DIR) -> Path:
    found = sorted(directory.glob("*.json"))
    if not found:
        raise FileNotFoundError(f"no market snapshot in {directory}; run `cartroute record-market` first")
    return found[-1]


def record_snapshot(
    discovery: Any,
    chains: dict[str, Chain],
    search_llm: Any,
    extract_llm: Any,
    models: dict[str, str],
    out_dir: Path = SNAPSHOT_DIR,
    lists_path: Path = LISTS,
    home: tuple[float, float] = HOME,
    area: str = AREA,
    radius_miles: float = 5.0,
    max_brands: int = 10,
) -> Path:
    """Run a live market scan (no price cache) for every experiment list and freeze it to JSON."""
    lists = load_lists(lists_path)
    found = discovery.discover(home[0], home[1], radius_miles)
    brands = group_brands(found, chains, home, max_brands)
    graph = build_market_graph(
        {b.key: b for b in brands}, area, home, search_llm, extract_llm, None, None, source_order=False
    )
    scans: dict[str, list[dict[str, Any]]] = {}
    started = datetime.now(UTC)
    for lst in lists["lists"]:
        t = time.perf_counter()
        out = graph.invoke(
            {"brand_keys": [b.key for b in brands], "items": list(lst["items"]), "scans": []},
            {"max_concurrency": max(1, len(brands))},
        )
        at = datetime.now(UTC).isoformat()
        rows = []
        for s in out.get("scans", []):
            s = dict(s)
            s["prices"] = [{**r, "captured_at": at} for r in s["prices"]]
            s["captured_at"] = at
            rows.append(s)
        scans[lst["list_id"]] = sorted(rows, key=lambda s: s["brand_key"])
        print(
            f"  {lst['list_id']}: {sum(len(s['prices']) for s in rows)} prices "
            f"in {time.perf_counter() - t:.0f}s"
        )
    snapshot_id = f"bellevue_{started.strftime('%Y-%m-%dT%H%MZ')}"
    doc = {
        "snapshot_id": snapshot_id,
        "prices_synthetic": False,
        "lists_synthetic": True,
        "note": (
            "Prices are REAL: recorded live from pages cited by OpenAI hosted web search, validated by "
            "cartroute.agents.market.validate_prices (cited URL, listed item, plausible price). "
            "The lists are SYNTHETIC (invented, see lists_dataset). Store locations are from OpenStreetMap."
        ),
        "captured_at": started.isoformat(),
        "home": list(home),
        "area": area,
        "radius_miles": radius_miles,
        "max_brands": max_brands,
        "models": models,
        "price_source": "web search price agents (one per brand, LangGraph Send), no cache, no Kroger API",
        "store_source": "OpenStreetMap Overpass (cartroute.data.discovery.OsmDiscovery)",
        "lists_dataset": lists["dataset_id"],
        "lists": [{"list_id": x["list_id"], "items": x["items"], "synthetic": True} for x in lists["lists"]],
        "brands": [brand_to_json(b) for b in brands],
        "scans": scans,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{snapshot_id}.json"
    path.write_text(json.dumps(doc, indent=1, default=str) + "\n")
    return path


# --- real card set ---------------------------------------------------------------------------------------


def gold_card_set(chains: dict[str, Chain]) -> tuple[tuple[Card, ...], tuple[RewardRule, ...]]:
    """The 4 real cards of the card-research gold file and their in-store grocery rates as RewardRules.

    Every card earns 1x as its base rate (issuer pages); chain-specific rates come from the gold `expected`
    table (Prime Visa 5% at Whole Foods with Prime, Apple Card 2% where Apple Pay is confirmed, Costco card 2%
    at Costco). `null` entries mean the card isn't accepted, which chains.yaml already encodes.
    """
    gold = yaml.safe_load(CARD_GOLD.read_text())
    cards = tuple(
        Card(card_id=c["card_id"], name=c["name"], network=CardNetwork(c["network"])) for c in gold["cards"]
    )
    rules: list[RewardRule] = []
    for c in cards:
        src = "; ".join(gold["sources"].get(c.card_id, [])) or gold["dataset_id"]
        rules.append(
            RewardRule(
                rule_id=f"{c.card_id}-base", card_id=c.card_id, points_per_dollar=1, is_base=True, source=src
            )
        )
        for chain_id, x in gold["expected"][c.card_id].items():
            if x is None or x == 1 or chain_id not in chains:
                continue
            rules.append(
                RewardRule(
                    rule_id=f"{c.card_id}-{chain_id}",
                    card_id=c.card_id,
                    chain_id=chain_id,
                    points_per_dollar=x,
                    requires_membership="prime" if c.card_id == "amazon-prime-visa" else None,
                    source=src,
                )
            )
    return cards, tuple(rules)


# --- the planning problem --------------------------------------------------------------------------------


@dataclass
class Problem:
    list_id: str
    items: list[str]  # full list
    priced_items: list[str]  # items with a price at ≥ 1 brand (the rest can't be planned by anyone)
    req: PlanRequest | None  # None when nothing on the list is priced anywhere
    ctx: ShoppingContext
    labels: dict[str, str]  # item_id → item name


def nearest_store_brands(brands: list[Brand], home: tuple[float, float]) -> list[Brand]:
    """Each brand reduced to its nearest store, so a plan is a choice among ≤ 10 concrete stores."""
    out = []
    for b in brands:
        s = min(b.stores, key=lambda s: (haversine_miles(home, (s.lat, s.lon)), s.store_id))
        out.append(Brand(b.key, b.name, b.chain, (s,), b.distance_mi))
    return out


def build_problem(
    list_id: str,
    items: list[str],
    brands: list[Brand],
    scans: list[dict[str, Any]],
    home: tuple[float, float],
    radius_miles: float,
    plan_date: date,
    captured_at: datetime,
    max_stops: int = 3,
) -> Problem:
    near = nearest_store_brands(brands, home)
    view = build_view(near, scans, items, now=captured_at)
    chains = {b.key: b.chain for b in near}
    cards, rules = gold_card_set(chains)
    ctx = replace(view.context, cards=cards, reward_rules=rules, memberships=MEMBERSHIPS)
    priced = [i for i in items if view.item_products.get(i)]
    reqs = tuple(
        ItemRequest(
            item_id=f"i{n}",
            label=i,
            acceptable_product_ids=tuple(view.item_products[i]),
            quantity=1,
            bulk_ok=True,
        )
        for n, i in enumerate(priced)
    )
    req = (
        PlanRequest(
            items=reqs,
            home_lat=home[0],
            home_lon=home[1],
            plan_date=plan_date,
            radius_miles=radius_miles,
            max_stops=max_stops,
        )
        if reqs
        else None
    )
    return Problem(list_id, items, priced, req, ctx, {r.item_id: r.label for r in reqs})


def problems_from_snapshot(snap: Snapshot, stops: tuple[int, ...] = (2, 3)) -> list[Problem]:
    """One planning problem per (list, max_stops); lists with nothing priced anywhere are left out."""
    out = []
    for list_id, items in snap.lists.items():
        for k in stops:
            p = build_problem(
                list_id,
                items,
                snap.brands,
                snap.scans[list_id],
                snap.home,
                snap.radius_miles,
                snap.captured_at.date(),
                snap.captured_at,
                max_stops=k,
            )
            if p.req is not None:
                out.append(p)
    return out


def snapshot_datasets(snap: Snapshot, snapshot_path: Path) -> list[DatasetRef]:
    """Dataset refs for a snapshot run: real prices and cards, SYNTHETIC lists (so the run is synthetic)."""
    return [
        DatasetRef(snap.snapshot_id, False, f"real prices: {snapshot_path.name} (live web, cited, dated)"),
        DatasetRef(
            snap.raw.get("lists_dataset", "snapshot lists"),
            True,
            "SYNTHETIC lists (invented, hand-written); scenario only",
        ),
        DatasetRef("card_rates_gold_2026-11-30", False, "issuer-published card rates (not human-verified)"),
    ]
