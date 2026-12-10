# CartRoute architecture

This folder documents every component of CartRoute: what it does, which files implement it, how it fails, and how to check it. Start with the top-level design in [`../HLD.md`](../HLD.md), or the interactive version in [`../hld.html`](../hld.html). Decisions and their evidence are in [`../DECISIONS.md`](../DECISIONS.md) (ADR-n). Below this level, the low-level design (models, graph state, database schemas, interfaces) is in [`../LLD.md`](../LLD.md); all docs are indexed in [`../README.md`](../README.md).

| Page | Component | One line |
|---|---|---|
| [planner.md](planner.md) | Planner graph | LangGraph `StateGraph`: understand → confirm (`interrupt`) → plan; trip lifecycle |
| [price-agents.md](price-agents.md) | Live market and price agents | One agent per store brand (`Send` fan-out), strict source order, validation, cache |
| [solver.md](solver.md) | Solver and rules engine | Exact optimum over store subsets, packs, cards, perks and travel; verified |
| [memory.md](memory.md) | Memory | Thread checkpointer, compaction + memory writer, preferences, purchase history |
| [receipts.md](receipts.md) | Receipt agent | Photo or PDF → reconciled, redacted lines → history → preferences |
| [card-research.md](card-research.md) | Onboarding and card research | Chat → validated profile proposals; parallel card-rate research for review |
| [gateways.md](gateways.md) | Deploy mode gateways | nginx edge, LLM gateway, MCP gateway, MCP tool server |
| [observability.md](observability.md) | Monitoring and tracing | Run records, end-to-end cost, online evals, alarms, LangSmith |
| [security.md](security.md) | Security and privacy | Trust boundary, card-number guard, PII redaction, injection suite |
| [evaluation.md](evaluation.md) | Evaluation | E0–E3, golden set, judge, price quality, CI gates |

![Architecture tab of the interactive HLD](../images/architecture.png)

## System context

```mermaid
flowchart LR
    U([Shopper<br/>browser, text or voice]) --> APP["CartRoute app<br/>Streamlit UI + LangGraph agents"]
    APP -->|chat, extraction, web search,<br/>vision, transcription, judge| OAI[(OpenAI)]
    APP -->|QFC / Fred Meyer prices| KR[(Kroger Products<br/>and Locations API)]
    APP -->|store discovery, geocoding| OSM[(OpenStreetMap<br/>Overpass · Nominatim)]
    APP -->|opt-in, robots.txt honoured| WEB[(Chain websites<br/>store selected)]
    APP -.->|PII-masked traces| LS[(LangSmith)]
    APP --- DB[("SQLite stores<br/>accounts · threads · cache<br/>history · prefs · monitoring")]
    SCH["Scheduler<br/>daily re-pricing"] --> APP
```

- **One household per account.** Local accounts with salted PBKDF2 (`accounts/security.py`).
- **No logins to retailer, bank or card accounts.** Card data is metadata only (issuer, name, reward rules).
- **Two run modes** (ADR-027): `local` calls providers directly; `aws` routes OpenAI through the LLM gateway and data APIs through the MCP gateway ([gateways.md](gateways.md)).

## Component map

```mermaid
flowchart TB
    subgraph ui["ui/ · Streamlit"]
        HOME[Home] --- ASSIST[Assistant] --- SHOP[Shop] --- PROF[My profile] --- MON[Monitoring]
    end
    subgraph agents["agents/"]
        ONB["onboarding.py"] --> OFF["offers.py<br/>card research"]
        SHP["shopping.py<br/>planner graph"] --> MKT["market.py<br/>price agents"]
        MKT --> SB["store_browser.py<br/>(opt-in)"]
        RCP["receipts.py"] --> RET["retrieval.py<br/>(ablation)"]
    end
    subgraph core["solver/ · deterministic"]
        CTX["context.py"] --> SOL["solver.py"] --> RUL["rules.py · travel.py"]
        VER["verify.py<br/>brute force · MILP"]
    end
    subgraph mem["memory/"]
        COMP["compaction.py"]
        HIST["history.py"]
    end
    subgraph plat["platform"]
        LLM["llm.py"] --- OBS["observability.py"] --- MONI["monitoring.py"] --- SEC["security.py"]
        GW["gateways/"]
    end
    ASSIST --> SHP
    PROF --> ONB
    PROF --> RCP
    SHP --> SOL
    SHP --> COMP
    SHP --> HIST
    RCP --> HIST
    MKT --> HIST
    agents --> LLM
    LLM -.aws mode.-> GW
```

## Request lifecycle: "plan Saturday, at most 2 stores"

```mermaid
sequenceDiagram
    actor U as Shopper
    participant UI as Assistant page
    participant P as Planner graph
    participant M as Live market
    participant A as Price agents (≤15)
    participant S as Solver + rules
    participant Mon as Monitor
    U->>UI: "milk, eggs, bananas — Saturday, ≤2 stores"
    UI->>Mon: Monitor.run(...) opens a run record
    UI->>P: invoke(message)
    P->>P: understand (structured output) → update_list → resolve
    P-->>UI: interrupt(): confirm this list?
    U->>UI: Confirm
    UI->>P: Command(resume=yes)
    P->>M: view(items, home, radius, hints)
    M->>A: Send one task per brand
    A-->>M: validated rows (cache, sources in order)
    M-->>P: MarketView (ShoppingContext + products per item)
    P->>S: solve(PlanRequest, context)
    S-->>P: Plan (stops, card per stop, net cost)
    P-->>UI: reply built from solver numbers only
    UI->>Mon: online checks, cost, sampled judge
```

## Data stores

| Store | File | Written by | Read by |
|---|---|---|---|
| Accounts and profiles | `accounts.sqlite` | `accounts/store.py` | every page, planner, scheduler |
| Planner threads | `planner.sqlite` (LangGraph SQLite checkpointer) | planner graph | Assistant and Shop pages, scheduler |
| Price cache | `market.sqlite` | `market.PriceCache` | price agents |
| Purchase history | `history.sqlite` | receipts flow | market (receipt prices), preference inference |
| Preferences | `memory.sqlite` (LangGraph `SqliteStore`) | planner, receipts | price agents (hints), market filter |
| Monitoring | `monitoring.sqlite` | `monitoring.Monitor` | Monitoring page, `cartroute monitor` |
| LLM usage (aws) | `llm_gateway.sqlite` | LLM gateway | budgets, cost review |
| Tool audit (aws) | `mcp_audit.jsonl` | MCP gateway | audit review |

All local state is git-ignored. Details: [memory.md](memory.md).

## Deploy topology

```mermaid
flowchart LR
    U([Browser]) -->|HTTPS :80/:443| EDGE["edge · nginx"]
    subgraph internal["internal networks, no internet"]
        APP["app"]
        SCH["scheduler"]
        LGW["llm-gateway :8820"]
        MGW["mcp-gateway :8810"]
        TOOLS["mcp-tools :8811"]
    end
    EDGE --> APP
    APP & SCH --> LGW
    APP & SCH --> MGW --> TOOLS
    LGW -->|OPENAI_API_KEY only here| OAI[(OpenAI)]
    TOOLS -->|Kroger keys only here| EXT[(Kroger · Overpass · Nominatim)]
```

Six containers, defined in `deploy/compose.yaml`. `make stack-up` / `make stack-check` run them locally; `make stack-local` runs the same services without Docker. CI builds and checks the stack on every push. The AWS Lightsail runbook is `deploy/aws/README.md`; nothing deploys automatically.

## How to verify the whole system

| Command | Checks |
|---|---|
| `make lint test` | ruff and the full pytest suite |
| `make verify` / `make verify-snapshot` | solver against brute force and MILP |
| `make demo-shop` | offline planner chat: log, plan, confirm, edit, re-plan |
| `make stack-local` / `make stack-check` | deploy-mode stack end to end |
| `make monitor` | metrics, online evals and alarms; exits 1 when an alarm fires |
| `make check-runs` | every reported metric comes from a valid run folder |
