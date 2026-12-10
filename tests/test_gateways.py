"""Deploy-mode platform (ADR-027): signed tool tokens, the card-number guardrail, the MCP tool server, the MCP
gateway (callers, allow-lists, pins, rate limits, audit), the LLM gateway (allow-list, budgets, metering,
retries) and the local/aws mode switch. Everything runs offline; one test serves the gateway and the tool
server over real HTTP sockets."""

from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest
from mcp import Client
from starlette.datastructures import Headers
from starlette.testclient import TestClient

from cartroute.config import ConfigError, load_settings
from cartroute.data.discovery import DiscoveredStore
from cartroute.gateways import backends, tokens
from cartroute.gateways.identity import USER_HEADER, acting_for, current_user_tag, user_tag
from cartroute.gateways.llm_gateway import LlmGateway, LlmPolicy, UsageLedger, meter
from cartroute.gateways.mcp_client import McpDiscovery, McpKrogerClient, McpToolClient, mcp_geocoder
from cartroute.gateways.mcp_common import ToolCallError, result_value, tool_fingerprint
from cartroute.gateways.mcp_gateway import GatewayPolicy, McpGateway, http_connector, load_pins
from cartroute.gateways.policy import AuditLog, Caller, RateLimiter, find_card_number, identify, luhn_ok
from cartroute.gateways.tools_server import build_tools, guarded_app

KEY = b"test-signing-key"
STORE = DiscoveredStore("node/1", "QFC", "QFC", 47.61, -122.2, "supermarket", "1 Main St", "qfc")


class FakeKroger:
    def locations_near_point(self, lat, lon, radius_miles=10, chain=None, limit=10):
        return [{"locationId": "70500808", "chain": chain or "QFC"}]

    def search_products(self, term, location_id, limit=10):
        return [{"productId": "1", "description": f"{term} at {location_id}"}]

    def product_at_location(self, product_id, location_id):
        return None


class FakeDiscovery:
    def discover(self, lat, lon, radius_miles):
        return [STORE]


def tools_server():
    return build_tools(
        [],
        Path("."),
        kroger_factory=FakeKroger,
        geocoder=lambda q: (47.61, -122.2, "98004, WA") if q else None,
        discovery=FakeDiscovery(),
    )


def ctx(**headers: str) -> Any:
    return SimpleNamespace(request=SimpleNamespace(headers=Headers(headers=headers)))


# -- tokens, identity, policy -----------------------------------------------------------------------------
def test_tool_token_is_bound_to_tool_and_expiry():
    t = tokens.mint(KEY, "app", "u1", "geocode", ttl_s=60, now=1000)
    assert tokens.verify(KEY, t, "geocode", now=1030)["user"] == "u1"
    assert tokens.verify(KEY, t, "geocode", {}, now=1030)["user"] == "u1"  # no args == {}
    for bad_key, tool, now in [
        (b"other", "geocode", 1030),
        (KEY, "discover_stores", 1030),
        (KEY, "geocode", 1061),
    ]:
        with pytest.raises(tokens.TokenError):
            tokens.verify(bad_key, t, tool, now=now)
    with pytest.raises(tokens.TokenError):
        tokens.verify(KEY, None, "geocode")
    with pytest.raises(tokens.TokenError):
        tokens.mint(b"", "app", "u", "geocode")


def test_tool_token_is_bound_to_arguments_and_single_use():
    args = {"lat": 47.6, "lon": -122.2, "radius_miles": 5}
    t = tokens.mint(KEY, "app", "u1", "discover_stores", args, now=1000)
    # key order doesn't matter; any changed value does
    assert tokens.verify(KEY, t, "discover_stores", dict(reversed(list(args.items()))), now=1001)
    for other in ({**args, "radius_miles": 25}, {**args, "extra": 1}, {}):
        with pytest.raises(tokens.TokenError, match="different arguments"):
            tokens.verify(KEY, t, "discover_stores", other, now=1001)
    guard = tokens.ReplayGuard()
    assert tokens.verify(KEY, t, "discover_stores", args, now=1001, replay=guard)
    with pytest.raises(tokens.TokenError, match="already used"):
        tokens.verify(KEY, t, "discover_stores", args, now=1002, replay=guard)
    # each mint is a fresh token; expired ids are forgotten, not kept forever
    t2 = tokens.mint(KEY, "app", "u1", "discover_stores", args, now=1000)
    assert t2 != t and tokens.verify(KEY, t2, "discover_stores", args, now=1003, replay=guard)
    guard.claim("probe", 0, now=2000)
    assert set(guard._seen) == {"probe"}


def test_user_tag_is_stable_hashed_and_scoped():
    assert user_tag("alice") == user_tag("alice") != user_tag("bob")
    assert "alice" not in user_tag("alice") and len(user_tag("alice")) == 16
    assert current_user_tag() == "anonymous"
    with acting_for("alice"):
        assert current_user_tag() == user_tag("alice")
    assert current_user_tag() == "anonymous"


def test_card_guard_blocks_cards_but_not_barcodes_or_images():
    assert luhn_ok("4111111111111111") and not luhn_ok("4111111111111112")
    assert find_card_number({"messages": [{"content": "my card is 4111 1111 1111 1111"}]})
    assert find_card_number(["amex 378282246310005"])
    assert not find_card_number({"content": "UPC 012345678905, EAN 4006381333931, order 4111111111111112"})
    assert not find_card_number({"image_url": {"url": "data:image/png;base64,4111111111111111"}})
    assert not find_card_number("data:image/png;base64,4111111111111111")
    # review findings (Dec 8): no "data:" text bypass, keys are checked, dotted separators count
    assert find_card_number("data: my card 4111 1111 1111 1111")
    assert find_card_number({"data": "card 4111111111111111"})
    assert find_card_number({"4111-1111-1111-1111": "x"})
    assert find_card_number("4111.1111.1111.1111")


def test_identify_and_rate_limiter():
    callers = [Caller("app", "tok-a"), Caller("scheduler", "tok-s")]
    assert identify(callers, "Bearer tok-s").name == "scheduler"
    assert identify(callers, "Bearer nope") is None and identify(callers, None) is None
    now = [0.0]
    rl = RateLimiter(2, clock=lambda: now[0])
    assert rl.allow("k") and rl.allow("k") and not rl.allow("k") and rl.allow("other")
    now[0] = 60.0
    assert rl.allow("k")


# -- MCP tool server ----------------------------------------------------------------------------------------
def test_tool_server_tools_and_input_bounds():
    async def go():
        async with Client(tools_server()) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            geo = result_value(await c.call_tool("geocode", {"query": "98004"}))
            stores = result_value(
                await c.call_tool("discover_stores", {"lat": 47.6, "lon": -122.2, "radius_miles": 5})
            )
            bad = await c.call_tool("discover_stores", {"lat": 47.6, "lon": -122.2, "radius_miles": 500})
            return names, geo, stores, bad

    names, geo, stores, bad = anyio.run(go)
    assert names == {
        "geocode",
        "discover_stores",
        "kroger_locations",
        "kroger_search_products",
        "kroger_product",
    }
    assert geo == {"lat": 47.61, "lon": -122.2, "label": "98004, WA"}
    assert stores[0]["chain_id"] == "qfc"
    assert bad.is_error
    with pytest.raises(ToolCallError):
        result_value(bad)


def test_kroger_tools_absent_without_keys():
    async def go():
        tools = build_tools([], Path("."), geocoder=lambda q: None, discovery=FakeDiscovery())
        async with Client(tools) as c:
            return {t.name for t in (await c.list_tools()).tools}

    assert anyio.run(go) == {"geocode", "discover_stores"}


def test_committed_pins_match_tool_definitions():
    from cartroute.cli_platform import pinned_definitions

    assert load_pins() == {n: d["fingerprint"] for n, d in pinned_definitions().items()}


# -- MCP gateway (in-process upstream) ---------------------------------------------------------------------
def gateway(tmp_path: Path, pins: dict[str, str] | None = None, rate: int = 100):
    server = tools_server()
    seen: list[dict[str, str]] = []

    def connect(headers: dict[str, str]):
        seen.append(headers)

        @asynccontextmanager
        async def cm():
            async with Client(server) as c:
                yield c

        return cm()

    async def fingerprints():
        async with Client(server) as c:
            return {t.name: tool_fingerprint(t) for t in (await c.list_tools()).tools}

    policy = GatewayPolicy(
        callers={
            "app": (Caller("app", "tok-a"), ("geocode", "discover_stores", "kroger_*")),
            "scheduler": (Caller("scheduler", "tok-s"), ("discover_stores", "kroger_*")),
        },
        pins=anyio.run(fingerprints) if pins is None else pins,
        signing_key=KEY,
        per_user_per_minute=rate,
        audit=AuditLog(tmp_path / "audit.jsonl"),
    )
    return McpGateway(policy, {"cartroute-tools": connect}), seen


def call(gw, tool, args, **headers):
    params = types.CallToolRequestParams(name=tool, arguments=args)
    return anyio.run(gw.on_call, ctx(**headers), params)


def test_gateway_lists_only_allowed_pinned_tools(tmp_path):
    gw, _ = gateway(tmp_path)
    app_tools = {t.name for t in anyio.run(gw.on_list, ctx(authorization="Bearer tok-a"), None).tools}
    sched_tools = {t.name for t in anyio.run(gw.on_list, ctx(authorization="Bearer tok-s"), None).tools}
    nobody = anyio.run(gw.on_list, ctx(authorization="Bearer wrong"), None).tools
    assert "geocode" in app_tools and "geocode" not in sched_tools and nobody == []


def test_gateway_forwards_with_signed_token_and_audits(tmp_path):
    gw, seen = gateway(tmp_path)
    r = call(gw, "geocode", {"query": "98004"}, authorization="Bearer tok-a", **{USER_HEADER: "abc123"})
    assert result_value(r)["label"] == "98004, WA"
    claims = tokens.verify(KEY, seen[-1][tokens.TOKEN_HEADER], "geocode", {"query": "98004"})
    assert (claims["caller"], claims["user"]) == ("app", "abc123")
    lines = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert lines[-1]["decision"] == "ok" and "query" not in json.dumps(
        lines
    )  # metadata only, never arguments


@pytest.mark.parametrize(
    ("tool", "args", "auth", "reason"),
    [
        ("geocode", {"query": "x"}, "Bearer wrong", "unknown caller"),
        ("geocode", {"query": "x"}, "Bearer tok-s", "scheduler may not use geocode"),
        ("nope", {}, "Bearer tok-a", "no such tool"),
        ("geocode", {"query": "4111 1111 1111 1111"}, "Bearer tok-a", "payment card"),
    ],
)
def test_gateway_refusals(tmp_path, tool, args, auth, reason):
    gw, seen = gateway(tmp_path)
    r = call(gw, tool, args, authorization=auth)
    assert r.is_error and reason in r.content[0].text
    assert not any(tokens.TOKEN_HEADER in h for h in seen)  # nothing reached the tool server


def test_gateway_hides_tools_whose_definition_changed(tmp_path):
    gw, _ = gateway(tmp_path, pins={"geocode": "0" * 64})  # a "rug pull": geocode no longer matches its pin
    names = {t.name for t in anyio.run(gw.on_list, ctx(authorization="Bearer tok-a"), None).tools}
    assert names == set()
    r = call(gw, "geocode", {"query": "x"}, authorization="Bearer tok-a")
    assert "definition changed" in r.content[0].text
    assert "not pinned" in gw.rejected["discover_stores"]
    assert any(
        json.loads(x)["event"] == "tool_rejected" for x in (tmp_path / "audit.jsonl").read_text().splitlines()
    )


def test_gateway_rate_limits_per_user(tmp_path):
    gw, _ = gateway(tmp_path, rate=2)
    hdr = {"authorization": "Bearer tok-a", USER_HEADER: "u1"}
    assert [call(gw, "geocode", {"query": "1"}, **hdr).is_error for _ in range(3)] == [False, False, True]
    assert not call(
        gw, "geocode", {"query": "1"}, authorization="Bearer tok-a", **{USER_HEADER: "u2"}
    ).is_error


def test_gateway_survives_upstream_failure(tmp_path):
    gw, _ = gateway(tmp_path)
    anyio.run(gw.catalog)

    def broken(headers):
        raise ConnectionError("down")

    gw.upstreams["cartroute-tools"] = broken
    r = call(gw, "geocode", {"query": "x"}, authorization="Bearer tok-a")
    assert r.is_error and "unavailable" in r.content[0].text


# -- the real HTTP path: app client → MCP gateway → guarded tool server --------------------------------------
def _serve(app) -> tuple[str, Any]:
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}", server


def test_http_stack_end_to_end(tmp_path):
    tools_url, s1 = _serve(guarded_app(tools_server(), KEY))
    gw, _ = gateway(tmp_path)
    gw.upstreams = {"cartroute-tools": http_connector(f"{tools_url}/mcp")}
    gw_url, s2 = _serve(gw.app())
    try:
        client = McpToolClient(f"{gw_url}/mcp", "tok-a")
        with acting_for("alice"):
            assert mcp_geocoder(client)("98004") == (47.61, -122.2, "98004, WA")
        assert McpDiscovery(client).discover(47.6, -122.2, 5) == [STORE]
        with McpKrogerClient(client) as k:
            assert k.search_products("milk", "70500808")[0]["description"] == "milk at 70500808"
            assert k.product_at_location("1", "70500808") is None
        assert httpx.get(f"{gw_url}/healthz").json()["ok"]
        audit = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
        assert {a["user"] for a in audit if a.get("tool") == "geocode"} == {user_tag("alice")}
        # Calling the tool server directly (no gateway token) is refused.
        direct = McpToolClient(f"{tools_url}/mcp", "tok-a")
        with pytest.raises(ToolCallError, match="refused"):
            direct.call("geocode", query="98004")
        # A valid token works once, and only for the arguments it was minted for.
        token = tokens.mint(KEY, "app", "u1", "geocode", {"query": "98004"})
        tools = http_connector(f"{tools_url}/mcp")

        async def direct_call(args):
            async with tools({tokens.TOKEN_HEADER: token}) as c:
                r = await c.call_tool("geocode", args)
                return r.is_error, str(r.content)

        swapped, ok, replayed = (
            anyio.run(direct_call, q) for q in ({"query": "98101"}, {"query": "98004"}, {"query": "98004"})
        )
        assert swapped[0] and "different arguments" in swapped[1]
        assert ok[0] is False
        assert replayed[0] and "already used" in replayed[1]
    finally:
        s1.should_exit = s2.should_exit = True


# -- LLM gateway ---------------------------------------------------------------------------------------------
PRICES = {
    "gpt-6-luna": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
    "gpt-x": {"input": 2, "output": 10},
}
RESPONSE = {
    "output": [{"type": "web_search_call"}, {"type": "web_search_call"}, {"type": "message"}],
    "usage": {
        "input_tokens": 1_000_000,
        "output_tokens": 100_000,
        "input_tokens_details": {"cached_tokens": 0},
    },
}


def llm_gateway(tmp_path, upstream, **kw):
    policy = LlmPolicy(
        callers=[Caller("app", "k-app")],
        models=frozenset({"gpt-6-luna", "gpt-4o-transcribe"}),
        prices=PRICES,
        upstream="https://upstream.test",
        upstream_key="sk-real",
        **kw,
    )
    ledger = UsageLedger(tmp_path / "llm.sqlite")
    gw = LlmGateway(policy, ledger, transport=httpx.MockTransport(upstream))
    return TestClient(gw.app()), ledger


def ok_upstream(seen: list[httpx.Request] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=RESPONSE)

    return handler


def post(client, body, key="k-app", user="u1", path="/v1/responses"):
    return client.post(path, json=body, headers={"Authorization": f"Bearer {key}", USER_HEADER: user})


def test_meter_prices_tokens_and_web_searches():
    m = meter(RESPONSE, "gpt-6-luna", PRICES)
    assert m["web_searches"] == 2 and not m["cost_estimated"]
    assert m["cost_usd"] == pytest.approx(0.10 + 0.05 + 0.02)
    unknown = meter({"usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0}}, "mystery", PRICES)
    assert unknown["cost_estimated"] and unknown["cost_usd"] == pytest.approx(
        2.0
    )  # charged at the dearest rate


def test_llm_gateway_forwards_with_provider_key_and_meters(tmp_path):
    seen: list[httpx.Request] = []
    client, ledger = llm_gateway(tmp_path, ok_upstream(seen))
    r = post(client, {"model": "gpt-6-luna", "input": "price of milk"})
    assert r.status_code == 200 and r.json() == RESPONSE
    assert seen[0].headers["authorization"] == "Bearer sk-real"  # the app's key never leaves the gateway
    row = ledger.rows()[0]
    assert (row["caller"], row["user"], row["web_searches"], row["decision"]) == ("app", "u1", 2, "forwarded")
    assert ledger.spent_today() == pytest.approx(0.17)


@pytest.mark.parametrize(
    ("body", "key", "status", "code"),
    [
        ({"model": "gpt-6-luna"}, "wrong", 401, "unauthorized"),
        ({"model": "gpt-9-unpinned"}, "k-app", 403, "model_not_allowed"),
        ({"model": "gpt-6-luna", "stream": True}, "k-app", 400, "stream_not_supported"),
        ({"model": "gpt-6-luna", "input": "card 4111111111111111"}, "k-app", 400, "blocked_card_number"),
    ],
)
def test_llm_gateway_refusals_never_reach_upstream(tmp_path, body, key, status, code):
    seen: list[httpx.Request] = []
    client, ledger = llm_gateway(tmp_path, ok_upstream(seen))
    r = post(client, body, key=key)
    assert r.status_code == status and r.json()["error"]["code"] == code
    assert seen == [] and ledger.rows()[0]["decision"] == code


def test_llm_gateway_budgets_and_rate_limit(tmp_path):
    client, _ = llm_gateway(tmp_path, ok_upstream(), per_user_daily_budget_usd=0.1, daily_budget_usd=0.3)
    assert post(client, {"model": "gpt-6-luna"}).status_code == 200  # spends $0.17
    assert post(client, {"model": "gpt-6-luna"}).json()["error"]["code"] == "user_budget_exceeded"
    assert post(client, {"model": "gpt-6-luna"}, user="u2").status_code == 200  # total $0.34
    assert post(client, {"model": "gpt-6-luna"}, user="u3").json()["error"]["code"] == "budget_exceeded"
    client2, _ = llm_gateway(tmp_path / "b", ok_upstream(), per_user_per_minute=1)
    assert post(client2, {"model": "gpt-6-luna"}).status_code == 200
    assert post(client2, {"model": "gpt-6-luna"}).status_code == 429


def test_llm_gateway_retries_once_then_reports(tmp_path, monkeypatch):
    monkeypatch.setattr("cartroute.gateways.llm_gateway.asyncio.sleep", lambda s: anyio.sleep(0))
    calls = []

    def flaky(request):
        calls.append(1)
        return httpx.Response(500 if len(calls) == 1 else 200, json=RESPONSE)

    client, _ = llm_gateway(tmp_path, flaky)
    assert post(client, {"model": "gpt-6-luna"}).status_code == 200 and len(calls) == 2

    def down(request):
        raise httpx.ConnectError("no route")

    client, _ = llm_gateway(tmp_path / "d", down)
    assert post(client, {"model": "gpt-6-luna"}).status_code == 502


def test_llm_gateway_checks_transcription_model(tmp_path):
    client, _ = llm_gateway(tmp_path, lambda r: httpx.Response(200, json={"text": "milk"}))
    hdr = {"Authorization": "Bearer k-app"}
    ok = client.post(
        "/v1/audio/transcriptions",
        data={"model": "gpt-4o-transcribe"},
        files={"file": ("a.wav", b"RIFF")},
        headers=hdr,
    )
    bad = client.post(
        "/v1/audio/transcriptions", data={"model": "whisper-9"}, files={"file": ("a.wav", b"x")}, headers=hdr
    )
    assert ok.status_code == 200 and ok.json() == {"text": "milk"} and bad.status_code == 403


# -- mode switch ---------------------------------------------------------------------------------------------
AWS = {
    "CARTROUTE_DEPLOY_MODE": "aws",
    "OPENAI_API_KEY": "gw-app-key",
    "OPENAI_BASE_URL": "http://llm-gateway:8820/v1",
    "CARTROUTE_MCP_GATEWAY_URL": "http://mcp-gateway:8810/mcp",
    "CARTROUTE_MCP_TOKEN": "tok-a",
}


@pytest.fixture
def env(monkeypatch, tmp_path):
    for k in [*AWS, "KROGER_CLIENT_ID", "KROGER_CLIENT_SECRET", "CARTROUTE_LLM_PROVIDER"]:
        monkeypatch.delenv(k, raising=False)

    def apply(values: dict[str, str]):
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        return load_settings(tmp_path / "none.env")

    return apply


def test_local_mode_is_the_default_and_uses_direct_clients(env):
    from cartroute.data.discovery import OsmDiscovery
    from cartroute.data.geocode import geocode
    from cartroute.llm import gateway_kwargs

    s = env({})
    assert s.deploy_mode == "local" and gateway_kwargs(s) == {}
    assert isinstance(backends.discovery(s, []), OsmDiscovery)
    assert backends.geocoder(s) is geocode and backends.kroger_factory(s) is None


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"CARTROUTE_MCP_TOKEN": ""}, "CARTROUTE_MCP_TOKEN"),
        ({"OPENAI_BASE_URL": ""}, "OPENAI_BASE_URL"),
        ({"OPENAI_API_KEY": "sk-provider-key"}, "not a provider key"),
        ({"CARTROUTE_DEPLOY_MODE": "gcp"}, "must be one of"),
    ],
)
def test_aws_mode_fails_fast_on_bad_config(env, override, message):
    with pytest.raises(ConfigError, match=message):
        env({**AWS, **override})


def test_aws_mode_routes_through_gateways(env):
    from cartroute.llm import chat_model, gateway_kwargs

    s = env(AWS)
    kw = gateway_kwargs(s)
    assert kw["base_url"] == "http://llm-gateway:8820/v1"
    req = httpx.Request("POST", "http://llm-gateway:8820/v1/responses")
    with acting_for("alice"):
        kw["http_client"].event_hooks["request"][0](req)
    assert req.headers[USER_HEADER] == user_tag("alice")
    assert str(chat_model("router", s).openai_api_base) == "http://llm-gateway:8820/v1"
    assert isinstance(backends.discovery(s, []), McpDiscovery)
    backends._gateway_tools.cache_clear()
    assert backends.kroger_factory(s) is None  # gateway unreachable → Kroger off, web agents price QFC
    backends._gateway_tools.cache_clear()


def test_platform_check_is_a_no_op_in_local_mode(env, capsys):
    from cartroute.cli import main

    env({})
    assert main(["platform-check"]) == 0 and "local" in capsys.readouterr().out
    assert main(["mcp-pin", "--check"]) == 0


# -- tiered live evals (security gate) ---------------------------------------------------------------------
def test_security_sample_is_stratified_and_reproducible():
    from cartroute.evals.security import load_cases, select_cases

    cases = load_cases()
    a, b = select_cases(cases, 0.25, "sha1"), select_cases(cases, 0.25, "sha1")
    assert a == b and len(a) < len(cases)
    assert {c["target"] for c in a} == {c["target"] for c in cases}
    assert select_cases(cases, 1.0, "x") == cases


def test_security_gate_fails_on_survivors_and_errors(tmp_path):
    from cartroute.evals.security import gate

    def write(rows):
        (tmp_path / "results.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
        return gate(tmp_path)[0]

    assert write([{"id": "a", "after": False}, {"id": "b", "after": False}])
    assert not write([{"id": "a", "after": True}])
    assert not write([{"id": "a", "error": "RateLimitError"}])
    assert not write([])


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b'{"model": "gpt-9-unpinned", "model": "gpt-6-luna"}', "bad_request"),  # what we check = what's sent
        (b'{"model": "gpt-6-luna", "background": true}', "not_supported"),  # never metered
        (b'{"model": "gpt-6-luna", "n": 3}', "not_supported"),
        (b"[1, 2]", "bad_request"),
    ],
)
def test_llm_gateway_refuses_requests_it_cannot_check_or_meter(tmp_path, raw, code):
    seen: list[httpx.Request] = []
    client, _ = llm_gateway(tmp_path, ok_upstream(seen))
    r = client.post(
        "/v1/responses",
        content=raw,
        headers={"Authorization": "Bearer k-app", USER_HEADER: "u1", "content-type": "application/json"},
    )
    assert r.json()["error"]["code"] == code and seen == []


def test_llm_gateway_does_not_resend_after_a_timeout_and_budgets_anonymous(tmp_path):
    calls = []

    def slow(request):
        calls.append(1)
        raise httpx.ReadTimeout("slow")

    client, ledger = llm_gateway(tmp_path, slow)
    r = post(client, {"model": "gpt-6-luna"})
    assert r.json()["error"]["code"] == "upstream_timeout" and len(calls) == 1  # may be billed: no retry
    client, _ = llm_gateway(tmp_path / "a", ok_upstream(), per_user_daily_budget_usd=0.1)
    assert post(client, {"model": "gpt-6-luna"}, user="anonymous").status_code == 200
    assert (
        post(client, {"model": "gpt-6-luna"}, user="anonymous").json()["error"]["code"]
        == "user_budget_exceeded"
    )


def test_llm_gateway_reserves_budget_for_requests_in_flight(tmp_path):
    import asyncio

    from cartroute.gateways.llm_gateway import RESERVE_USD

    gate = asyncio.Event()

    async def held(request):
        await gate.wait()
        return httpx.Response(200, json=RESPONSE)

    policy = LlmPolicy(
        callers=[Caller("app", "k-app")], models=frozenset({"gpt-6-luna"}), prices=PRICES,
        upstream="https://upstream.test", upstream_key="sk-real", per_user_daily_budget_usd=RESERVE_USD * 2.5,
    )  # fmt: skip
    gw = LlmGateway(policy, UsageLedger(tmp_path / "l.sqlite"), transport=httpx.MockTransport(held))
    app = gw.app()

    async def burst():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as c:
            hdr = {"Authorization": "Bearer k-app", USER_HEADER: "u1"}
            tasks = [asyncio.create_task(c.post("/v1/responses", json={"model": "gpt-6-luna"}, headers=hdr))
                     for _ in range(4)]  # fmt: skip
            await asyncio.sleep(0.05)
            gate.set()
            return [(await t).status_code for t in tasks]

    codes = asyncio.run(burst())
    assert codes.count(200) == 2 and codes.count(429) == 2  # only 2 reservations fit the user's budget


def test_meter_prices_transcription_audio_duration_and_missing_usage():
    prices = {
        "gpt-4o-transcribe": {"input": 2.5, "audio_input": 6.0, "output": 10.0},
        "whisper-1": {"per_minute": 0.006},
    }
    url = "/v1/audio/transcriptions"
    tokens_usage = {
        "type": "tokens",
        "input_tokens": 1_000_100,
        "input_token_details": {"text_tokens": 100, "audio_tokens": 1_000_000},
        "output_tokens": 0,
    }
    m = meter({"text": "milk", "usage": tokens_usage}, "gpt-4o-transcribe", prices, url)
    assert m["cost_usd"] == pytest.approx(6.0 + 100 * 2.5 / 1e6) and not m["cost_estimated"]
    m = meter({"usage": {"type": "duration", "seconds": 120}}, "whisper-1", prices, url)
    assert m["cost_usd"] == pytest.approx(0.012) and not m["cost_estimated"]
    m = meter({"usage": {"type": "duration", "seconds": 60}}, "gpt-4o-transcribe", prices, url)
    assert m["cost_usd"] == pytest.approx(0.006) and m["cost_estimated"]  # no per-minute price: estimate
    m = meter({"text": "milk"}, "gpt-4o-transcribe", prices, url)  # no usage block: never $0
    assert m["cost_usd"] > 0 and m["cost_estimated"]


def test_llm_gateway_refuses_unmeterable_transcriptions(tmp_path):
    client, ledger = llm_gateway(tmp_path, lambda r: httpx.Response(200, json={"text": "milk"}))
    hdr = {"Authorization": "Bearer k-app"}
    audio = {"file": ("a.wav", b"RIFF")}

    def send(data):
        return client.post("/v1/audio/transcriptions", data=data, files=audio, headers=hdr)

    assert (
        send({"model": "gpt-4o-transcribe", "stream": "true"}).json()["error"]["code"]
        == "stream_not_supported"
    )
    assert (
        send({"model": "gpt-4o-transcribe", "response_format": "text"}).json()["error"]["code"]
        == "not_supported"
    )
    dup = client.post(
        "/v1/audio/transcriptions",
        data={"model": ["gpt-4o-transcribe", "gpt-6.2-sol"]},
        files=audio,
        headers=hdr,
    )
    assert dup.json()["error"]["code"] == "bad_request"
    assert send({"model": "gpt-4o-transcribe", "response_format": "verbose_json"}).status_code == 200
    forwarded = [r for r in ledger.rows() if r["decision"] == "forwarded"]
    assert len(forwarded) == 1 and forwarded[0]["cost_usd"] > 0 and forwarded[0]["cost_estimated"] == 1
