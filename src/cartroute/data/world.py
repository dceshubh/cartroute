"""Load the on-disk "world": chains, stores, catalog, prices, profile, cards, and shopping lists.

Layout (see data/README.md):

    config/chains.yaml             chain policies, shared by every world (override with chains_path)
    <world>/stores.yaml            stores with coordinates
    <world>/products.jsonl         catalog, one Product per line
    <world>/prices/*.jsonl         PriceObservation rows (any number of files)
    <world>/lists/*.yaml           shopping lists
    <private>/profile.yaml         home location, memberships, defaults     (git-ignored for real data)
    <private>/cards.yaml           card metadata + reward rules              (git-ignored for real data)
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cartroute.domain.models import (
    Card,
    Chain,
    ItemRequest,
    PlanRequest,
    PriceObservation,
    Product,
    RewardRule,
    Store,
)
from cartroute.solver.context import ShoppingContext

DEFAULT_CHAINS = Path(__file__).resolve().parents[3] / "config" / "chains.yaml"


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    home_lat: float
    home_lon: float
    memberships: tuple[str, ...] = ()
    default_store_id: str | None = None
    radius_miles: float = Field(default=10.0, gt=0)
    max_stops: int = Field(default=3, ge=1, le=4)
    stop_penalty_usd: float = Field(default=5.0, ge=0)
    mile_cost_usd: float = Field(default=0.67, ge=0)
    synthetic: bool = False


class ListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    product_ids: tuple[str, ...] = ()
    quantity: int = Field(default=1, ge=1)
    bulk_ok: bool = False


class ShoppingList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    list_id: str
    source: str = Field(min_length=1)
    captured_at: date
    synthetic: bool = False
    items: tuple[ListItem, ...] = Field(min_length=1)


@dataclass(frozen=True)
class World:
    products: dict[str, Product]
    stores: dict[str, Store]
    chains: dict[str, Chain]
    prices: tuple[PriceObservation, ...]
    profile: Profile
    cards: tuple[Card, ...]
    reward_rules: tuple[RewardRule, ...]
    lists: tuple[ShoppingList, ...]
    synthetic: bool

    def context(self) -> ShoppingContext:
        return ShoppingContext(
            products=self.products,
            stores=self.stores,
            chains=self.chains,
            prices=self.prices,
            cards=self.cards,
            reward_rules=self.reward_rules,
            memberships=frozenset(self.profile.memberships),
        )


# ---------------------------------------------------------------------------
# readers
# ---------------------------------------------------------------------------


class DataError(ValueError):
    """A data file is malformed or inconsistent. Message always names the file (and row)."""


def _yaml(path: Path) -> Any:
    if not path.exists():
        raise DataError(f"missing file: {path}")
    with path.open() as f:
        try:
            return yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            raise DataError(f"{path}: invalid YAML: {e}") from e


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise DataError(f"missing file: {path}")
    rows = []
    with path.open() as f:
        for n, line in enumerate(f, start=1):
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise DataError(f"{path}:{n}: invalid JSON: {e}") from e
    return rows


def _section(path: Path, key: str) -> list[Any]:
    data = _yaml(path)
    if not isinstance(data, dict):
        raise DataError(f"{path}: expected a mapping with a '{key}' list")
    rows = data.get(key) or []
    if not isinstance(rows, list):
        raise DataError(f"{path}: '{key}' must be a list")
    return rows


def _build[M: BaseModel](model: type[M], row: Any, where: str) -> M:
    if not isinstance(row, dict):
        raise DataError(f"{where}: expected a mapping, got {type(row).__name__}")
    try:
        return model(**row)
    except ValidationError as e:
        raise DataError(f"{where}: {e}") from e


def _unique[M: BaseModel](items: Iterable[M], key: str, where: Path) -> dict[str, M]:
    out: dict[str, M] = {}
    for it in items:
        k = getattr(it, key)
        if k in out:
            raise DataError(f"{where}: duplicate {key} {k!r}")
        out[k] = it
    return out


def load_chains(path: Path) -> dict[str, Chain]:
    return _unique(
        (_build(Chain, r, f"{path}[{i}]") for i, r in enumerate(_section(path, "chains"))), "chain_id", path
    )


def load_stores(path: Path) -> dict[str, Store]:
    return _unique(
        (_build(Store, r, f"{path}[{i}]") for i, r in enumerate(_section(path, "stores"))), "store_id", path
    )


def load_products(path: Path) -> dict[str, Product]:
    return _unique(
        (_build(Product, r, f"{path}:{i + 1}") for i, r in enumerate(_jsonl(path))), "product_id", path
    )


def load_prices(directory: Path) -> tuple[PriceObservation, ...]:
    rows: list[PriceObservation] = []
    for f in sorted(directory.glob("*.jsonl")):
        rows.extend(_build(PriceObservation, r, f"{f}:{i + 1}") for i, r in enumerate(_jsonl(f)))
    return tuple(rows)


def load_cards(path: Path) -> tuple[tuple[Card, ...], tuple[RewardRule, ...]]:
    cards = _unique(
        (_build(Card, r, f"{path} cards[{i}]") for i, r in enumerate(_section(path, "cards"))),
        "card_id",
        path,
    )
    rules = _unique(
        (
            _build(RewardRule, r, f"{path} reward_rules[{i}]")
            for i, r in enumerate(_section(path, "reward_rules"))
        ),
        "rule_id",
        path,
    )
    for r in rules.values():
        if r.card_id not in cards:
            raise DataError(f"{path}: reward rule {r.rule_id} references unknown card {r.card_id}")
    return tuple(cards.values()), tuple(rules.values())


def load_lists(directory: Path) -> tuple[ShoppingList, ...]:
    files = sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")])
    lists = _unique((_build(ShoppingList, _yaml(f), str(f)) for f in files), "list_id", directory)
    return tuple(lists.values())


def load_world(world_dir: Path, private_dir: Path | None = None, chains_path: Path | None = None) -> World:
    """Load a world. `private_dir` defaults to `world_dir` (the demo world keeps everything together)."""
    private_dir = private_dir or world_dir
    chains = load_chains(chains_path or DEFAULT_CHAINS)
    stores = load_stores(world_dir / "stores.yaml")
    products = load_products(world_dir / "products.jsonl")
    prices = load_prices(world_dir / "prices")
    profile = _build(Profile, _yaml(private_dir / "profile.yaml"), str(private_dir / "profile.yaml"))
    cards, rules = load_cards(private_dir / "cards.yaml")
    lists = load_lists(world_dir / "lists") if (world_dir / "lists").exists() else ()

    for p in prices:
        if p.product_id not in products:
            raise DataError(f"price row {p.source_ref or ''} references unknown product {p.product_id}")
        if p.store_id not in stores:
            raise DataError(f"price row {p.source_ref or ''} references unknown store {p.store_id}")
    for s in stores.values():
        if s.chain_id not in chains:
            raise DataError(f"store {s.store_id} references unknown chain {s.chain_id}")
    for r in rules:
        for c in (r.chain_id, *r.exclude_chains):
            if c is not None and c not in chains:
                raise DataError(f"reward rule {r.rule_id} references unknown chain {c}")
    for lst in lists:
        for n, line in enumerate(lst.items, start=1):
            unknown = [pid for pid in line.product_ids if pid not in products]
            if unknown:
                raise DataError(f"list {lst.list_id} line {n}: unknown product ids {unknown}")
    if profile.default_store_id and profile.default_store_id not in stores:
        raise DataError(f"profile default_store_id {profile.default_store_id} is not a known store")

    synthetic = (
        profile.synthetic
        or any(lst.synthetic for lst in lists)
        or any(p.source.value == "synthetic" for p in prices)
    )
    return World(products, stores, chains, prices, profile, cards, rules, lists, synthetic)


# ---------------------------------------------------------------------------
# deterministic item resolution (alias / exact match). LLM resolution arrives with the chat planner.
# ---------------------------------------------------------------------------

_NORM = re.compile(r"[^a-z0-9]+")


def normalize(text: str) -> str:
    return _NORM.sub(" ", text.lower()).strip()


_KEEP_S = ("ss", "us", "is")  # hummus, asparagus, swiss, grass: not plurals
_ES_PLURALS = ("oes", "xes", "ches", "shes", "sses", "zes")  # tomatoes, boxes, peaches, dishes


_IE_WORDS = ("cookies", "brownies", "veggies", "pies", "ties", "smoothies", "rotis", "calories")


def singular(word: str) -> str:
    """Grocery-word singular for matching: apples → apple, tomatoes → tomato, berries → berry.

    Deliberately simple (no dictionary): words ending in -ss/-us/-is and words of 3 letters or fewer are kept.
    """
    w = word.lower()
    if len(w) <= 3 or not w.endswith("s") or w.endswith(_KEEP_S):
        return w
    if w.endswith(_IE_WORDS):
        return w[:-1]  # cookies → cookie, brownies → brownie, veggies → veggie
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(_ES_PLURALS):
        return w[:-2]
    return w[:-1]


def alias_index(products: dict[str, Product]) -> dict[str, list[str]]:
    idx: dict[str, list[str]] = {}
    for p in products.values():
        for key in {normalize(p.product_id), normalize(p.name), *(normalize(a) for a in p.aliases)}:
            if key:
                idx.setdefault(key, []).append(p.product_id)
    return {k: sorted(set(v)) for k, v in idx.items()}


@dataclass(frozen=True)
class Resolution:
    items: tuple[ItemRequest, ...]
    unresolved: tuple[str, ...]


def resolve_list(lst: ShoppingList, products: dict[str, Product]) -> Resolution:
    """Map list lines to acceptable products: explicit product_ids, else exact alias/name match."""
    idx = alias_index(products)
    items: list[ItemRequest] = []
    unresolved: list[str] = []
    for n, line in enumerate(lst.items, start=1):
        if line.product_ids:
            unknown = [p for p in line.product_ids if p not in products]
            if unknown:
                raise ValueError(f"list {lst.list_id} line {n}: unknown product ids {unknown}")
            pids = line.product_ids
        else:
            pids = tuple(idx.get(normalize(line.label), ()))
        if not pids:
            unresolved.append(line.label)
            continue
        items.append(
            ItemRequest(
                item_id=f"{lst.list_id}#{n}",
                label=line.label,
                acceptable_product_ids=pids,
                quantity=line.quantity,
                bulk_ok=line.bulk_ok,
            )
        )
    return Resolution(tuple(items), tuple(unresolved))


def plan_request_for(
    world: World, items: tuple[ItemRequest, ...], plan_date: date | None = None, **overrides: Any
) -> PlanRequest:
    prof = world.profile
    fields: dict[str, Any] = dict(
        items=items,
        home_lat=prof.home_lat,
        home_lon=prof.home_lon,
        plan_date=plan_date or datetime.now().date(),
        radius_miles=prof.radius_miles,
        max_stops=prof.max_stops,
        stop_penalty_usd=prof.stop_penalty_usd,
        mile_cost_usd=prof.mile_cost_usd,
    )
    fields.update(overrides)
    return PlanRequest(**fields)
