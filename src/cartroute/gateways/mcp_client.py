"""App-side MCP client (deploy mode): CartRoute's agents call tools through the MCP gateway with these
adapters, which keep the same interfaces as the direct clients used in local mode
(OsmDiscovery.discover, KrogerClient.*, geocode)."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

import anyio

from cartroute.gateways.identity import USER_HEADER, current_user_tag
from cartroute.gateways.mcp_common import ToolCallError, result_value
from cartroute.gateways.mcp_gateway import Connector, http_connector


class McpToolClient:
    """Synchronous facade: each call opens a short MCP session to the gateway (stateless HTTP), so it is safe
    from the many worker threads of the market fan-out."""

    def __init__(self, url: str, token: str, connector: Connector | None = None) -> None:
        self.url, self._token = url, token
        self._connect = connector or http_connector(url)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}", USER_HEADER: current_user_tag()}

    def call(self, tool: str, **arguments: Any) -> Any:
        headers = self._headers()  # read the acting user in the caller's thread, before switching loops

        async def go() -> Any:
            async with self._connect(headers) as client:
                return await client.call_tool(tool, arguments)

        # Parse after the session closes, so a tool error surfaces as ToolCallError, not an exception group.
        return result_value(anyio.run(go))

    def tools(self) -> list[str]:
        headers = self._headers()

        async def go() -> list[str]:
            async with self._connect(headers) as client:
                return [t.name for t in (await client.list_tools()).tools]

        return anyio.run(go)


class McpKrogerClient:
    """Kroger API through the gateway: the tool server holds the keys."""

    def __init__(self, tools: McpToolClient) -> None:
        self.tools = tools

    def __enter__(self) -> McpKrogerClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        pass  # sessions are per call

    def locations_near_point(
        self, lat: float, lon: float, radius_miles: int = 10, chain: str | None = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        return (
            self.tools.call(
                "kroger_locations", lat=lat, lon=lon, radius_miles=radius_miles, chain=chain, limit=limit
            )
            or []
        )

    def search_products(self, term: str, location_id: str, limit: int = 10) -> list[dict[str, Any]]:
        return (
            self.tools.call("kroger_search_products", term=term, location_id=location_id, limit=limit) or []
        )

    def product_at_location(self, kroger_product_id: str, location_id: str) -> dict[str, Any] | None:
        return self.tools.call("kroger_product", product_id=kroger_product_id, location_id=location_id)


class McpDiscovery:
    """OpenStreetMap store discovery through the gateway (the tool server keeps the Overpass cache)."""

    def __init__(self, tools: McpToolClient) -> None:
        self.tools = tools

    def discover(self, lat: float, lon: float, radius_miles: float, use_cache: bool = True) -> list[Any]:
        from cartroute.data.discovery import DiscoveredStore

        try:
            rows = self.tools.call("discover_stores", lat=lat, lon=lon, radius_miles=radius_miles) or []
        except ToolCallError as e:
            from cartroute.data.discovery import OverpassError

            raise OverpassError(str(e)) from e
        known = {f.name for f in dataclasses.fields(DiscoveredStore)}  # tolerate a newer tool server
        return [DiscoveredStore(**{k: v for k, v in row.items() if k in known}) for row in rows]


def mcp_geocoder(tools: McpToolClient) -> Callable[[str], tuple[float, float, str] | None]:
    def geocode(query: str) -> tuple[float, float, str] | None:
        try:
            hit = tools.call("geocode", query=query)
        except ToolCallError:
            return None
        return (float(hit["lat"]), float(hit["lon"]), str(hit["label"])) if hit else None

    return geocode
