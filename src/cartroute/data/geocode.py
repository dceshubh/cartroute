"""Turn a ZIP code or address into coordinates with OpenStreetMap Nominatim.

Privacy: the query (the user's ZIP/address) is sent to nominatim.openstreetmap.org. Only the resulting
coordinates and label are stored. Nominatim's usage policy asks for a descriptive User-Agent and at most
one request per second; results are cached in memory for the process lifetime.
"""

from __future__ import annotations

import re
from functools import lru_cache

import httpx

NOMINATIM = "https://nominatim.openstreetmap.org/search"
_ZIP = re.compile(r"^\d{5}(?:-\d{4})?$")


@lru_cache(maxsize=256)
def geocode(query: str) -> tuple[float, float, str] | None:
    """(lat, lon, display label) for a US ZIP or address, or None if not found / service unavailable."""
    query = query.strip()
    if not query:
        return None
    params: dict[str, str | int] = {"format": "json", "limit": 1, "countrycodes": "us"}
    if _ZIP.match(query):
        params["postalcode"] = query[:5]
    else:
        params["q"] = query
    try:
        resp = httpx.get(
            NOMINATIM,
            params=params,
            timeout=15.0,
            headers={"User-Agent": "cartroute/0.1 (personal grocery planner; local app)"},
        )
        resp.raise_for_status()
        hits = resp.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not hits:
        return None
    hit = hits[0]
    label = ", ".join(hit.get("display_name", query).split(", ")[:3])
    return float(hit["lat"]), float(hit["lon"]), label
