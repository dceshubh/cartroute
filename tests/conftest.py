"""Shared test builders. All data created here is SYNTHETIC (tests/fixtures policy in AGENTS.md)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from cartroute.domain.models import (
    Card,
    CardNetwork,
    Chain,
    ItemRequest,
    PlanRequest,
    PriceObservation,
    PriceSource,
    Product,
    Store,
    Unit,
)
from cartroute.solver.context import ShoppingContext

REPO = Path(__file__).resolve().parents[1]
DEMO_WORLD = REPO / "examples" / "demo_world"
T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
D0 = date(2026, 11, 29)
HOME = (47.6150, -122.2010)


def flat_distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Manhattan distance in 'miles' on raw coordinates: simple, deterministic, easy to reason about."""
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def product(pid: str, category: str = "misc") -> Product:
    return Product(product_id=pid, name=pid, category=category, size=1, unit=Unit.EACH)


def store(sid: str, chain: str, lat: float, lon: float) -> Store:
    return Store(store_id=sid, chain_id=chain, name=sid, lat=lat, lon=lon, source="synthetic")


def price(pid: str, sid: str, p: float, pack: int = 1, **kw) -> PriceObservation:
    kw.setdefault("captured_at", T0)
    return PriceObservation(
        product_id=pid, store_id=sid, pack_qty=pack, price=p, source=PriceSource.SYNTHETIC, **kw
    )


def item(iid: str, *pids: str, qty: int = 1, bulk_ok: bool = False) -> ItemRequest:
    return ItemRequest(
        item_id=iid, label=iid, acceptable_product_ids=pids or (iid,), quantity=qty, bulk_ok=bulk_ok
    )


def request(items, **kw) -> PlanRequest:
    kw.setdefault("home_lat", HOME[0])
    kw.setdefault("home_lon", HOME[1])
    kw.setdefault("plan_date", D0)
    kw.setdefault("radius_miles", 100.0)
    kw.setdefault("stop_penalty_usd", 0.0)
    kw.setdefault("mile_cost_usd", 0.0)
    return PlanRequest(items=tuple(items), **kw)


GROCERY = Chain(chain_id="g", name="G", category="grocery")
GROCERY2 = Chain(chain_id="h", name="H", category="grocery")
CLUB = Chain(
    chain_id="club",
    name="Club",
    category="warehouse_club",
    membership_required="club",
    accepted_credit_networks=(CardNetwork.VISA,),
)


def context(
    stores,
    prices,
    products=None,
    chains=(GROCERY, GROCERY2, CLUB),
    cards=(),
    rules=(),
    memberships=frozenset(),
    distance=flat_distance,
    perks=(),
) -> ShoppingContext:
    products = products or {p.product_id: product(p.product_id) for p in prices}
    return ShoppingContext(
        products=products,
        stores={s.store_id: s for s in stores},
        chains={c.chain_id: c for c in chains},
        prices=tuple(prices),
        cards=tuple(cards),
        reward_rules=tuple(rules),
        memberships=frozenset(memberships),
        distance=distance,
        radius_distance=distance,
        perks=tuple(perks),
    )


@pytest.fixture
def visa() -> Card:
    return Card(card_id="visa1", name="Visa", network=CardNetwork.VISA)


@pytest.fixture
def amex() -> Card:
    return Card(card_id="amex1", name="Amex", network=CardNetwork.AMEX)
