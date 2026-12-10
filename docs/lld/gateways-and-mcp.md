# Gateways and MCP

Deploy mode (`CARTROUTE_DEPLOY_MODE=aws`) runs six containers. The app and scheduler hold **no provider keys**: OpenAI calls go only through the LLM gateway, and tools (store discovery, geocoding, the Kroger API) go only through the MCP gateway to the tool server (ADR-027). Local mode skips all of this and calls the providers directly. Back to the [LLD index](../LLD.md). The HLD view is [architecture/gateways.md](../architecture/gateways.md).

| File | Responsibility |
|---|---|
| `gateways/llm_gateway.py` | OpenAI-compatible proxy: keys, pinned models, rate limits, budgets, card guard, usage ledger |
| `gateways/mcp_gateway.py` | MCP proxy: caller auth, pinned tool definitions, allow-lists, rate limits, card guard, token minting, audit |
| `gateways/tools_server.py` | MCP tool server: the 5 tools, each call verified by a signed single-use token |
| `gateways/tokens.py` | `mint`, `verify`, `ReplayGuard`, `args_digest` |
| `gateways/policy.py` | `Caller`, `identify`, `RateLimiter`, `find_card_number`, `AuditLog` |
| `gateways/identity.py` | `X-CartRoute-User` header, `user_tag`, `acting_for` |
| `gateways/mcp_client.py` | App-side adapters with the same interfaces as the direct clients (`McpDiscovery`, `McpKrogerClient`, `mcp_geocoder`) |
| `gateways/backends.py` | Picks the direct client (local) or the MCP adapter (aws) for discovery, Kroger and geocoding |
| `gateways/mcp_common.py` | `tool_fingerprint`, HTTP app wrapper, result helpers |
| `cli_platform.py` | `cartroute serve {llm-gateway,mcp-gateway,mcp-tools}`, `platform-check`, `mcp-pin` |

## Topology

```mermaid
flowchart LR
    user((Browser)) -->|":80"| edge[edge · nginx]
    edge -->|"frontend net"| app[app · Streamlit :8501]
    app -->|"backend net"| llmgw[llm-gateway :8820]
    sched[scheduler] -->|"backend net"| llmgw
    app -->|"backend net"| mcpgw[mcp-gateway :8810]
    sched -->|"backend net"| mcpgw
    mcpgw -->|"tools net + signed token"| tools[mcp-tools :8811]
    llmgw -->|"egress"| openai[(OpenAI API)]
    tools -->|"egress"| osm[(Overpass · Nominatim)]
    tools -->|"egress"| kroger[(Kroger API)]
```

## Compose services (`deploy/compose.yaml`)

| Service | Command | Port | Networks | Volume | Secrets it holds |
|---|---|---|---|---|---|
| `edge` | nginx 1.27 | `${CARTROUTE_HTTP_PORT:-80}` → 80 | public, frontend | — | none |
| `app` | Streamlit | 8501 (internal) | frontend, backend, egress-app | `app-data:/data` | LLM-gateway key, MCP token |
| `scheduler` | `cartroute scheduler --hour 6` | — | backend, egress-scheduler | `app-data:/data` | LLM-gateway key, MCP token |
| `llm-gateway` | `cartroute serve llm-gateway` | 8820 | backend, egress-llm | `llm-data:/data` | `OPENAI_API_KEY` (only here) |
| `mcp-gateway` | `cartroute serve mcp-gateway` | 8810 | backend, tools | `mcp-audit:/data` | caller tokens, signing key |
| `mcp-tools` | `cartroute serve mcp-tools` | 8811 | tools, egress-tools | `tools-cache:/data` | signing key, Kroger keys |

Every service built from the CartRoute image runs `read_only: true` with `tmpfs` for `/tmp`, `no-new-privileges`, `cap_drop: [ALL]` and rotated JSON logs. `frontend`, `backend` and `tools` are `internal: true` networks. Health checks hit `/healthz` (gateways, tools, edge) or `/_stcore/health` (app). `deploy/make_env.py` writes the `deploy/env/*.env` files (git-ignored) with fresh random keys.

**Edge (nginx):** 10 requests/s per IP (burst 40), 10 websocket connections per IP, 15 MB request bodies (receipt photos), `nosniff` / `DENY` framing / same-origin referrer headers, 300 s proxy timeout (a cold price scan takes up to about 3 minutes).

## LLM gateway

OpenAI-compatible, so the app only changes `OPENAI_BASE_URL` to `http://llm-gateway:8820/v1` and its `OPENAI_API_KEY` to its gateway key.

| Endpoint | Method |
|---|---|
| `/v1/chat/completions`, `/v1/responses`, `/v1/audio/transcriptions` | POST, forwarded to `CARTROUTE_LLM_UPSTREAM` (default `https://api.openai.com`) |
| `/healthz` | GET |

### Request pipeline: `LlmGateway.handle`

| # | Check | Refusal (HTTP, `error.code`) |
|---|---|---|
| 1 | Caller identified by its virtual key (`CARTROUTE_LLM_KEY_APP`, `CARTROUTE_LLM_KEY_SCHEDULER`) | 401 `unauthorized` |
| 2 | Body is a JSON object with no repeated keys (forms: no repeated fields; only `response_format`s that carry usage) | 400 `bad_request` / `not_supported` |
| 3 | `model` is on the pinned allow-list (`pinned_models`: the configured router, extractor, planner, research, judge and transcribe models) | 403 `model_not_allowed` |
| 4 | No streaming (usage couldn't be metered) | 400 `stream_not_supported` |
| 5 | No background or multi-choice requests | 400 `not_supported` |
| 6 | Rate limit per caller + user tag: `CARTROUTE_LLM_RATE_PER_MIN` (default 30) | 429 `rate_limited` |
| 7 | No payment-card number anywhere in the text (`find_card_number`) | 400 `blocked_card_number` |
| 8 | Service budget: spent today + in-flight reservations + $0.05 ≤ `CARTROUTE_LLM_DAILY_BUDGET_USD` (default $10) | 429 `budget_exceeded` |
| 9 | User budget: the same against `CARTROUTE_LLM_USER_DAILY_BUDGET_USD` (default $2) | 429 `user_budget_exceeded` |
| 10 | Forward with one retry on 429, 5xx or connection errors; timeout 180 s | upstream status |
| 11 | Meter usage (tokens, cached tokens, web searches at $0.01 each) and write a `usage` row; **never prompt text** | — |

Each in-flight request reserves `RESERVE_USD` = $0.05 under a lock, so parallel price agents can't overshoot a budget between the check and the bill.

## MCP gateway

Speaks MCP over streamable HTTP at `/mcp`. Callers authenticate with a bearer token: `CARTROUTE_MCP_TOKEN_APP`, `CARTROUTE_MCP_TOKEN_SCHEDULER`.

### Tool catalog: `McpGateway.catalog`

Every 60 s (`UPSTREAM_CACHE_S`), the gateway lists tools from each allow-listed upstream (`CARTROUTE_MCP_UPSTREAMS`, e.g. `cartroute-tools=http://mcp-tools:8811/mcp`). A tool is exposed only if `tool_fingerprint(tool)` (SHA-256 of name, description and input schema) equals its pin in `config/mcp_tool_pins.json`. A tool that is unpinned, changed since pinning, or a duplicate name disappears, and a `tool_rejected` line is audited. A changed description is how a "rug pull" re-instructs an agent.

### Call pipeline: `McpGateway.on_call`

```mermaid
sequenceDiagram
    autonumber
    participant A as app (McpToolClient)
    participant G as mcp-gateway
    participant T as mcp-tools
    A->>G: call_tool(name, args) + bearer token + X-CartRoute-User tag
    G->>G: caller known? tool pinned? caller allowed? rate limit? card number?
    alt any check fails
        G-->>A: error result ("refused: ...") + audit line
    else
        G->>G: token = mint(signing_key, caller, user, tool, args), 60 s
        G->>T: call_tool(name, args) + X-CartRoute-Tool-Token
        T->>T: verify(signature, tool, sha256(args), expiry, not used before)
        T-->>G: result
        G-->>A: result + audit line (caller, user tag, tool, decision, ms)
    end
```

| Caller | Allowed tools (`fnmatch` patterns) |
|---|---|
| `app` | `geocode`, `discover_stores`, `kroger_*` |
| `scheduler` | `discover_stores`, `kroger_*` (background jobs never geocode user input) |

Rate limit: `CARTROUTE_MCP_RATE_PER_MIN` per caller + user (default 60). An upstream failure becomes an error result ("tool server unavailable"), never a gateway crash.

### Signed tool tokens: `tokens.py`

| Claim | Value |
|---|---|
| `caller`, `user`, `tool` | Who asked, for whom (hashed tag), which tool |
| `args` | `sha256` of the canonical JSON of the exact arguments (`args_digest`) |
| `jti` | 12 random bytes, URL-safe |
| `exp` | now + 60 s (`DEFAULT_TTL_S`) |

Format: `base64url(claims JSON) + "." + base64url(HMAC-SHA256(signing_key, body))`, sent as `X-CartRoute-Tool-Token`. The tool server refuses a token that's missing, malformed, wrongly signed, for another tool, for other arguments, expired, or already used (`ReplayGuard` keeps used `jti`s until they expire). So a container that reaches the tool server directly, swaps the approved arguments, or replays a token gets nothing.

## Tool server: the 5 tools

| Tool | Input | Output (`{"result": ...}`) | Limits |
|---|---|---|---|
| `geocode` | `query: str` | `{lat, lon, label}` or `null` (Nominatim) | Query cut to 200 chars |
| `discover_stores` | `lat: float, lon: float, radius_miles: float` | list of `DiscoveredStore` dicts (OSM) | lat/lon in range; 0 < radius ≤ 25 mi (`MAX_RADIUS_MILES`) |
| `kroger_locations` | `lat, lon, radius_miles=10, chain: str \| None, limit=10` | Kroger-family store locations | limit 1–50; radius as above |
| `kroger_search_products` | `term: str, location_id: str, limit=10` | Products with that store's prices | term ≤ 100 chars, limit 1–50 |
| `kroger_product` | `product_id: str, location_id: str` | One product's price at that store, or `null` | ids ≤ 20 chars |

The three Kroger tools exist only when `KROGER_CLIENT_ID` / `KROGER_CLIENT_SECRET` are set; they share one OAuth client behind a lock. If the gateway doesn't expose `kroger_search_products` at start-up, the app turns the Kroger tier off and the web agents still price QFC and Fred Meyer (`backends.kroger_factory`).

## Pin file format: `config/mcp_tool_pins.json`

```json
{
  "pinned_on": "2026-12-08",
  "tools": {
    "geocode": {
      "server": "cartroute-tools",
      "fingerprint": "<sha256 of name + description + input schema>",
      "description": "Coordinates for a US ZIP code or street address (OpenStreetMap Nominatim); null if not found."
    }
  }
}
```

`make mcp-pin` re-pins after a human has reviewed the new definitions. CI runs `cartroute mcp-pin --check` and fails if any tool definition differs from its pin.

## User identity across hops

The app never sends a user id to a gateway. `identity.user_tag(user_id)` = first 16 hex of `sha256("cartroute-user:" + id)`, sent as `X-CartRoute-User`. `acting_for(user_id)` sets it in a context variable, so the worker threads of the price fan-out and the background judge carry the right tag for rate limits and budgets.

## Change guide

| To… | Edit | Then update tests |
|---|---|---|
| Add a tool | `tools_server.py` `build_tools`; the caller allow-list in `mcp_gateway.py` `policy_from_env`; an adapter in `mcp_client.py`; `make mcp-pin` after review | `tests/test_gateways.py`; CI's `mcp-pin --check` |
| Change a tool's description or schema | The tool, then re-pin with `make mcp-pin` (otherwise the gateway hides it) | `tests/test_gateways.py` |
| Add a model | `config.py` setting + `pinned_models`; a price in `config/model_prices.yaml` | `tests/test_gateways.py`, `tests/test_model_bakeoff.py` |
| Change budgets or rate limits | Environment (`CARTROUTE_LLM_*`, `CARTROUTE_MCP_RATE_PER_MIN`), defaults in `policy_from_env` and `deploy/make_env.py` | `tests/test_gateways.py` |
| Add a service | `deploy/compose.yaml` (networks: give it only what it needs), `deploy/make_env.py` | `make stack-check`; the CI compose job |
