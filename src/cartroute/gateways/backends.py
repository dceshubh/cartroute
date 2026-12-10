"""Which implementation of each external dependency the app uses, by deploy mode.

local: direct clients (OpenAI with the app's key, Kroger with the app's keys, OSM, Nominatim)
aws:   OpenAI through the LLM gateway; Kroger / OSM / Nominatim as MCP tools through the MCP gateway
"""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
from typing import Any

from cartroute.config import Settings


def tool_client(settings: Settings) -> Any:
    from cartroute.gateways.mcp_client import McpToolClient

    return McpToolClient(settings.mcp_gateway_url or "", settings.mcp_gateway_token or "")


@lru_cache(maxsize=8)
def _gateway_tools(url: str, token: str) -> frozenset[str]:
    from cartroute.gateways.mcp_client import McpToolClient

    try:
        return frozenset(McpToolClient(url, token).tools())
    except Exception:
        return frozenset()  # gateway down at start-up: Kroger off, web agents still price QFC / Fred Meyer


def discovery(settings: Settings, chains: list[Any]) -> Any:
    if settings.deploy_mode == "aws":
        from cartroute.gateways.mcp_client import McpDiscovery

        return McpDiscovery(tool_client(settings))
    from cartroute.data.discovery import OsmDiscovery

    return OsmDiscovery(chains, settings.state_dir / "cache")


def kroger_factory(settings: Settings) -> Callable[[], Any] | None:
    if settings.deploy_mode == "aws":
        from cartroute.gateways.mcp_client import McpKrogerClient

        tools = _gateway_tools(settings.mcp_gateway_url or "", settings.mcp_gateway_token or "")
        if "kroger_search_products" not in tools:
            return None
        return lambda: McpKrogerClient(tool_client(settings))
    if not settings.kroger_configured:
        return None
    from cartroute.data.providers import KrogerClient

    return lambda: KrogerClient(settings.kroger_client_id or "", settings.kroger_client_secret or "")


def geocoder(settings: Settings) -> Callable[[str], tuple[float, float, str] | None]:
    if settings.deploy_mode == "aws":
        from cartroute.gateways.mcp_client import mcp_geocoder

        return mcp_geocoder(tool_client(settings))
    from cartroute.data.geocode import geocode

    return geocode
