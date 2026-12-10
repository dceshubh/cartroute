"""Deterministic store discovery via OpenStreetMap (Overpass API) with an on-disk cache.

Privacy: the origin coordinates are sent to the Overpass endpoint. Callers decide which origin
to use; results are cached so repeated plans do not re-send the location.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from cartroute.domain.models import Chain, Store
from cartroute.solver.travel import haversine_miles

OVERPASS_ENDPOINTS: tuple[str, ...] = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)
SHOP_TAGS = ("supermarket", "wholesale", "grocery", "greengrocer", "department_store")
# Target is usually tagged shop=department_store in OSM. Department stores are kept only when they
# map to a known grocery-selling chain, so other department stores never enter the store pool.
CHAIN_ONLY_SHOP_TAGS = frozenset({"department_store"})
METERS_PER_MILE = 1609.344


@dataclass(frozen=True)
class DiscoveredStore:
    osm_ref: str  # e.g. "node/123"
    name: str
    brand: str | None
    lat: float
    lon: float
    shop: str
    address: str | None
    chain_id: str | None  # None = not a known chain
    website: str | None = None  # OSM website / contact:website / brand:website tag


def overpass_query(lat: float, lon: float, radius_miles: float) -> str:
    r = int(radius_miles * METERS_PER_MILE)
    shop = "|".join(SHOP_TAGS)
    return f'[out:json][timeout:60];(nwr["shop"~"^({shop})$"](around:{r},{lat},{lon}););out center tags;'


def map_chain(name: str, brand: str | None, chains: Iterable[Chain]) -> str | None:
    """Match brand first, then name, against each chain's `name_patterns` (case-insensitive substrings).

    A chain's `exclude_patterns` veto a match (e.g. "business center" for Costco Business Center).
    """
    chains = list(chains)
    for text in (brand, name):
        if not text:
            continue
        t = text.lower()
        for c in chains:
            if any(p in t for p in c.name_patterns) and not any(x in t for x in c.exclude_patterns):
                return c.chain_id
    return None


def parse_overpass(payload: dict[str, Any], chains: Sequence[Chain]) -> list[DiscoveredStore]:
    out: list[DiscoveredStore] = []
    for el in payload.get("elements", []):
        tags = el.get("tags", {})
        name = tags.get("name")
        if not name:
            continue
        if el.get("type") == "node":  # ways and relations carry a computed "center"
            lat, lon = el.get("lat"), el.get("lon")
        else:
            center = el.get("center") or {}
            lat, lon = center.get("lat"), center.get("lon")
        if lat is None or lon is None:
            continue
        addr = (
            " ".join(
                x for x in [tags.get("addr:housenumber"), tags.get("addr:street"), tags.get("addr:city")] if x
            )
            or None
        )
        brand = tags.get("brand")
        chain_id = map_chain(name, brand, chains)
        if tags.get("shop") in CHAIN_ONLY_SHOP_TAGS and chain_id is None:
            continue
        out.append(
            DiscoveredStore(
                osm_ref=f"{el['type']}/{el['id']}",
                name=name,
                brand=brand,
                lat=float(lat),
                lon=float(lon),
                shop=tags.get("shop", ""),
                address=addr,
                chain_id=chain_id,
                website=tags.get("website") or tags.get("contact:website") or tags.get("brand:website"),
            )
        )
    return sorted(out, key=lambda d: d.osm_ref)


def to_stores(found: Iterable[DiscoveredStore]) -> list[Store]:
    """Known-chain results become Stores; unknown stores are left for the (stretch) discovery agent."""
    return [
        Store(
            store_id=f"osm-{d.osm_ref.replace('/', '-')}",
            chain_id=d.chain_id,
            name=d.name,
            lat=d.lat,
            lon=d.lon,
            address=d.address,
            source=f"osm:{d.osm_ref}",
        )
        for d in found
        if d.chain_id is not None
    ]


class OverpassError(RuntimeError):
    pass


@dataclass
class OsmDiscovery:
    """Overpass queries with endpoint fallback and an atomic, expiring on-disk cache of raw responses.

    The cache stores the raw payload keyed by the exact query text, so changing the query (e.g. adding a
    shop tag) never serves stale results, and chain mapping is re-applied on every read.
    """

    chains: Sequence[Chain]
    cache_dir: Path
    endpoints: tuple[str, ...] = OVERPASS_ENDPOINTS
    timeout_s: float = 90.0  # public Overpass servers can take 30-60 s under load
    cache_ttl_s: float = 7 * 24 * 3600  # store lists change slowly

    def _cache_path(self, query: str) -> Path:
        return self.cache_dir / f"osm_{hashlib.sha256(query.encode()).hexdigest()[:16]}.json"

    def discover(
        self, lat: float, lon: float, radius_miles: float, use_cache: bool = True
    ) -> list[DiscoveredStore]:
        query = overpass_query(lat, lon, radius_miles)
        path = self._cache_path(query)
        payload = None
        if use_cache and path.exists() and time.time() - path.stat().st_mtime < self.cache_ttl_s:
            try:
                payload = json.loads(path.read_text())
            except ValueError:
                payload = None  # corrupt cache entry: refetch
        if payload is None:
            try:
                payload = self._fetch(query)
            except OverpassError:
                if not path.exists():
                    raise
                payload = json.loads(path.read_text())  # all servers down: an expired list beats none
                return self._within(parse_overpass(payload, self.chains), lat, lon, radius_miles)
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload))
            os.replace(tmp, path)  # atomic: a crash never leaves a half-written cache file
        return self._within(parse_overpass(payload, self.chains), lat, lon, radius_miles)

    @staticmethod
    def _within(
        found: list[DiscoveredStore], lat: float, lon: float, radius_miles: float
    ) -> list[DiscoveredStore]:
        # Overpass "around" already filters by radius; re-check with our own distance for safety.
        return [d for d in found if haversine_miles((lat, lon), (d.lat, d.lon)) <= radius_miles + 1e-6]

    def _fetch(self, query: str) -> dict[str, Any]:
        errors = []
        for url in self.endpoints:
            try:
                resp = httpx.post(
                    url,
                    data={"data": query},
                    timeout=self.timeout_s,
                    headers={"User-Agent": "cartroute/0.1 (personal grocery planner)"},
                )
                if resp.status_code != 200:
                    errors.append(f"{url}: HTTP {resp.status_code}")
                    continue
                payload = resp.json()
                if payload.get("remark"):  # runtime errors arrive as HTTP 200 with partial elements
                    errors.append(f"{url}: incomplete result ({str(payload['remark'])[:80]})")
                    continue
                return payload
            except httpx.HTTPError as e:
                errors.append(f"{url}: {type(e).__name__}")
            except ValueError:
                errors.append(f"{url}: invalid JSON")
        raise OverpassError("all Overpass endpoints failed: " + "; ".join(errors))
