# CartRoute low-level design

This is the low-level design (LLD): the models, state, schemas, interfaces and defaults that the code actually uses. It's written for an engineer or a coding agent who needs to change the code.

The high-level design is [`HLD.md`](HLD.md). The one-page-per-component view is [`architecture/`](architecture/README.md). This document goes one level lower: field names, function names, tables, thresholds and the exact order things happen in.

## How to read it

- **Start with the module map below.** It shows which package depends on which. Arrows point from a package to the package it imports.
- **Then open the page for the part you're changing.** Each page ends with a *Change guide*: what to edit, and which tests guard it.
- **References are `file` + `function`, never line numbers**, so they stay correct as the code moves. Paths are relative to `src/cartroute/` unless they start with another top-level folder.
- **Defaults quoted here are the code's defaults.** If you change one in code, change it here too (see [AGENTS.md](../AGENTS.md), "How to make a change").

## Pages

| Page | What it covers | Main code |
|---|---|---|
| [Domain models](lld/domain-models.md) | Pydantic models: fields, types, validators, invariants | `domain/models.py`, `accounts/profile.py` |
| [Planner graph](lld/planner-graph.md) | LangGraph state schema, nodes, edges, interrupt/resume, compaction hook, trip lifecycle | `agents/shopping.py`, `ui/views/shop.py`, `memory/compaction.py` |
| [Price pipeline](lld/price-pipeline.md) | Discovery → brand ranking → fan-out → source passes → validation → cache → `build_view` | `data/discovery.py`, `agents/market.py`, `agents/store_browser.py` |
| [Solver](lld/solver.md) | Rules engine, card choice, objective (λ, μ), exact search, verifiers | `solver/` |
| [Persistence](lld/persistence.md) | Every SQLite database and file cache: schema, readers, writers, retention | `accounts/store.py`, `memory/history.py`, `monitoring.py`, `agents/market.py`, `gateways/llm_gateway.py` |
| [Gateways and MCP](lld/gateways-and-mcp.md) | LLM gateway, MCP gateway, tool server, signed tokens, pins, compose services | `gateways/`, `deploy/compose.yaml` |
| [Monitoring](lld/monitoring.md) | Run record, cost accounting, online checks, sampled judge, alarms, LangSmith masking | `monitoring.py`, `observability.py` |
| [Configuration](lld/config.md) | Every environment variable and the `config/` file formats | `config.py`, `.env.example`, `config/` |

The HLD-level pages for the same components: [planner](architecture/planner.md), [price agents](architecture/price-agents.md), [solver](architecture/solver.md), [memory](architecture/memory.md), [receipts](architecture/receipts.md), [card research](architecture/card-research.md), [gateways](architecture/gateways.md), [observability](architecture/observability.md), [security](architecture/security.md), [evaluation](architecture/evaluation.md).

## Package map

Imports between top-level packages of `src/cartroute/`. It was derived from the `from cartroute.<pkg>` imports in the source. `cli`, `cli_ops` and `cli_platform` are entry points and are left out to keep the picture readable.

```mermaid
flowchart TB
    ui["ui/ · Streamlit pages"]
    scheduler["scheduler.py · daily jobs"]
    agents["agents/ · planner, market, onboarding, offers, receipts, retrieval, store browser"]
    memory["memory/ · compaction, history, preferences"]
    accounts["accounts/ · users, profiles, chat log"]
    evals["evals/ · experiments, judge, run folders"]
    gateways["gateways/ · LLM + MCP gateways, tool server, client"]
    llm["llm.py · model factory"]
    monitoring["monitoring.py · run records, alarms"]
    observability["observability.py · LangSmith"]
    security["security.py · redaction, card guard"]
    data["data/ · world, discovery, providers, geocode"]
    solver["solver/ · rules, exact solver, verifiers"]
    domain["domain/ · Pydantic models"]
    config["config.py · settings"]

    ui --> agents & memory & accounts & monitoring & gateways & llm
    scheduler --> agents & accounts
    agents --> memory & accounts & data & solver & gateways & llm & monitoring & observability & security
    memory --> data & observability
    accounts --> solver & domain & security
    evals --> agents & data & solver & memory
    monitoring --> evals & gateways & observability
    gateways --> data & monitoring & config
    llm --> gateways & config
    observability --> security
    data --> solver & domain
    solver --> domain
```

Two rules hold across the map, and reviews should keep them true:

1. **`solver/` and `domain/` import nothing from the agent side.** The arithmetic never depends on an LLM (ADR-001).
2. **Only `agents/` sees raw web, receipt or page text.** What leaves `agents/` is validated rows or Pydantic models (the trust boundary, [security](architecture/security.md)).

## Request path in one table

| Step | Function | Page |
|---|---|---|
| User message arrives | `ui/views/shop.py` `planner_turn` | [Planner graph](lld/planner-graph.md) |
| Compaction, if the thread is long | `memory/compaction.py` `needs_compaction`, `compact` | [Planner graph](lld/planner-graph.md#compaction-hook) |
| Understand the message (1 LLM call) | `agents/shopping.py` `understand_turn` | [Planner graph](lld/planner-graph.md) |
| Pause for the list check | `confirm` node, `interrupt(...)` | [Planner graph](lld/planner-graph.md#interrupt-and-resume-contract) |
| Discover and rank stores | `data/discovery.py` `OsmDiscovery.discover`, `agents/market.py` `group_brands` | [Price pipeline](lld/price-pipeline.md) |
| One price agent per brand, in parallel | `agents/market.py` `build_market_graph` (`Send`) | [Price pipeline](lld/price-pipeline.md#fan-out) |
| Validate, cache and build the catalog | `validate_prices`, `PriceCache`, `build_view` | [Price pipeline](lld/price-pipeline.md) |
| Optimise | `solver/solver.py` `solve` | [Solver](lld/solver.md) |
| Record the run | `monitoring.py` `Monitor.run`, `online_checks` | [Monitoring](lld/monitoring.md) |
