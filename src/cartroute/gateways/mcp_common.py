"""Pieces shared by the MCP tool server, the MCP gateway and the app-side client."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

import mcp_types as types
from mcp.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

MCP_PATH = "/mcp"


def tool_fingerprint(tool: types.Tool) -> str:
    """Hash of what the model is told about a tool (name, description, input schema). A changed description is
    how a "rug pull" re-instructs an agent, so the gateway refuses tools whose fingerprint is not pinned."""
    spec = {"name": tool.name, "description": tool.description or "", "input_schema": tool.input_schema}
    return hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)], is_error=True)


def result_value(result: types.CallToolResult) -> Any:
    """The `result` field our tools return (wrapped so lists stay one JSON block). Raises on tool errors."""
    texts = [c.text for c in result.content if isinstance(c, types.TextContent)]
    if result.is_error:
        raise ToolCallError(texts[0] if texts else "tool failed")
    if result.structured_content and "result" in result.structured_content:
        return result.structured_content["result"]
    if not texts:
        return None
    payload = json.loads(texts[0])
    return payload.get("result") if isinstance(payload, dict) else payload


class ToolCallError(RuntimeError):
    pass


def http_app(
    name: str,
    on_list: Callable[[Any, Any], Awaitable[types.ListToolsResult]],
    on_call: Callable[[Any, types.CallToolRequestParams], Awaitable[types.CallToolResult]],
    health: Callable[[], dict[str, Any]] | None = None,
) -> Starlette:
    """A stateless streamable-HTTP MCP server at /mcp plus GET /healthz.

    DNS-rebinding protection is off because these servers listen only on the private container network and
    every call is authenticated (bearer token at the gateway, signed tool token at the tool server).
    """
    server = Server(name, on_list_tools=on_list, on_call_tool=on_call)

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "service": name, **(health() if health else {})})

    return server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        custom_starlette_routes=[Route("/healthz", healthz)],
    )


def header(ctx: Any, name: str) -> str | None:
    request = getattr(ctx, "request", None)
    return request.headers.get(name) if request is not None else None
