"""Travel distance estimates and the shortest visiting order for a small set of stops."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from itertools import permutations

EARTH_RADIUS_MILES = 3958.7613
DEFAULT_ROAD_FACTOR = 1.3  # straight-line → typical road distance multiplier (urban estimate)

Point = tuple[float, float]
DistanceFn = Callable[[Point, Point], float]


def haversine_miles(a: Point, b: Point) -> float:
    """Great-circle distance in miles between two (lat, lon) points."""
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(h))


def road_estimate(road_factor: float = DEFAULT_ROAD_FACTOR) -> DistanceFn:
    """Distance function: haversine × a road factor. Cheap, offline, documented as an estimate."""

    def fn(a: Point, b: Point) -> float:
        return haversine_miles(a, b) * road_factor

    return fn


def best_round_trip(
    home: Point, stops: Sequence[tuple[str, Point]], dist: DistanceFn
) -> tuple[float, tuple[str, ...]]:
    """Exact shortest home → stops → home tour by brute force.

    Intended for ≤ 4 stops (≤ 24 orderings). Ties break on the lexicographic order of stop ids
    so results are deterministic.
    """
    if not stops:
        return 0.0, ()
    best: tuple[float, tuple[str, ...]] | None = None
    for order in permutations(stops):
        miles = dist(home, order[0][1])
        for (_, p), (_, q) in zip(order, order[1:], strict=False):
            miles += dist(p, q)
        miles += dist(order[-1][1], home)
        ids = tuple(s for s, _ in order)
        if best is None or miles < best[0] - 1e-12 or (abs(miles - best[0]) <= 1e-12 and ids < best[1]):
            best = (miles, ids)
    assert best is not None
    return best
