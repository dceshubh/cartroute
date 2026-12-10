# CartRoute — High-Level Design

CartRoute is a chat-first grocery planner. A shopper lists groceries in one chat and asks for a trip ("Saturday, at most 2 stores, within 10 miles"). CartRoute returns an itinerary: which store to buy each item at, which card to pay with at each stop, and the order to visit them. The optimum accounts for live prices, card rewards and offers, memberships, employer and store discounts, and the cost of each extra stop and mile.

This page is the top-level design. Each component has its own page in [`architecture/`](architecture/README.md) with diagrams, files, failure modes and how to verify it. Interactive version: [`hld.html`](hld.html). Graphs generated from the code: [`diagrams/planner_graph.mmd`](diagrams/planner_graph.mmd), [`diagrams/market_graph.mmd`](diagrams/market_graph.mmd). Decisions and evidence: [`DECISIONS.md`](DECISIONS.md) (ADR-n). Low-level design (models, state, schemas, interfaces): [`LLD.md`](LLD.md). All docs: [`README.md`](README.md).

## 1. System context

- **User:** one household per account (local account, salted PBKDF2). The profile (home, cards, memberships, discounts) is edited by chat, typed or spoken, with confirmation, or by forms.
- **External services:** OpenAI (chat, structured output, hosted web search, vision, transcription); Kroger Products and Locations API (QFC, Fred Meyer); OpenStreetMap Overpass and Nominatim; public web pages through search; LangSmith for tracing.
- **Run modes (ADR-027):** `local` is one process with keys in `.env`; `aws` is the six-container stack, where agents reach OpenAI only through the LLM gateway and data APIs only through the MCP gateway.
- **Boundaries:** no logins to retailer, bank or card accounts; no scraping at volume; card data is metadata only (issuer, name, reward rules), never card numbers.

### 1.1 Deployment architecture (aws mode; `deploy/compose.yaml`)

```mermaid
flowchart LR
    U([Browser]) -->|HTTPS| EDGE["edge · nginx<br/>rate limits, body cap, TLS"]
    subgraph backend["internal networks (no internet)"]
        APP["app · Streamlit + LangGraph agents"]
        SCH["scheduler · daily re-pricing"]
        LGW["llm-gateway<br/>pinned models · budgets · card guard · ledger"]
        MGW["mcp-gateway<br/>allow-list · pinned tools · signed single-use tokens · audit"]
        TOOLS["mcp-tools · cartroute-tools<br/>geocode · discover_stores · kroger_*"]
    end
    EDGE --> APP
    APP & SCH --> LGW
    APP & SCH --> MGW --> TOOLS
    LGW -->|only OPENAI_API_KEY| OAI[(OpenAI)]
    TOOLS -->|only Kroger keys| EXT[(Kroger · Overpass · Nominatim)]
    APP -.->|PII-masked traces| LS[(LangSmith)]
    APP --- VOL[("app-data volume: SQLite stores")]
```

In `local` mode the same app calls providers directly. `make stack-local` runs the aws-mode services without Docker; CI builds and checks the container stack on every push. The AWS Lightsail runbook is `deploy/aws/README.md`. Details: [architecture/gateways.md](architecture/gateways.md).

### 1.2 AI components

```mermaid
flowchart TB
    subgraph planner["Planner · LangGraph StateGraph (gpt-6.2-sol)"]
        UND["understand<br/>structured output"] --> CONF{{"⏸ confirm list<br/>interrupt()"}} --> MKT["live market<br/>Send fan-out"] --> SOL["exact solver + rules<br/>(code, not LLM)"] --> REP["reply: solver numbers only"]
    end
    subgraph subagents["Sub-agents · untrusted input stays inside"]
        WEB["web price agents, one per brand<br/>gpt-6-luna web_search → gpt-6.2-sol extraction"]
        KR["Kroger price agents"]
        CARDS["card research agents"]
        JUDGE["price judge gpt-5.5<br/>1 in 10 fresh rows"]
    end
    ONB["onboarding agent"] --> CARDS
    RCP["receipt agent<br/>vision / PDF"]
    VOICE["voice: gpt-4o-transcribe"] --> UND
    MKT --> WEB & KR
    MKT -. sample .-> JUDGE
    subgraph memory["Memory"]
        TH[("thread checkpointer")]
        PREF[("preferences · LangGraph Store")]
        HIST[("purchase history")]
    end
    REP --> TH
    RCP --> HIST
    PREF -. hints and filter .-> MKT
    HIST -. receipt prices .-> MKT
    JUDGE --> MON[("run records · online evals · alarms")]
```

| AI building block | Used? | Where |
|---|---|---|
| Multi-agent orchestration | Yes | Orchestrator–worker: one price agent per brand via `Send` (E2: +28.6 pts coverage), one research agent per card |
| Tool use | Yes | Hosted `web_search`; Kroger, OSM and Nominatim as tools, over MCP in aws mode |
| MCP | Yes (aws mode) | Own server `cartroute-tools` (5 tools) behind own MCP gateway; no third-party MCP servers |
| AI gateway | Yes (aws mode) | LLM gateway: pinned models, budgets, per-user limits, card guard, metering |
| Human in the loop | Yes | `interrupt()` before a price scan; profile changes and researched rates confirmed by the user |
| RAG | Partly | No vector store in production; cited web search grounds prices and rates; preferences and receipt prices retrieved from memory; retrieval compared offline |
| Memory | Yes | Checkpointer; LangGraph Store; purchase history; compaction with a memory writer (E3: −71% tokens) |
| Guardrails | Yes | Pydantic after every LLM step; citation, quote, plausibility and known-item checks; card-number guard; trust boundary; PII-masked traces |
| Evals | Yes | Offline E0–E3, ablation, gold sets, security suite; CI gates; online checks and a sampled judge |
| Model routing | By role, pinned | Fixed model per role from a bake-off (ADR-011) |

| Role | Model | Used for |
|---|---|---|
| planner | gpt-6.2-sol | understanding each chat turn, the reply |
| extractor | gpt-6.2-sol | onboarding, receipts, price and card-rate extraction |
| router | gpt-6-luna | completeness pass, compaction and memory writer |
| research | gpt-6-luna | hosted web search for prices and card terms |
| judge | gpt-5.5 | price-faithfulness judge |
| transcribe | gpt-4o-transcribe | voice input |
| (eval only) | text-embedding-3-small | retrieval ablation |

## 2. Components

| Component | Responsibility | Detail |
|---|---|---|
| Planner | understand → update_list → resolve → confirm (`interrupt`) → plan; respond; complete; scheduled re-plan | [planner.md](architecture/planner.md) |
| Live market and price agents | OSM discovery → brands (≤ 15) → one agent per brand in strict source order → validation → cache | [price-agents.md](architecture/price-agents.md) |
| Solver and rules engine | Exact optimum over store subsets, packs, cards, perks and travel; brute-force and MILP verifiers | [solver.md](architecture/solver.md) |
| Memory | Checkpointer, compaction, preferences, purchase history | [memory.md](architecture/memory.md) |
| Receipt agent | Extract, reconcile, redact, save; closes trips | [receipts.md](architecture/receipts.md) |
| Onboarding and card research | Chat → validated proposals; parallel card research for review | [card-research.md](architecture/card-research.md) |
| Edge and gateways | nginx edge, LLM gateway, MCP gateway, MCP tool server | [gateways.md](architecture/gateways.md) |
| Monitoring and tracing | Run records, cost, online evals, alarms, LangSmith | [observability.md](architecture/observability.md) |
| Security and privacy | Trust boundary, card guard, redaction, injection suite | [security.md](architecture/security.md) |
| Evaluation | Experiments, gold sets, CI gates | [evaluation.md](architecture/evaluation.md) |
| Streamlit UI | Home, Assistant, Shop, My profile, Monitoring | `src/cartroute/ui/` |
| Scheduler | Morning re-pricing of trips due today or tomorrow; stale card re-research | `src/cartroute/scheduler.py` |

## 3. State and memory

| Store | Where | Contents |
|---|---|---|
| Accounts | `accounts.sqlite` | users, profiles (validated JSON, audit events), chat transcripts, research waiting for review |
| Planner threads | `planner.sqlite` | one thread per user: list, constraints, plan, unpriced items, summary, past trips |
| Price cache | `market.sqlite` | (brand, item, target store + preference) → validated row or "not found"; failure log for the breaker |
| Monitoring | `monitoring.sqlite` | run records, online-eval results, fired alarms |
| History | `history.sqlite` | receipts and purchase lines |
| Preferences | `memory.sqlite` (LangGraph `SqliteStore`) | `("user", uid, "prefs")` → item → preference, kind, source, confidence |
| Store lists | `cache/` | Overpass responses, 7-day TTL |
| LLM usage (aws) | `llm_gateway.sqlite` | per request: caller, hashed user, model, tokens, searches, cost, decision |
| Tool audit (aws) | `mcp_audit.jsonl` | per tool call: caller, hashed user, tool, decision, latency (never arguments) |

**Short-term memory** is the planner thread (LangGraph `SqliteSaver`, one thread per user). Past 60% of a 4,000-token budget, a memory writer first saves durable facts to long-term memory, then older turns become a running summary; the model sees the summary plus the last 6 turns, and the full transcript is kept. **Long-term memory** is preferences (LangGraph `SqliteStore`), purchase history (one row per receipt line) and the profile (card metadata only). Explicit preferences are stored immediately, win, and filter results from every price source, receipts included. Inferred ones need 3+ purchases and only rank. See [memory.md](architecture/memory.md).

## 4. Key flows

1. **Onboarding:** message → extraction + completeness pass → validated proposals → user confirms → profile saved → new cards researched → user reviews rates.
2. **Plan:** message → `understand` → `update_list` → `resolve` → `confirm` (interrupt) → `plan`: live market → solver → reply with sources and warnings. Edits to a planned trip re-plan without confirmation.
3. **Live market:** discover stores → brands → `Send` one agent per brand in the order of §5 → validated rows → receipt prices fill gaps → per-unit comparison → `ShoppingContext` → sampled rows to the judge.
4. **Receipt:** upload → extract → reconcile and redact → history → infer preferences → close a planned trip within 3 days.
5. **Scheduled:** trips dated today or tomorrow re-priced with a change note; stale cards re-researched and parked for review.

## 5. Price sources

Each brand's agent tries sources in this order, enforced in code (ADR-029); a later pass only looks for items still unpriced.

| Order | Source | Tied to one store? |
|---|---|---|
| 0 | Kroger API (QFC, Fred Meyer), store nearest home | Always |
| 1 | Store browser (opt-in, ADR-033): the chain's own site with the store selected | Always |
| 2 | Store website or weekly ad, via web search restricted to the chain's domains | Rarely |
| 3 | Delivery apps (Instacart, DoorDash, Uber Eats), labelled as delivery prices | Often |
| 4 | The shopper's receipts (last 60 days) | Always |
| 5 | Last cached price, labelled stale with its age | As the original |

A price is kept only if it cites a product page and is quoted word for word in the agent's notes. Measured against store-selected prices, 13 of 30 agent prices were within 5% (`make price-quality`). Details and failure handling: [price-agents.md](architecture/price-agents.md).

## 6. Evaluation

| Layer | What | Where |
|---|---|---|
| Comparisons | E0 baselines, E1 LLM-only planning, E2 multi-agent, E3 compaction, retrieval ablation | `RESULTS.md`, ADR-022 |
| Golden set | 24 requests × 3 repeats, binary checks per field | `make golden` |
| Gold sets | Card rates, judge, store-verified prices | `RESULTS.md` |
| Price quality | Error coding, stability, store accuracy | `make price-quality` |
| Security | 38 prompt-injection attacks | `make security` |
| Correctness | Solver vs brute force and MILP | CI on every push |
| Online | Checks on every run; judge on 1 in 10 fresh prices; 6 alarms | Monitoring page, LangSmith |

Method: golden sets scored by code with binary per-field checks, a single-metric judge from a different model than the extractor, judges sampled and off the user's path, error coding to pick the next fix, repeated runs, offline gates in CI and online evals with alarms. AI-drafted labels are marked as such; a full human review of the golden sets and a human agreement set for the judge (κ) remain for the maintainer. Results: [evaluation.md](architecture/evaluation.md).

## 7. Scalability

| Concern | Current design | How it scales | Next step at scale |
|---|---|---|---|
| Price lookups | Cache keyed by (brand, nearest store, item, preference) for 3 days, shared by all users | Cost grows with distinct store-item pairs in an area, not with users | Shared cache service (Postgres or Redis) across app replicas |
| Scan latency | One agent per brand in parallel, at most 15 brands | Latency is the slowest brand (about 1–2 min cold, ~10 s for Kroger) | Pre-warm common items per area from the scheduler |
| Planning | Exact solver over subsets of ≤ 4 stores from ≤ 15 brands | At most 1,940 subsets, costed in code | Unchanged |
| LLM spend and abuse | LLM gateway: per-user and global budgets, rate limits, pinned models | Spend capped per user before reaching OpenAI | Per-tenant budgets |
| Tools | MCP gateway, single-use signed tokens; one tool server holds the Kroger keys | Tool servers are stateless and replicable | More tool servers per data source |
| App and state | Streamlit container; SQLite on one volume | One host serves a household-scale user base | Postgres checkpointer and stores; stateless app replicas behind the edge |
| Background work | Scheduler re-prices only trips dated today or tomorrow | Work per day = trips due, not users | A queue (e.g. SQS) and workers |
| External limits | Web search at $0.01 per call; Nominatim and Overpass fair use | Store lists cached 7 days; human-pace searches | Partner price feeds |

## 8. Cross-cutting concerns

- **Trust boundary:** web pages, notes and receipt text stay inside their agents; only validated rows reach the planner. LLMs never compute totals. [security.md](architecture/security.md)
- **Reliability:** per-agent retry with backoff; per-brand circuit breaker; labelled stale fallback; ±50% anomaly flag; Overpass fallbacks.
- **Security and privacy:** card metadata only; card-number guard in the app and both gateways; PII redaction in traces; hashed user ids; raw receipts and local state git-ignored. **Known gap:** a receipt photo reaches the vision model before redaction.
- **Prompt caching:** fixed instructions first, a stable `prompt_cache_key` per role. Measured cached share is 0% because prompts are under 1,024 tokens.
- **Observability:** LangSmith traces (`cartroute-agent`, PII-masked), run records with full cost per run, online evals, alarms (ADR-025, ADR-030). [observability.md](architecture/observability.md)
- **CI/CD:** lint, format, tests, solver verification, offline eval gates (ADR-026), MCP pin check, container stack check on every push; the `live-evals` workflow gates the injection suite when prompts, agents, eval data or config change.

## 9. Modes

- **Run modes:** `local` (default) and `aws` (§1.1, ADR-027).
- **Live:** real providers (needs keys).
- **Replay:** frozen real market snapshots (`evals/datasets/real/market_snapshots/`) for E0, E1 and λ-μ sweeps without API calls; the synthetic demo world for offline demos and tests.

## 10. Alternatives considered

| Alternative | Chosen instead | Why |
|---|---|---|
| Per-chain browser scouts | Web-search price agents + Kroger API; a generic store-browser agent, opt-in | Covers every store with no site-specific code; large chains withhold prices from automated browsers (ADR-015, ADR-029, ADR-033) |
| A separate intent-router node | One structured `understand` call per turn | Fewer calls, same accuracy on our cases (ADR-011, ADR-012) |
| One thread per trip | One thread per user with a trip lifecycle | Simpler; receipts close trips |
| Profile in the LangGraph Store | Profile in SQLite; Store for preferences | Profiles need validation and an audit trail |
| An LLM planning the trip | Exact solver; the LLM understands and explains | E1: LLM-only plans broke trip rules 16.7% of the time |
| An encoder judge or the Decisions API | LLM judge, sampled | Reasoning-heavy, low volume; the Decisions API was not available to the project's key (ADR-032) |
| LiteLLM or a hosted gateway | Own LLM gateway | One less dependency; policies shown in code rather than configured (ADR-027) |
| APScheduler | A daily CLI loop (`cartroute scheduler`) | One job, no extra dependency |

## 11. Not built

- **One sandboxed container per session.** Agents run in the app container; isolation comes from the gateways (no keys in the app, tool allow-list, budgets).
- **Store-browser prices on by default:** built, opt-in, because large chains withhold prices from automated browsers (ADR-033).
- **A dynamic model router.** Models are pinned per role.
- **Self-hosted model serving (vLLM).** Hosted models, pinned per role.
