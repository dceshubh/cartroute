# CartRoute documentation

Everything about CartRoute, from the one-page pitch to the table schemas. Pick a reading path, or jump to the full index below.

## Reading paths

### Evaluate the project in 10 minutes
1. [`../README.md`](../README.md): what it does, screenshots, headline results.
2. [`REPORT.md`](REPORT.md): problem, design, evaluation, failures and decisions in one write-up.
3. [`../RESULTS.md`](../RESULTS.md): every reported number, each linked to the run folder that produced it.
4. [`STATUS.md`](STATUS.md): what is built, tested and still open, per component.

### Understand the architecture
1. [`HLD.md`](HLD.md): the high-level design: requirements, components, data flow, scalability.
2. [`architecture/README.md`](architecture/README.md): system context, component map and one planning turn end to end.
3. One page per component: [planner](architecture/planner.md) · [price agents](architecture/price-agents.md) · [solver](architecture/solver.md) · [memory](architecture/memory.md) · [receipts](architecture/receipts.md) · [card research](architecture/card-research.md) · [gateways](architecture/gateways.md) · [observability](architecture/observability.md) · [security](architecture/security.md) · [evaluation](architecture/evaluation.md).
4. [`LLD.md`](LLD.md) and [`lld/`](lld/): the low-level design: models, graph state, schemas and interfaces.
5. [`DECISIONS.md`](DECISIONS.md): the architecture decision records (ADR-n), each tied to a measurement or a stated reason.

### Change the code
1. [`../AGENTS.md`](../AGENTS.md): conventions, hard rules, the codebase map (concern → code → doc → tests) and the change checklist.
2. [`LLD.md`](LLD.md): the interfaces you will touch.
3. [`FAILURE_LOG.md`](FAILURE_LOG.md): what was tried and failed, so it is not repeated.

### Run it
1. [`../README.md#quickstart`](../README.md#quickstart): offline (no keys), live and deploy mode.
2. [`USER_GUIDE.md`](USER_GUIDE.md): every screen and flow in the app, and every command.
3. [`../deploy/aws/README.md`](../deploy/aws/README.md): the container stack on a single AWS Lightsail host.

## How CartRoute works, in one picture

```mermaid
flowchart LR
    U([Shopper: items, quantities,<br/>day, max stores, radius]) --> PL[Planner agent<br/>LangGraph]
    PL -->|confirm the list| U
    PL --> D[OpenStreetMap<br/>stores in the radius]
    D --> R[Group into brands, rank,<br/>keep the top 15]
    R --> F{{One price agent<br/>per brand, in parallel}}
    F --> SRC[Fallback chain per brand:<br/>Kroger API → store website →<br/>delivery apps → receipts → stale]
    SRC -->|validated rows| SO[Exact solver<br/>stores · order · card · travel]
    MEM[(Memory<br/>preferences · history · profile)] --> PL & F & SO
    SO --> IT([Itinerary])
```

## Full index

| Document | What it is for |
|---|---|
| [`../README.md`](../README.md) | Project front page: problem, screenshots, quickstart, results |
| [`HLD.md`](HLD.md) | High-level design: requirements, components, data flow, scalability, what is not built |
| [Interactive HLD (hosted)](https://claude.ai/artifact/AwVsGD3cqtNdTh2Zrq6HSY#overview) | The interactive HLD as a hosted page: clickable flows and components; the quickest way to see the whole design |
| [`hld.html`](hld.html) | Interactive version of the HLD (clickable flows and components). GitHub shows HTML as source: open it locally in a browser, or through [htmlpreview](https://htmlpreview.github.io/?https://github.com/dceshubh/cartroute/blob/main/docs/hld.html) |
| [`architecture/README.md`](architecture/README.md) | Architecture overview: system context, component map, a planning turn, data stores, deploy topology |
| [`architecture/planner.md`](architecture/planner.md) | Planner graph, confirm interrupt, trip lifecycle, scheduler |
| [`architecture/price-agents.md`](architecture/price-agents.md) | Store discovery and ranking, parallel price agents, source fallback, validation, cache |
| [`architecture/solver.md`](architecture/solver.md) | Exact solver, rules engine, cards and perks, travel, independent verifiers |
| [`architecture/memory.md`](architecture/memory.md) | Short- and long-term memory: what is stored, where, and for how long |
| [`architecture/receipts.md`](architecture/receipts.md) | Receipt extraction, redaction, line → item retrieval, learned habits |
| [`architecture/card-research.md`](architecture/card-research.md) | Onboarding and per-card reward research with cited sources |
| [`architecture/gateways.md`](architecture/gateways.md) | Deploy mode: nginx edge, LLM gateway, MCP gateway, MCP tool server |
| [`architecture/observability.md`](architecture/observability.md) | Monitoring: run records, end-to-end cost, online evals, alarms, LangSmith |
| [`architecture/security.md`](architecture/security.md) | Trust boundary, card-number guard, PII redaction, prompt-injection suite |
| [`architecture/evaluation.md`](architecture/evaluation.md) | Experiments E0–E3, gold sets, judge, price quality, CI gates |
| [`LLD.md`](LLD.md) | Low-level design index |
| [`lld/domain-models.md`](lld/domain-models.md) | Pydantic domain models |
| [`lld/planner-graph.md`](lld/planner-graph.md) | Planner state, nodes and routing |
| [`lld/price-pipeline.md`](lld/price-pipeline.md) | Market service, price agent internals, validation, cache keys |
| [`lld/solver.md`](lld/solver.md) | Solver algorithm, pricing functions and verifiers |
| [`lld/persistence.md`](lld/persistence.md) | SQLite databases and their tables |
| [`lld/gateways-and-mcp.md`](lld/gateways-and-mcp.md) | Gateway endpoints, policies, MCP tools and tokens |
| [`lld/monitoring.md`](lld/monitoring.md) | Run record schema, metrics, online evals and alarm rules |
| [`lld/config.md`](lld/config.md) | Settings, environment variables and config files |
| [`REPORT.md`](REPORT.md) | The write-up: problem, design, evaluation, decisions, failures |
| [`USER_GUIDE.md`](USER_GUIDE.md) | How to use the app and every command |
| [`DECISIONS.md`](DECISIONS.md) | Architecture decision records |
| [`FAILURE_LOG.md`](FAILURE_LOG.md) | What failed, why, and what changed |
| [`STATUS.md`](STATUS.md) | Built, tested and open, per component |
| [`ROADMAP.md`](ROADMAP.md) | What comes next |
| [Demo video (YouTube)](https://www.youtube.com/watch?v=FNYP8Mzg_h0) | The 6:30 walkthrough |
| [Review guide (hosted)](https://claude.ai/artifact/RMHv854X8NUJkevofS1N9n) | A reading order for the whole project, with time estimates |
| [Prices, evals and the judge (hosted)](https://claude.ai/artifact/NvWnVGSKmQADuc2nvR2GZD) | How prices are found and checked, store-level accuracy, and why the judge is an LLM |
| [`DEMO_VIDEO_PLAN.md`](DEMO_VIDEO_PLAN.md) | The demo video, scene by scene, with narration |
| [`PLAN.md`](PLAN.md) | The original phased build plan (historical) |
| [`review_index.html`](review_index.html) | A reviewer's guide to the repository (open locally) |
| [`reference/`](reference/) | The capstone specification and the submitted design document |
| [`../AGENTS.md`](../AGENTS.md) | Conventions for contributors and coding agents |
| [`../RESULTS.md`](../RESULTS.md) | Generated table of every reported result |
