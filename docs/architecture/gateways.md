# Deploy mode: edge, LLM gateway and MCP gateway

[← Architecture index](README.md)

In `aws` mode (`CARTROUTE_DEPLOY_MODE=aws`), CartRoute runs as six containers and the app holds no provider keys. Browsers reach only the nginx edge. Agents reach OpenAI only through the LLM gateway, which holds the only OpenAI key and enforces pinned models, budgets, per-user limits and a card-number guard. Agents reach data APIs only as MCP tools through the MCP gateway, which allow-lists tools, pins their definitions and mints a signed, single-use token bound to the exact arguments for every call. The MCP tool server `cartroute-tools` holds the Kroger keys and refuses any call without a valid token. In `local` mode none of this runs and the app calls providers directly (ADR-027).

```mermaid
flowchart LR
    U([Browser]) -->|HTTPS| EDGE["edge · nginx<br/>per-IP limits · body cap<br/>websocket proxy · TLS"]
    subgraph backend["internal networks"]
        APP["app"]
        SCH["scheduler"]
        LGW["llm-gateway :8820"]
        MGW["mcp-gateway :8810"]
        TOOLS["mcp-tools :8811<br/>cartroute-tools"]
    end
    EDGE --> APP
    APP & SCH -->|virtual key +<br/>hashed user header| LGW
    APP & SCH -->|caller token| MGW
    MGW -->|signed per-call token| TOOLS
    LGW --> OAI[(OpenAI)]
    TOOLS --> EXT[(Kroger · Overpass · Nominatim)]
    LGW --- LED[("llm_gateway.sqlite<br/>usage ledger")]
    MGW --- AUD[("mcp_audit.jsonl")]
```

## A tool call, step by step

```mermaid
sequenceDiagram
    participant A as App agent (McpToolClient)
    participant G as MCP gateway
    participant T as cartroute-tools
    A->>G: call kroger_search_products(args) + caller token + user tag
    G->>G: identify caller · tool on allow-list? · definition matches pin?
    G->>G: rate limit · argument guard (no card numbers)
    G->>G: mint token: caller + user + tool + hash(args) + nonce + 60 s expiry
    G->>T: call with X-CartRoute-Tool-Token
    T->>T: verify signature, tool, args digest, expiry, not replayed
    T-->>G: {"result": ...}
    G->>G: audit line (never the arguments)
    G-->>A: result
```

A container that reaches the tool server directly, swaps the approved arguments or replays a token is refused.

![Deploy mode and gateways in the interactive HLD](../images/deploy-gateways.png)

## Components

| Name | File | Responsibility |
|---|---|---|
| `LlmGateway`, `LlmPolicy`, `UsageLedger`, `meter` | `src/cartroute/gateways/llm_gateway.py` | OpenAI-compatible endpoints (`/v1/chat/completions`, `/v1/responses`, `/v1/audio/transcriptions`); pinned models, no streaming, budgets ($10/day global, $2/day per user by default), retries, ledger with web-search fees |
| `McpGateway`, `GatewayPolicy`, `load_pins` | `src/cartroute/gateways/mcp_gateway.py` | Caller tokens, allow-listed upstreams, pinned tool fingerprints (`config/mcp_tool_pins.json`), rate limits, audit |
| `mint`, `verify`, `ReplayGuard` | `src/cartroute/gateways/tokens.py` | Signed, argument-bound, single-use tokens (60 s TTL) |
| `build_tools`, `guarded_app` | `src/cartroute/gateways/tools_server.py` | geocode, discover_stores, kroger_locations, kroger_search_products, kroger_product; radius ≤ 25 mi |
| `identify`, `RateLimiter`, `find_card_number`, `AuditLog` | `src/cartroute/gateways/policy.py` | Shared policy pieces; Luhn-checked card guard |
| `user_tag`, `acting_for` | `src/cartroute/gateways/identity.py` | Hashed user id; the raw id never leaves the app |
| `McpToolClient`, `McpKrogerClient`, `McpDiscovery`, `mcp_geocoder` | `src/cartroute/gateways/mcp_client.py` | App-side adapters with the same interfaces as local clients |
| `discovery`, `kroger_factory`, `geocoder` | `src/cartroute/gateways/backends.py` | Pick local or gateway implementation by mode |
| `gateway_kwargs` | `src/cartroute/llm.py` | Points model clients at the LLM gateway |
| serve / platform-check / mcp-pin | `src/cartroute/cli_platform.py` | Process entry points and checks |
| Compose stack, nginx, env, runbook | `deploy/compose.yaml`, `deploy/nginx/`, `deploy/make_env.py`, `deploy/local_stack.py`, `deploy/aws/README.md` | Six containers; local stack without Docker; Lightsail runbook |

## Decisions

- ADR-027: two run modes; gateway-based container stack for AWS. LiteLLM or a hosted gateway was rejected: one more dependency, and policies configured rather than shown in about 300 lines of our own. Models are hosted (OpenAI), pinned per role; there is no self-hosted serving (vLLM).

## Failure modes

| Failure | Handling |
|---|---|
| Unpinned or unknown model requested | Refused by the LLM gateway, so evals stay valid |
| Budget exhausted (global or per user) | Requests refused before reaching OpenAI |
| A card number in a prompt or tool argument | Refused by both gateways |
| A tool definition changes upstream | Fingerprint mismatch; the tool disappears and an alarm line is audited |
| Token forged, replayed, expired or for other arguments | Tool server refuses |
| Caller without a valid token | Refused at the gateway |
| Upstream provider error | One retry, then the error is returned and recorded |

## How to verify

| Command | What it shows |
|---|---|
| `uv run pytest tests/test_gateways.py` | Policies, tokens, pins, budgets, HTTP end-to-end (direct, swapped-argument and replayed calls refused) |
| `make stack-local` | Tool server, both gateways and the app on :8502, no Docker |
| `make stack-env && make stack-up && make stack-check` | Six containers on :80; `make stack-down` stops them |
| `make mcp-pin` / `uv run cartroute mcp-pin --check` | Re-pin after review / CI check |
