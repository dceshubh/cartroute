"""Everything the solver needs besides the request, plus the price-selection policy."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from cartroute.domain.models import Card, Chain, Perk, PriceObservation, Product, RewardRule, Store
from cartroute.solver.travel import DistanceFn, haversine_miles, road_estimate


@dataclass(frozen=True)
class ShoppingContext:
    products: dict[str, Product]
    stores: dict[str, Store]
    chains: dict[str, Chain]
    prices: tuple[PriceObservation, ...]
    cards: tuple[Card, ...] = ()
    reward_rules: tuple[RewardRule, ...] = ()
    memberships: frozenset[str] = frozenset()
    perks: tuple[Perk, ...] = ()
    distance: DistanceFn = field(default_factory=road_estimate)  # travel cost between points (road estimate)
    radius_distance: DistanceFn = haversine_miles  # "within N miles" is straight-line, as users mean it

    def __post_init__(self) -> None:
        for s in self.stores.values():
            if s.chain_id not in self.chains:
                raise ValueError(f"store {s.store_id} references unknown chain {s.chain_id}")


def select_observations(
    prices: tuple[PriceObservation, ...],
) -> dict[tuple[str, str], list[PriceObservation]]:
    """Pick the observations the solver should trust, keyed by (product_id, store_id).

    Policy (ADR-008), applied per (product, store, pack size):
      1. In-store observations beat online-only ones (e.g. Costco.com prices lose to receipt prices).
      2. The newest observation wins; exact ties break on lower price, then source_ref, so the
         result never depends on input order.
    """
    grouped: dict[tuple[str, str, int], list[PriceObservation]] = defaultdict(list)
    for p in prices:
        grouped[(p.product_id, p.store_id, p.pack_qty)].append(p)

    selected: dict[tuple[str, str], list[PriceObservation]] = defaultdict(list)
    for (pid, sid, _), obs in sorted(grouped.items()):
        pool = [o for o in obs if not o.online_only] or obs
        best = max(pool, key=lambda o: (o.captured_at, -o.price, o.source_ref or ""))
        selected[(pid, sid)].append(best)
    return dict(selected)
