"""MCP gateway: the only way the app's agents reach tools in deploy mode.

For every request it:
1. identifies the caller from its bearer token (app, scheduler) → 401-style refusal otherwise;
2. connects only to allow-listed upstream MCP servers (config: CARTROUTE_MCP_UPSTREAMS);
3. exposes a tool only if its definition matches the pinned fingerprint in config/mcp_tool_pins.json
   (a changed description or schema = possible rug pull → the tool disappears and an alarm line is audited);
4. checks the caller's tool allow-list;
5. rate-limits per caller + user (the app forwards a hashed user tag, never the user id);
6. refuses arguments that contain a payment-card number;
7. mints a 60-second, single-use signed token for that caller, user, tool and these exact arguments,
   which the tool server verifies;
8. writes an audit line (caller, user tag, tool, decision, latency) — never the arguments.
"""

from __future__ import annotations

import fnmatch
import json
import os
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import mcp_types as types
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from cartroute.gateways import tokens
from cartroute.gateways.identity import ANONYMOUS, USER_HEADER
from cartroute.gateways.mcp_common import error_result, header, http_app, tool_fingerprint
from cartroute.gateways.policy import AuditLog, Caller, RateLimiter, find_card_number, identify

PINS_FILE = Path(__file__).resolve().parents[3] / "config" / "mcp_tool_pins.json"
UPSTREAM_CACHE_S = 60.0

# Connect to an upstream MCP server, adding these headers to its HTTP requests.
Connector = Callable[[dict[str, str]], AbstractAsyncContextManager[Client]]


@dataclass
class GatewayPolicy:
    callers: dict[str, tuple[Caller, tuple[str, ...]]]  # caller name → (caller, allowed tool patterns)
    pins: dict[str, str]  # tool name → fingerprint
    signing_key: bytes
    per_user_per_minute: int = 60
    audit: AuditLog = field(default_factory=lambda: AuditLog(None))

    def allowed(self, caller: str, tool: str) -> bool:
        patterns = self.callers.get(caller, (None, ()))[1]
        return any(fnmatch.fnmatchcase(tool, p) for p in patterns)


class McpGateway:
    def __init__(self, policy: GatewayPolicy, upstreams: dict[str, Connector], clock: Any = time.monotonic):
        self.policy, self.upstreams, self.clock = policy, upstreams, clock
        self.limiter = RateLimiter(policy.per_user_per_minute)
        self._catalog: dict[str, tuple[str, types.Tool]] = {}  # tool → (upstream, definition)
        self._catalog_at = -1e9
        self.rejected: dict[str, str] = {}  # tool → why it is hidden (unpinned / changed / duplicate)

    # -- catalog -------------------------------------------------------------------------------------------
    async def catalog(self) -> dict[str, tuple[str, types.Tool]]:
        if self.clock() - self._catalog_at < UPSTREAM_CACHE_S and self._catalog:
            return self._catalog
        catalog: dict[str, tuple[str, types.Tool]] = {}
        rejected: dict[str, str] = {}
        for name, connect in self.upstreams.items():
            async with connect({}) as client:
                listed = await client.list_tools()
            for tool in listed.tools:
                pin = self.policy.pins.get(tool.name)
                fp = tool_fingerprint(tool)
                if tool.name in catalog:
                    rejected[tool.name] = f"duplicate name (also on {catalog[tool.name][0]})"
                elif pin is None:
                    rejected[tool.name] = "not pinned"
                elif pin != fp:
                    rejected[tool.name] = "definition changed since it was pinned"
                else:
                    catalog[tool.name] = (name, tool)
        for tool, why in rejected.items():
            if self.rejected.get(tool) != why:
                self.policy.audit.write(event="tool_rejected", tool=tool, reason=why)
        self._catalog, self.rejected, self._catalog_at = catalog, rejected, self.clock()
        return catalog

    # -- MCP handlers --------------------------------------------------------------------------------------
    def _caller(self, ctx: Any) -> Caller | None:
        callers = [c for c, _ in self.policy.callers.values()]
        return identify(callers, header(ctx, "authorization"))

    async def on_list(self, ctx: Any, params: Any) -> types.ListToolsResult:
        caller = self._caller(ctx)
        if caller is None:
            return types.ListToolsResult(tools=[])
        tools = [t for _, t in (await self.catalog()).values() if self.policy.allowed(caller.name, t.name)]
        return types.ListToolsResult(tools=tools)

    async def on_call(self, ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        t0 = time.perf_counter()
        tool, args = params.name, params.arguments or {}
        user = (header(ctx, USER_HEADER) or ANONYMOUS)[:32]
        caller = self._caller(ctx)

        def refuse(reason: str) -> types.CallToolResult:
            self.policy.audit.write(
                event="tool_call",
                caller=caller.name if caller else None,
                user=user,
                tool=tool,
                decision="refused",
                reason=reason,
                ms=round((time.perf_counter() - t0) * 1000),
            )
            return error_result(f"refused by MCP gateway: {reason}")

        if caller is None:
            return refuse("unknown caller")
        catalog = await self.catalog()
        if tool not in catalog:
            return refuse(self.rejected.get(tool, "no such tool"))
        if not self.policy.allowed(caller.name, tool):
            return refuse(f"{caller.name} may not use {tool}")
        if not self.limiter.allow(f"{caller.name}:{user}"):
            return refuse("rate limit")
        if find_card_number(args):
            return refuse("arguments contain a payment card number")

        upstream, _ = catalog[tool]
        token = tokens.mint(self.policy.signing_key, caller.name, user, tool, args)
        try:
            async with self.upstreams[upstream]({tokens.TOKEN_HEADER: token}) as client:
                result = await client.call_tool(tool, args)
        except Exception as e:  # upstream down: report, never crash the gateway
            self.policy.audit.write(
                event="tool_call",
                caller=caller.name,
                user=user,
                tool=tool,
                decision="upstream_error",
                reason=type(e).__name__,
                ms=round((time.perf_counter() - t0) * 1000),
            )
            return error_result(f"tool server unavailable ({type(e).__name__})")
        self.policy.audit.write(
            event="tool_call",
            caller=caller.name,
            user=user,
            tool=tool,
            decision="error" if result.is_error else "ok",
            ms=round((time.perf_counter() - t0) * 1000),
        )
        return result

    def app(self) -> Any:
        return http_app(
            "cartroute-mcp-gateway",
            self.on_list,
            self.on_call,
            health=lambda: {"hidden_tools": dict(self.rejected)},
        )


# -- wiring ---------------------------------------------------------------------------------------------
def http_connector(url: str, timeout_s: float = 120.0) -> Connector:
    def connect(headers: dict[str, str]) -> AbstractAsyncContextManager[Client]:
        return _HttpClient(url, headers, timeout_s)

    return connect


class _HttpClient:
    """`async with` → an MCP Client over streamable HTTP with extra headers; closes both on exit."""

    def __init__(self, url: str, headers: dict[str, str], timeout_s: float) -> None:
        self.url, self.headers, self.timeout_s = url, headers, timeout_s

    async def __aenter__(self) -> Client:
        self._http = httpx2.AsyncClient(headers=self.headers, timeout=self.timeout_s)
        self._client = Client(streamable_http_client(self.url, http_client=self._http))
        try:
            return await self._client.__aenter__()
        except BaseException:
            await self._http.aclose()
            raise

    async def __aexit__(self, *exc: Any) -> None:
        try:
            await self._client.__aexit__(*exc)
        finally:
            await self._http.aclose()


def load_pins(path: Path = PINS_FILE) -> dict[str, str]:
    data = json.loads(path.read_text())
    return {name: entry["fingerprint"] for name, entry in data["tools"].items()}


def policy_from_env(env: dict[str, str] | None = None) -> GatewayPolicy:
    """Callers, allow-lists and limits from the environment (secrets never live in config files):
    CARTROUTE_MCP_TOKEN_APP / CARTROUTE_MCP_TOKEN_SCHEDULER, CARTROUTE_MCP_SIGNING_KEY,
    CARTROUTE_MCP_RATE_PER_MIN (default 60), CARTROUTE_MCP_AUDIT (path)."""
    env = dict(os.environ if env is None else env)
    callers: dict[str, tuple[Caller, tuple[str, ...]]] = {}
    allow = {
        "app": ("geocode", "discover_stores", "kroger_*"),
        "scheduler": ("discover_stores", "kroger_*"),  # background jobs never geocode user input
    }
    for name, patterns in allow.items():
        token = env.get(f"CARTROUTE_MCP_TOKEN_{name.upper()}", "").strip()
        if token:
            callers[name] = (Caller(name, token), patterns)
    audit = env.get("CARTROUTE_MCP_AUDIT", "").strip()
    return GatewayPolicy(
        callers=callers,
        pins=load_pins(),
        signing_key=env.get("CARTROUTE_MCP_SIGNING_KEY", "").encode(),
        per_user_per_minute=int(env.get("CARTROUTE_MCP_RATE_PER_MIN", "60")),
        audit=AuditLog(Path(audit) if audit else None),
    )


def serve(host: str = "0.0.0.0", port: int = 8810) -> None:  # pragma: no cover - process entry point
    import uvicorn

    policy = policy_from_env()
    if not policy.callers or not policy.signing_key:
        raise SystemExit("set CARTROUTE_MCP_TOKEN_APP (and/or _SCHEDULER) and CARTROUTE_MCP_SIGNING_KEY")
    upstreams = {
        name: http_connector(url)
        for name, url in (
            item.split("=", 1)
            for item in os.environ.get("CARTROUTE_MCP_UPSTREAMS", "").split(",")
            if "=" in item
        )
    }
    if not upstreams:
        raise SystemExit("set CARTROUTE_MCP_UPSTREAMS, e.g. cartroute-tools=http://mcp-tools:8811/mcp")
    uvicorn.run(McpGateway(policy, upstreams).app(), host=host, port=port, log_level="info")
