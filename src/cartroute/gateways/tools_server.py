"""`cartroute-tools`: the MCP server that owns CartRoute's external data tools and their secrets.

Tools (inputs are bounded; every result is `{"result": ...}`):
    geocode(query)                                   → {lat, lon, label} | null      (OpenStreetMap Nominatim)
    discover_stores(lat, lon, radius_miles)          → [store]                        (OpenStreetMap Overpass)
    kroger_locations(lat, lon, radius_miles, chain)  → [Kroger location]             (Kroger API; if keys set)
    kroger_search_products(term, location_id, limit) → [Kroger product]
    kroger_product(product_id, location_id)          → Kroger product | null

In deploy mode only this container holds the Kroger keys and talks to these services. It accepts a call only
with a gateway-minted, single-use tool token for that exact tool and those exact arguments (see
tokens.py), so the MCP gateway's allow-list, pins,
rate limits and audit log cannot be bypassed by calling it directly.
"""

from __future__ import annotations

import dataclasses
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp import Client
from mcp.server.mcpserver import MCPServer

from cartroute.gateways import tokens
from cartroute.gateways.mcp_common import error_result, header, http_app

SERVER_NAME = "cartroute-tools"
KROGER_TOOLS = ("kroger_locations", "kroger_search_products", "kroger_product")
MAX_RADIUS_MILES = 25.0


def build_tools(
    chains: list[Any],
    cache_dir: Path,
    kroger_factory: Callable[[], Any] | None = None,
    geocoder: Callable[[str], tuple[float, float, str] | None] | None = None,
    discovery: Any | None = None,
) -> MCPServer:
    """The tool definitions. Kroger tools are registered only when a Kroger client can be made."""
    from cartroute.data.discovery import OsmDiscovery
    from cartroute.data.geocode import geocode as nominatim

    geo = geocoder or nominatim
    osm = discovery or OsmDiscovery(chains, cache_dir)
    mcp = MCPServer(SERVER_NAME, instructions="Grocery store discovery, geocoding and Kroger-family prices.")

    @mcp.tool()
    def geocode(query: str) -> dict[str, Any]:
        """Coordinates for a US ZIP code or street address (OpenStreetMap Nominatim); null if not found."""
        query = query.strip()[:200]
        hit = geo(query) if query else None
        return {"result": {"lat": hit[0], "lon": hit[1], "label": hit[2]} if hit else None}

    @mcp.tool()
    def discover_stores(lat: float, lon: float, radius_miles: float) -> dict[str, Any]:
        """Grocery stores within radius_miles of a point (OpenStreetMap), with their chain when known."""
        _check_point(lat, lon, radius_miles)
        return {"result": [dataclasses.asdict(s) for s in osm.discover(lat, lon, radius_miles)]}

    if kroger_factory is not None:
        client = kroger_factory()
        lock = threading.Lock()  # one client (shared OAuth token); calls are serialised

        @mcp.tool()
        def kroger_locations(
            lat: float, lon: float, radius_miles: float = 10, chain: str | None = None, limit: int = 10
        ) -> dict[str, Any]:
            """Kroger-family stores (QFC, Fred Meyer, ...) nearest a point, optionally of one chain."""
            _check_point(lat, lon, radius_miles)
            with lock:
                locs = client.locations_near_point(lat, lon, int(radius_miles), chain, max(1, min(limit, 50)))
            return {"result": locs}

        @mcp.tool()
        def kroger_search_products(term: str, location_id: str, limit: int = 10) -> dict[str, Any]:
            """Products matching a search term at one Kroger-family store, with that store's prices."""
            with lock:
                found = client.search_products(term.strip()[:100], location_id[:20], max(1, min(limit, 50)))
            return {"result": found}

        @mcp.tool()
        def kroger_product(product_id: str, location_id: str) -> dict[str, Any]:
            """One product's details and price at one Kroger-family store, or null if not sold there."""
            with lock:
                return {"result": client.product_at_location(product_id[:20], location_id[:20])}

    return mcp


def _check_point(lat: float, lon: float, radius_miles: float) -> None:
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("lat/lon out of range")
    if not (0 < radius_miles <= MAX_RADIUS_MILES):
        raise ValueError(f"radius_miles must be in (0, {MAX_RADIUS_MILES:g}]")


def guarded_app(tools: MCPServer, signing_key: bytes) -> Any:
    """Serve `tools` over HTTP, refusing every call without a valid, unused gateway token for that tool
    and those arguments."""
    replay = tokens.ReplayGuard()

    async def on_list(ctx: Any, params: Any) -> Any:
        async with Client(tools) as c:
            return await c.list_tools()

    async def on_call(ctx: Any, params: Any) -> Any:
        try:
            tokens.verify(
                signing_key,
                header(ctx, tokens.TOKEN_HEADER),
                params.name,
                params.arguments or {},
                replay=replay,
            )
        except tokens.TokenError as e:
            return error_result(f"refused: {e}")
        async with Client(tools) as c:
            return await c.call_tool(params.name, params.arguments or {})

    return http_app(SERVER_NAME, on_list, on_call)


def serve(host: str = "0.0.0.0", port: int = 8811) -> None:  # pragma: no cover - process entry point
    import uvicorn

    from cartroute.config import load_settings
    from cartroute.data.providers import KrogerClient
    from cartroute.data.world import DEFAULT_CHAINS, load_chains

    s = load_settings()
    key = os.environ.get("CARTROUTE_MCP_SIGNING_KEY", "").encode()
    if not key:
        raise SystemExit("CARTROUTE_MCP_SIGNING_KEY is required")
    kroger = (
        (lambda: KrogerClient(s.kroger_client_id or "", s.kroger_client_secret or ""))
        if s.kroger_configured
        else None
    )
    tools = build_tools(list(load_chains(DEFAULT_CHAINS).values()), s.state_dir / "cache", kroger)
    uvicorn.run(guarded_app(tools, key), host=host, port=port, log_level="info")
