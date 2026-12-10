"""CLI for the deploy-mode platform: serve the gateways and the tool server, pin tool definitions, and check
that a running stack is wired correctly."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any


class _NoKroger:
    """Stand-in client so pinning registers the Kroger tools without keys or network."""


def pinned_definitions() -> dict[str, Any]:
    """Fingerprints of every tool the tool server can expose (Kroger tools included)."""
    import anyio
    from mcp import Client

    from cartroute.gateways.mcp_common import tool_fingerprint
    from cartroute.gateways.tools_server import SERVER_NAME, build_tools

    tools = build_tools([], Path("."), kroger_factory=_NoKroger, geocoder=lambda q: None, discovery=object())

    async def listed() -> Any:
        async with Client(tools) as c:
            return (await c.list_tools()).tools

    return {
        t.name: {"server": SERVER_NAME, "fingerprint": tool_fingerprint(t), "description": t.description}
        for t in anyio.run(listed)
    }


def cmd_mcp_pin(args: argparse.Namespace) -> int:
    from cartroute.gateways.mcp_gateway import PINS_FILE

    path = Path(args.out) if args.out else PINS_FILE
    current = pinned_definitions()
    if args.check:
        pinned = json.loads(path.read_text())["tools"] if path.exists() else {}
        drift = sorted(
            n
            for n in set(current) | set(pinned)
            if current.get(n, {}).get("fingerprint") != pinned.get(n, {}).get("fingerprint")
        )
        if drift:
            print(
                f"tool definitions differ from {path.name}: {', '.join(drift)}; "
                "review the change, then re-pin with `cartroute mcp-pin`"
            )
            return 1
        print(f"{len(current)} tool definitions match their pins")
        return 0
    path.write_text(json.dumps({"pinned_on": date.today().isoformat(), "tools": current}, indent=2) + "\n")
    print(f"pinned {len(current)} tools → {path}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:  # pragma: no cover - long-running servers
    from cartroute.gateways import llm_gateway, mcp_gateway, tools_server

    serve = {
        "mcp-tools": tools_server.serve,
        "mcp-gateway": mcp_gateway.serve,
        "llm-gateway": llm_gateway.serve,
    }
    serve[args.service](port=args.port) if args.port else serve[args.service]()
    return 0


def cmd_platform_check(args: argparse.Namespace) -> int:
    """From inside the app container: are both gateways reachable, and is every pinned tool exposed?"""
    import httpx

    from cartroute.config import load_settings
    from cartroute.gateways.backends import tool_client
    from cartroute.gateways.mcp_gateway import load_pins

    s = load_settings()
    if s.deploy_mode != "aws":
        print("deploy mode is local: no gateways to check (set CARTROUTE_DEPLOY_MODE=aws)")
        return 0
    ok = True
    health = (s.openai_base_url or "").rstrip("/").removesuffix("/v1") + "/healthz"
    try:
        body = httpx.get(health, timeout=10).json()
        print(f"LLM gateway  ok   models={','.join(body['models'])} spent_today=${body['spent_today_usd']}")
    except (httpx.HTTPError, ValueError, KeyError) as e:
        ok = False
        print(f"LLM gateway  FAIL {health}: {type(e).__name__}")
    try:
        exposed = set(tool_client(s).tools())
        expected = set(load_pins()) - ({"geocode"} if args.caller == "scheduler" else set())
        missing = sorted(expected - exposed)
        status = "ok  " if not missing else "WARN"
        print(
            f"MCP gateway  {status} tools={','.join(sorted(exposed))}"
            + (f" missing={missing}" if missing else "")
        )
        if not exposed:
            ok = False
    except Exception as e:
        ok = False
        print(f"MCP gateway  FAIL {s.mcp_gateway_url}: {type(e).__name__}: {e}")
    return 0 if ok else 1


def register(sub: Any) -> None:
    sp = sub.add_parser("serve", help="run a platform service: mcp-tools | mcp-gateway | llm-gateway")
    sp.add_argument("service", choices=["mcp-tools", "mcp-gateway", "llm-gateway"])
    sp.add_argument("--host", default=None, help="default 0.0.0.0 (container); 127.0.0.1 for a local stack")
    sp.add_argument("--port", type=int, default=None)
    sp.set_defaults(fn=cmd_serve)

    sp = sub.add_parser("mcp-pin", help="pin the MCP tool definitions the gateway may expose (--check: CI)")
    sp.add_argument("--check", action="store_true", help="exit 1 if any tool definition differs from its pin")
    sp.add_argument("--out", default=None)
    sp.set_defaults(fn=cmd_mcp_pin)

    sp = sub.add_parser("platform-check", help="aws mode: check the LLM and MCP gateways from this container")
    sp.add_argument("--caller", default="app", choices=["app", "scheduler"])
    sp.set_defaults(fn=cmd_platform_check)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(0)
