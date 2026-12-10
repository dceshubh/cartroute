# Configuration

Runtime settings come from environment variables, optionally loaded from a local `.env` (`config.py` `load_settings`; existing environment variables win). `.env.example` is the committed template; `.env` is git-ignored. Policies that aren't secrets live in `config/`. Back to the [LLD index](../LLD.md).

```mermaid
flowchart LR
    envfile[".env (local, git-ignored)"] --> load["config.py load_settings()"]
    environ["process environment"] --> load
    load --> settings["Settings (frozen dataclass)"]
    settings --> app["app · scheduler · CLI"]
    environ --> gw["gateways: policy_from_env()"]
    chains["config/chains.yaml"] --> data["data/world.py load_chains"]
    prices["config/model_prices.yaml"] --> mon["monitoring.py load_prices"]
    pins["config/mcp_tool_pins.json"] --> mcpgw["mcp_gateway.py load_pins"]
    makeenv["deploy/make_env.py"] --> deployenv["deploy/env/*.env (git-ignored)"]
    deployenv --> environ
```

## Application settings: `Settings`

| Variable | Default | Effect |
|---|---|---|
| `OPENAI_API_KEY` | unset | With a key, the provider is `openai`; without one, `fake` (offline, no LLM features). In `aws` mode this must be the app's **LLM-gateway** key; a provider key (`sk-…`) is refused. |
| `CARTROUTE_LLM_PROVIDER` | `openai` if a key is set, else `fake` | Force `fake` for offline tests and demos. |
| `OPENAI_BASE_URL` | unset | In `aws` mode, the LLM gateway, e.g. `http://llm-gateway:8820/v1`. |
| `CARTROUTE_DEPLOY_MODE` | `local` | `local`: call providers directly. `aws`: the container stack; requires `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `CARTROUTE_MCP_GATEWAY_URL`, `CARTROUTE_MCP_TOKEN` (else `ConfigError`). |
| `CARTROUTE_MCP_GATEWAY_URL` | unset | e.g. `http://mcp-gateway:8810/mcp` |
| `CARTROUTE_MCP_TOKEN` | unset | This process's bearer token for the MCP gateway. |
| `CARTROUTE_MODEL_ROUTER` | `gpt-6-luna` | Role `router`: cheap classification, and the compaction memory writer and summary. |
| `CARTROUTE_MODEL_EXTRACTOR` | `gpt-6.2-sol` | Role `extractor`: structured extraction from search notes, pages and receipts. |
| `CARTROUTE_MODEL_PLANNER` | `gpt-6.2-sol` | Role `planner`: understanding each chat message. |
| `CARTROUTE_MODEL_RESEARCH` | `gpt-6-luna` | Web search; must support the hosted web-search tool. |
| `CARTROUTE_MODEL_JUDGE` | `gpt-5.5` | Price-faithfulness judge; a different model from the extractor (ADR-022). |
| `CARTROUTE_MODEL_TRANSCRIBE` | `gpt-4o-transcribe` | Voice input. |
| `CARTROUTE_WEB_SEARCH_TOOL` | `web_search` | Name of the hosted search tool. |
| `CARTROUTE_ROUTER_BACKEND` | `llm` | Or `decisions` (OpenAI Decisions API; the key needs `api.decisions.write`). |
| `CARTROUTE_MAX_BRANDS` | `15` | Store brands a live scan prices per trip ([price pipeline](price-pipeline.md#2-brand-ranking-group_brands)). |
| `CARTROUTE_STATE_DIR` | `.cartroute` | All runtime state ([persistence](persistence.md)); `/data` in containers. |
| `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET` | unset | Turn on the Kroger API tier for QFC and Fred Meyer. In `aws` mode they live only in the tool server. |
| `LANGSMITH_API_KEY` | unset | Turns tracing on ([monitoring](monitoring.md#langsmith-tracing-and-pii-masking-observabilitypy)). |
| `LANGSMITH_ENDPOINT` | `https://api.smith.langchain.com` | |
| `LANGSMITH_AGENT_ID`, `LANGSMITH_AGENT_ENVIRONMENT` | unset (`.env.example`: `cartroute-agent`, `local`) | Agent address for traces; preferred over a project. |
| `LANGSMITH_PROJECT` | unset (`cartroute` when no address) | Used only when no agent address is set. |

Model defaults were chosen by measurement on CartRoute's own tasks (`cartroute bakeoff`, ADR-011).

## Feature switches read directly from the environment

| Variable | Default | Read by | Effect |
|---|---|---|---|
| `CARTROUTE_STORE_BROWSER` | `0` | `agents/market.py` `store_browser` | `1` turns on the store-browser price agent (needs `uv sync --extra browser`; ADR-033). |
| `CARTROUTE_BROWSER_CDP_URL` | unset | `agents/store_browser.py` | Drive a remote browser (any CDP endpoint) instead of a local one. |
| `CARTROUTE_BROWSER_HEADLESS` | `0` | `agents/store_browser.py` | `1` runs the local browser headless. |
| `CARTROUTE_BROWSER_PAUSE_S` | `2.5` | `agents/store_browser.py` | Pause between page actions (human pace). |
| `CARTROUTE_BROWSER_DEBUG` | unset | `agents/store_browser.py` | A directory: each page read is written there (`<brand>_<item>.txt`: URL, extractor output, page text) for debugging. |
| `LANGSMITH_HIDE_INPUTS`, `LANGSMITH_HIDE_OUTPUTS` | unset | LangSmith SDK | `true` drops run inputs / outputs from traces entirely. |
| `LANGSMITH_ORG_URL` | `https://smith.langchain.com` | `ui/views/monitoring.py` | Base URL for trace links on the Monitoring page. |

## Gateway settings (deploy mode)

Read by each gateway's `policy_from_env()`. `deploy/make_env.py` generates them into `deploy/env/*.env` with fresh random keys.

| Variable | Default | Used by | Effect |
|---|---|---|---|
| `CARTROUTE_LLM_KEY_APP`, `CARTROUTE_LLM_KEY_SCHEDULER` | — | LLM gateway | Virtual keys of the two callers. |
| `OPENAI_API_KEY` | — | LLM gateway | The real provider key; it exists only in this container. |
| `CARTROUTE_LLM_UPSTREAM` | `https://api.openai.com` | LLM gateway | Where requests are forwarded. |
| `CARTROUTE_LLM_RATE_PER_MIN` | `30` | LLM gateway | Requests per minute per caller + user. |
| `CARTROUTE_LLM_DAILY_BUDGET_USD` | `10` | LLM gateway | Whole-service daily spend cap. |
| `CARTROUTE_LLM_USER_DAILY_BUDGET_USD` | `2` | LLM gateway | Per-user daily spend cap. |
| `CARTROUTE_MCP_TOKEN_APP`, `CARTROUTE_MCP_TOKEN_SCHEDULER` | — | MCP gateway | Caller bearer tokens. |
| `CARTROUTE_MCP_SIGNING_KEY` | — | MCP gateway, tool server | HMAC key for single-use tool tokens. |
| `CARTROUTE_MCP_UPSTREAMS` | — | MCP gateway | `name=url[,name=url]`, e.g. `cartroute-tools=http://mcp-tools:8811/mcp`. |
| `CARTROUTE_MCP_RATE_PER_MIN` | `60` | MCP gateway | Tool calls per minute per caller + user. |
| `CARTROUTE_MCP_AUDIT` | unset | MCP gateway | Path of the JSON-lines audit log (`/data/mcp_audit.jsonl` in the stack). |
| `CARTROUTE_HTTP_PORT` | `80` | `deploy/compose.yaml` | Host port of the nginx edge. |
| `CARTROUTE_VERSION` | `local` | `deploy/compose.yaml` | Image tag; set it to the git SHA to deploy or roll back. |

`ELEVENLABS_API_KEY` in `.env.example` is for demo-video narration only; the application never reads it.

## Files in `config/`

### `chains.yaml`: chain policies

A top-level `chains:` list of `Chain` objects ([domain models](domain-models.md#catalog-and-places)). The header comment records each fact's source and the date it was checked.

```yaml
chains:
  - chain_id: costco
    name: Costco
    category: warehouse_club          # how card issuers code the merchant
    membership_required: costco
    accepted_credit_networks: [visa]  # null = all networks
    accepts_apple_pay: true           # null = unconfirmed: Apple-Pay-only bonuses not counted
    name_patterns: ["costco"]         # maps OSM stores to this chain
    exclude_patterns: ["business center"]
    websites: [costco.com]            # searched first for prices (ADR-029)
    website_prices_online: true       # site prices are online/delivered, not in-store
```

### `model_prices.yaml`: LLM list prices

```yaml
source: https://developers.openai.com/api/docs/pricing
captured_at: "2026-12-08"
models:                      # USD per 1M tokens
  gpt-6.2-sol: {input: 2.00, cached_input: 0.10, output: 10.00}
  gpt-4o-transcribe: {input: 2.50, audio_input: 2.50, output: 10.00}
  whisper-1: {per_minute: 0.006}
```

A model missing here is counted in tokens only, and its cost shows as unknown, never $0. A dated snapshot id (`gpt-6-luna-2026-…`) matches the longest configured prefix.

### `mcp_tool_pins.json`: reviewed tool definitions

Format and workflow on the [gateways](gateways-and-mcp.md#pin-file-format-configmcp_tool_pinsjson) page.

### `examples/`: templates for private data

| Template | Copy to (git-ignored) | Holds |
|---|---|---|
| `examples/cards.example.yaml` | `data/private/cards.yaml` | `cards` (metadata only) and `reward_rules`, each rule with the issuer's terms URL in `source` |
| `examples/profile.example.yaml` | `data/private/profile.yaml` | `home_lat`, `home_lon`, `memberships`, `default_store_id`, `radius_miles`, `max_stops`, `stop_penalty_usd` (λ), `mile_cost_usd` (μ) |

These feed the CLI experiments on real data. The web app keeps each user's profile in `accounts.sqlite` instead.

## Change guide

| To… | Edit | Then update tests |
|---|---|---|
| Add a setting | `Settings` field + `load_settings`; document it in `.env.example` and on this page | `tests/test_cli.py`, `tests/test_guards_and_factories.py` |
| Add a deploy-mode secret | `deploy/make_env.py` (generate it, put it only in the container that needs it) | `tests/test_gateways.py`; `make stack-check` |
| Change a default model | `Settings` default, `.env.example`, `config/model_prices.yaml`; re-run `cartroute bakeoff` and record the result in an ADR | `tests/test_model_bakeoff.py` |
| Add a chain | `config/chains.yaml` with a sourced, dated comment | `tests/test_data.py`; check with `make discover` |
