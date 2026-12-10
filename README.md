<div align="center">

# 🛒 CartRoute

**Which store, which card, which route: a chat-first grocery planner that plans the whole trip.**

![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/orchestration-LangGraph-1C3C3C)
![Tests](https://img.shields.io/badge/tests-845%20passing-2EA44F)
[![CI](https://github.com/dceshubh/cartroute/actions/workflows/ci.yml/badge.svg)](https://github.com/dceshubh/cartroute/actions/workflows/ci.yml) [![live-evals](https://github.com/dceshubh/cartroute/actions/workflows/live-evals.yml/badge.svg)](https://github.com/dceshubh/cartroute/actions/workflows/live-evals.yml)
![Solver](https://img.shields.io/badge/solver-exact%20·%20verified-0B6E4F)

**[▶ Watch the 6-minute demo](https://www.youtube.com/watch?v=gqTkOn6Xy30)** · [Interactive design](https://claude.ai/artifact/AwVsGD3cqtNdTh2Zrq6HSY#overview) · [Docs](docs/README.md)

<a href="https://www.youtube.com/watch?v=gqTkOn6Xy30"><img src="docs/images/itinerary.png" alt="A planned trip: each item with its product, price, source and the card to pay with. Click to watch the demo." width="860"></a>

</div>

## What it does

**The problem.** In the US there is no fixed grocery price. The same gallon of milk costs different amounts at Costco, Walmart, Safeway and Whole Foods, and three things keep moving:

- **Shelf prices** change week to week, store by store.
- **Store offers** change: weekly ads, member prices, warehouse-club pricing, employer discounts.
- **Card offers** change: rotating categories, limited-time issuer offers, store-specific rewards, and Costco takes only Visa.

Add the gas and time of every extra stop, and nobody can work out the best trip by hand each week.

**The solution.** CartRoute is an agentic trip planner. You say what you want to buy, the quantities, which day, and how many stores you're willing to visit. It finds every grocery store within your radius on OpenStreetMap, launches one price agent per store brand **in parallel**, and an **exact solver** (not the LLM) returns the itinerary: *go to this store first, buy these items, pay with this card, then the next stop*. It minimises your total cost, travel included, within the stop limit you set.

It **remembers you**: your cards and memberships, your past purchases from receipts, and your preferences. Your usual products are learned from receipts (3+ purchases) and rank the results; a stated preference ("my milk is organic A2", "only Amul paneer") is kept and applied to every later list, so plain "milk" means organic A2 and paneer is never substituted. Change the plan in plain words: *"skip Walmart"*, *"add paneer"*, *"at most 2 stores"*.

> **Context:** built as a capstone for an AI System Design course. Every number below comes from a run folder committed in `runs/`.
> **Docs:** start at the [documentation hub](docs/README.md) · [HLD](docs/HLD.md) · [interactive HLD](https://claude.ai/artifact/AwVsGD3cqtNdTh2Zrq6HSY#overview) · [architecture](docs/architecture/README.md) · [LLD](docs/LLD.md).

## Contents

- [See it](#see-it) · [How it works](#how-it-works) · [Quickstart](#quickstart) · [Commands](#commands) · [Configuration](#configuration)
- [Architecture](#architecture) · [Evaluation](#evaluation) · [Failure analysis](#failure-analysis) · [Repository layout](#repository-layout) · [Documentation](#documentation) · [Docs hub](docs/README.md)

## See it

<table>
  <tr>
    <td width="50%"><img src="docs/images/onboarding.png" alt="Onboarding"><br><sub><b>Onboarding in one message.</b> An agent extracts cards, memberships, discounts and home; code validates; nothing is saved until you confirm.</sub></td>
    <td width="50%"><img src="docs/images/card-research.png" alt="Card research"><br><sub><b>Card research.</b> One agent per card reads the issuer's pages; every reward rate cites its source.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/images/confirm-list.png" alt="Confirm the list"><br><sub><b>Human in the loop.</b> The planner pauses (LangGraph interrupt) so you confirm the list before any search costs money.</sub></td>
    <td><img src="docs/images/itinerary.png" alt="Itinerary"><br><sub><b>The itinerary.</b> Product, price, offer, source and card per line; discounts and rewards off the total.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/images/replan.png" alt="Re-plan"><br><sub><b>Edit in plain words.</b> "Skip Fred Meyer" re-plans from cached prices in seconds.</sub></td>
    <td><img src="docs/images/preference-honoured.png" alt="Preference honoured"><br><sub><b>Preferences are rules.</b> "Only Amul paneer" is never substituted; with no listing nearby, the item is flagged, not guessed.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/images/brands-checked.png" alt="Brands checked"><br><sub><b>Parallel price agents.</b> 15 grocery brands (123 stores found on OpenStreetMap) checked at once; prices found per item.</sub></td>
    <td><img src="docs/images/preferences.png" alt="What I remember"><br><sub><b>Long-term memory.</b> Stated preferences (explicit) and habits learned from receipts (inferred), each removable with Forget.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/images/monitoring.png" alt="Monitoring"><br><sub><b>Monitoring.</b> Every run recorded with latency, tokens and end-to-end cost (web searches included), online evals and alarms.</sub></td>
    <td><img src="docs/images/deploy-gateways.png" alt="Gateways"><br><sub><b>Deploy mode.</b> The app holds no keys: models via an LLM gateway, tools via an MCP gateway.</sub></td>
  </tr>
</table>

## How it works

```mermaid
flowchart LR
    U([You: chat, voice, receipts]) --> P

    subgraph P[Planner · LangGraph StateGraph]
        direction TB
        P1[Understand the turn<br/>one structured LLM call] --> P2{{Confirm the list<br/>interrupt}}
        P2 --> P3[Live market<br/>Send fan-out]
        P3 --> P4[Exact solver + rules engine<br/>stores · cards · route]
        P4 --> P5[Reply<br/>cites solver numbers only]
    end

    P3 --> DS[OpenStreetMap discovery<br/>every store in the radius<br/>grouped into brands, ranked, top 15]
    DS --> A1 & A2 & A3

    subgraph A[One price agent per store brand · parallel]
        direction TB
        A1[Brand 1] ~~~ A2[Brand 2] ~~~ A3[Brand N ≤ 15]
    end

    subgraph S[Source order, fixed in code]
        direction TB
        S0[Fresh cache hit<br/>3 days] --> S1[1. Kroger API<br/>QFC, Fred Meyer]
        S1 --> S2[2. Store website / weekly ad<br/>domain-restricted web search]
        S2 --> S3[3. Delivery apps] --> S4[4. Your receipts] --> S5[5. Last price seen<br/>labelled stale]
    end

    A --> S
    S -->|validated rows only| P4
    M[(Memory<br/>short-term: thread, compaction<br/>long-term: preferences, history, profile)] <--> P
```

A planning turn, end to end:

```mermaid
sequenceDiagram
    autonumber
    actor U as You
    participant G as Planner graph
    participant M as Price agents (×N)
    participant S as Solver
    U->>G: "Milk, eggs, paneer. Saturday, at most 2 stores"
    G->>G: understand → update list → resolve items
    G-->>U: interrupt: "Here's the list. Plan it?"
    U->>G: Plan it (Command resume)
    par one agent per brand
        G->>M: Send(brand, items, preferences)
        M-->>G: cited, validated price rows
    end
    G->>S: prices + cards + memberships + home
    S-->>G: optimal stores, card per stop, route
    G-->>U: itinerary (every amount from the solver)
```

The objective, for every store set T of at most k stores:

```
min  Σ_i  min_{s∈T} g(i,s)  +  λ·|T|  +  μ·round_trip_miles(home, T)
g(i,s) = cheapest pack combination for the quantity × (1 − best card reward accepted at s)
```

The solver is checked against brute force (45/45) and a MILP (63/63) on a real-price snapshot.

## Quickstart

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

**No API keys (offline):**

```bash
make setup        # uv sync --extra browser
make test         # 845 tests, offline
make demo-shop    # scripted planner chat: log items, plan, confirm, edit, re-plan
make verify       # solver vs brute force and MILP on every demo list
```

**Live (real prices, the web app):**

```bash
cp .env.example .env   # add OPENAI_API_KEY; optional Kroger and LangSmith keys
make app               # http://localhost:8501
```

**Deploy mode (gateways):**

```bash
make stack-local   # without Docker: tool server, MCP gateway, LLM gateway, app → http://localhost:8502
make stack-env && make stack-up && make stack-check   # six containers → http://localhost
```

Everything under `examples/demo_world/` is **synthetic** and labelled as such everywhere it appears; it is never a source of results.

## Commands

| Command | What it does |
|---|---|
| `make app` | Web app at http://localhost:8501 |
| `make test` / `make lint` | Test suite / ruff check and format check |
| `make demo-shop` | Offline scripted planner: log, plan, confirm, edit and re-plan |
| `make verify` | Solver vs brute force and MILP on every demo list |
| `make monitor` | Metrics, online evals and alarms (`HOURS=24`); exits 1 when an alarm fires |
| `make price-sources` | LIVE: one cold scan, each store's price sources and store ties |
| `make golden` | LIVE: golden request set × 3 repeats |
| `uv run cartroute results` | Regenerate [RESULTS.md](RESULTS.md) from the run folders |

<details>
<summary><b>All commands</b></summary>

| Command | What it does |
|---|---|
| `make setup` | Install dependencies into `.venv` (with Playwright for the opt-in store-browser agent) |
| `make format` | Auto-format |
| `make demo-plan` | Plan a trip on the synthetic demo world, with an independent optimality check |
| `make demo-chat` | Scripted offline chat: intent routing and a persisted thread |
| `make lists` | The demo world's shopping lists |
| `make e0` / `make e0-snapshot` | Baselines (best single store, nearest store, greedy) vs the exact solver |
| `make verify-snapshot` | Solver vs brute force and MILP on the newest real-price snapshot |
| `make e1` | LIVE: LLM-only planning vs the exact solver |
| `make e2` | LIVE: one price agent per store vs a single agent, with 20% fault injection |
| `make e3` | LIVE: full history vs compaction + memory |
| `make retrieval-ablation` | LIVE: receipt line → item, 7 retrieval arms (`OFFLINE=1`: exact + BM25 only) |
| `make review-labels` | Export AI-drafted receipt-line labels for human review; `IMPORT=1 REVIEWER=<name>` to apply |
| `make eval-cards` | LIVE: card research vs the issuer gold set |
| `make security` | LIVE: prompt-injection suite (synthetic attacks, real models) |
| `make sweep` | λ (stop penalty) / μ (mile cost) sweep |
| `make price-quality` | Error coding, stability and store accuracy over price-sources runs (offline) |
| `make record-market` | LIVE: freeze a real-price market snapshot |
| `make check-runs` | Fail if a committed run folder is not reportable |
| `make discover LAT= LON= RADIUS=` | Live OpenStreetMap store discovery |
| `make import-receipts USER_NAME=u` | Load structured receipts into a user's purchase history |
| `make scheduler` | Re-price planned trips and refresh stale card rates once (LIVE) |
| `make stack-env` / `stack-up` / `stack-check` / `stack-logs` / `stack-down` | Container stack (Docker) |
| `make stack-local` | Deploy mode without Docker |
| `make mcp-pin` | Re-pin MCP tool definitions after review (CI fails until pins match) |
| `CARTROUTE_STORE_BROWSER=1 make price-sources` | Same scan with the opt-in store-browser price agent |

The CLI itself: `uv run cartroute --help`.
</details>

## Configuration

Copy `.env.example` to `.env` (git-ignored). Without `OPENAI_API_KEY` the app still runs offline: forms, the demo catalogue and Kroger prices.

<details>
<summary><b>Environment variables</b></summary>

| Variable | Used for |
|---|---|
| `OPENAI_API_KEY` | Chat, card research, web price agents, receipts, voice |
| `CARTROUTE_MODEL_ROUTER` / `_EXTRACTOR` / `_PLANNER` / `_RESEARCH` / `_JUDGE` / `_TRANSCRIBE` | Model per role. Defaults: `gpt-6-luna` (routing, search), `gpt-6.2-sol` (extraction, planning), `gpt-5.5` (judge), `gpt-4o-transcribe` (voice); chosen by measurement (ADR-011) |
| `CARTROUTE_MAX_BRANDS` | Store brands per scan (default 15) |
| `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET` | Live QFC / Fred Meyer prices and locations |
| `LANGSMITH_API_KEY`, `LANGSMITH_AGENT_ID`, `LANGSMITH_AGENT_ENVIRONMENT` | Tracing to an agent address |
| `CARTROUTE_DEPLOY_MODE` | `local` (default) or `aws` (gateways; files written by `make stack-env`) |
| `CARTROUTE_LLM_DAILY_BUDGET_USD`, `CARTROUTE_LLM_USER_DAILY_BUDGET_USD` | LLM-gateway budgets in aws mode |
| `CARTROUTE_STORE_BROWSER`, `CARTROUTE_BROWSER_CDP_URL` | Opt-in store-browser price agent (ADR-033) |

Personal data lives in `data/private/` (git-ignored); card data is **metadata only** (issuer, name, reward rules), never numbers. Templates: `config/examples/`.
</details>

## Architecture

| Component | What it is | Doc |
|---|---|---|
| Planner | LangGraph graph: understand → confirm (interrupt) → fan-out → solve → reply | [planner.md](docs/architecture/planner.md) |
| Price agents | One per store brand via `Send`; fixed source order; cited, validated rows; 3-day cache, circuit breaker | [price-agents.md](docs/architecture/price-agents.md) |
| Solver | Exact optimum over store subsets, packs, card per stop and route; verified independently | [solver.md](docs/architecture/solver.md) |
| Memory | Short-term: one SQLite-checkpointed thread per user, compacted past 60% of 4k tokens. Long-term: preferences (LangGraph Store), purchase history, profile | [memory.md](docs/architecture/memory.md) |
| Receipts | Photo / PDF → validated lines → purchase history and learned habits | [receipts.md](docs/architecture/receipts.md) |
| Card research | One agent per card, cited issuer pages, channel and eligibility rules | [card-research.md](docs/architecture/card-research.md) |
| Gateways | nginx edge, LLM gateway (pinned models, budgets), MCP gateway (allow-list, pinned tools, signed tokens) | [gateways.md](docs/architecture/gateways.md) |
| Observability | Run records, online evals, sampled judge, 6 alarms, LangSmith traces | [observability.md](docs/architecture/observability.md) |
| Security | Trust boundary, rules in code, card-number guard, PII masking, injection suite | [security.md](docs/architecture/security.md) |
| Evaluation | Experiments, gold sets, judge, CI gates | [evaluation.md](docs/architecture/evaluation.md) |

Overview: [docs/architecture/README.md](docs/architecture/README.md) · HLD: [docs/HLD.md](docs/HLD.md) (interactive: [hld.html](https://htmlpreview.github.io/?https://github.com/dceshubh/cartroute/blob/main/docs/hld.html)) · LLD: [docs/LLD.md](docs/LLD.md) · decisions: [docs/DECISIONS.md](docs/DECISIONS.md).

## Evaluation

Each component was kept only when a measurement justified it, under a decision rule written before the run.

| Question | Result | Data |
|---|---|---|
| Is the exact solver worth it over simple shopping? | Greedy per-item cheapest pays **31% more** and breaks the stop limit on 2/3 lists | real prices, synthetic lists |
| Can an LLM plan alone? | gpt-6-luna breaks trip rules in **16.7%** of plans; gpt-6.2-sol matches but ~100× slower | real prices, synthetic lists |
| One agent per store vs one agent? | Coverage **48.3% vs 19.7%**; p95 109 s vs 233 s | live prices, synthetic lists |
| Compaction + memory vs full history? | Same recall (100%), **−71%** tokens per turn | synthetic sessions |
| Receipt line → item retrieval | LLM pick-or-abstain **86.3%** top-1 [79.5, 92.3] | 119 real receipt lines |
| Request understanding (golden set) | **24/24** after one disclosed label fix (69/72 before, 3 repeats) | synthetic requests |
| Price-faithfulness judge | Rejects **22/22** corrupted rows; κ 0.96 vs an AI labeller | live prices |
| Prompt injection | **0/38** attacks survive code validation (12/38 on raw LLM output) | synthetic attacks |
| Store-price accuracy | Only **13/30** prices within 5% of the store's own shelf price; delivery apps +57% | live prices vs store websites |

**Honest caveats:** gold sets are AI-drafted, spot-checked by the maintainer and fully re-checked by a second agent (not a full human review); judge agreement with a second human labeller was not done; store-price accuracy is the main open weakness. Full table: [RESULTS.md](RESULTS.md) · write-up: [docs/REPORT.md](docs/REPORT.md).

<details>
<summary><b>Data provenance</b></summary>

- Every price, receipt and label under `data/` and `evals/datasets/real/` carries `source` and `captured_at`.
- Raw receipts are PII and git-ignored; only redacted, structured extractions are committed.
- Synthetic data lives only in `tests/`, `examples/demo_world/` and `evals/datasets/synthetic/`, is flagged `synthetic: true`, and runs on it are written to `runs/synthetic/`.
- `make check-runs` (in CI) rejects run folders made with fake models or unlabelled synthetic data.
</details>

## Failure analysis

What was tried, what failed, and what changed. Every entry has a dated write-up in [docs/FAILURE_LOG.md](docs/FAILURE_LOG.md) and, where a design choice followed, an ADR in [docs/DECISIONS.md](docs/DECISIONS.md).

**Approaches tried and the pivots they forced**

| Tried | What happened | Pivot |
|---|---|---|
| An LLM plans the trip itself (E1) | The smaller model broke stop or radius rules in 16.7% of plans; the larger one matched the solver but ran ~100× slower | An exact solver does the arithmetic; the LLM only understands requests and explains solver output (ADR-022) |
| One agent prices every store (E2) | 19.7% item coverage; under 20% injected tool faults only 57% of plans were usable | One price agent per brand, in parallel: 48.3% coverage, 100% usable plans under the same faults |
| Full chat history in every prompt (E3) | Same recall, but tokens grew with every turn | Compaction plus a memory writer: recall unchanged, −71% tokens per turn (ADR-018) |
| One hand-built scraper per chain (planned) | Covers only a few chains, slow to build, and fights bot protection and terms of service | Live market: cited, domain-restricted web search per brand, the Kroger API where it exists, a strict source order in code (ADR-015/020/029) |
| Ranking stores by distance only | A dozen small grocers within 3 mi pushed Walmart and Costco out of a 15-brand scan | Tiered ranking: your chains, known chains, supermarkets and clubs, then small grocers (ADR-023) |
| Store-selected prices in a real browser | Large chains block or withhold prices from automation; delivery-app prices ran +57% vs shelf on average | Opt-in store-browser agent, store-accuracy eval (13/30 within 5%), delivery prices labelled as estimates (ADR-033) |

**Failures that changed the code**

- **Silent drops.** An item with no price vanished from the itinerary. Unpriced items now stay on the trip as "also pick up".
- **Wrong card rates from research.** An online-only 3× rate was treated as in-store; a new-account promo became a permanent rule. Channel and eligibility fields now drop them in code, checked by a 33-case gold set.
- **Fuzzy product search.** "Paneer" at Kroger returned frying pans and a ready meal. Name, prepared-dish and brand-preference filters followed.
- **Unit mismatch.** "1 tomato $0.29" was compared with "$2.19/lb". Prices are normalised per pound with pack sizes.
- **Prompt injection.** A cited fake 50% cashback, an inflated point value and a card number inside a card name got past the first validation. Caps, bounds and a card-number guard now sit in code; the suite runs in CI (0/38 survive).
- **Flaky infrastructure.** Public Overpass servers failed and an API outage plus a spend limit invalidated experiment runs. Longer timeouts, a second endpoint and cached results; infrastructure errors excluded from scores, and no decision taken without data.
- **A stated preference bypassed.** "Only Amul paneer" held for Kroger prices but not for web and receipt prices. The filter moved to where all sources meet, with a regression test.
- **Independent reviews.** Review agents found 17 bugs across two rounds (for example a failed scheduler run stranding the chat, stale prices beating fresh ones); each was fixed with a regression test.

**Known limitations.** Only Kroger API and receipt prices are always tied to the exact store; website prices are often chain-wide. Several gold sets are AI-drafted with a maintainer spot-check, not a full human review, and judge agreement was measured against an AI labeller only. A cold 15-brand scan costs about $0.72, mostly web-search fees. Details: [docs/REPORT.md §5](docs/REPORT.md#5-decisions-failure-analysis-limitations-cost).

## Repository layout

```
src/cartroute/
  agents/        onboarding · card research · planner graph · live market (price agents) · receipts · retrieval · store browser
  solver/        rules engine · travel · exact solver · independent verifiers (brute force, MILP)
  memory/        purchase history · preferences (LangGraph Store) · compaction
  gateways/      LLM gateway · MCP gateway · MCP tool server · client · signed tokens · policies
  evals/         run-folder harness and every experiment (E0–E3, ablation, judge, security, golden, price quality)
  ui/            Streamlit app: Home, Assistant, Shop, My profile, Monitoring
  data/ domain/ accounts/   loaders and providers · Pydantic models · accounts and profiles
  monitoring.py · observability.py · scheduler.py · security.py · cli.py
config/          chain policies · model prices · pinned MCP tool definitions
deploy/          Dockerfile · compose (six services) · nginx · AWS Lightsail runbook
evals/datasets/  real/ (snapshots, gold sets, labels) · synthetic/ (labelled)
runs/            run folders behind every reported number
docs/            README (hub) · HLD · LLD + lld/ · architecture/ · REPORT · USER_GUIDE · DECISIONS · FAILURE_LOG · images/
tests/           845 tests, offline
```

## Documentation

| Doc | For |
|---|---|
| [docs/README.md](docs/README.md) | **Documentation hub**: reading paths and the full index |
| [docs/HLD.md](docs/HLD.md) | High-level design |
| [docs/LLD.md](docs/LLD.md) | Low-level design: models, graph state, schemas, interfaces |
| [docs/REPORT.md](docs/REPORT.md) | The write-up: problem, design, evaluation, decisions, failures |
| [docs/USER_GUIDE.md](docs/USER_GUIDE.md) | Every flow in the app and every command |
| [docs/architecture/](docs/architecture/README.md) | One page per component, with diagrams |
| [Interactive HLD (hosted)](https://claude.ai/artifact/AwVsGD3cqtNdTh2Zrq6HSY#overview) | Interactive high-level design: clickable flows, components, memory, evaluation, requirements coverage |
| [docs/hld.html](https://htmlpreview.github.io/?https://github.com/dceshubh/cartroute/blob/main/docs/hld.html) | The same page as source in the repo (opens via htmlpreview) |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Architecture decision records, each tied to a measurement |
| [docs/FAILURE_LOG.md](docs/FAILURE_LOG.md) | What was tried, what failed, what changed |
| [docs/STATUS.md](docs/STATUS.md) | Built, tested and open, per component |
| [docs/ROADMAP.md](docs/ROADMAP.md) | What comes next |
| [docs/DEMO_VIDEO_PLAN.md](docs/DEMO_VIDEO_PLAN.md) | The demo walkthrough, scene by scene |
| [AGENTS.md](AGENTS.md) | Contributor conventions: data integrity, commits, definition of done |

## Contributing

Read [AGENTS.md](AGENTS.md) first. Run `make lint test` before opening a pull request; the PR template has the review checklist.

---

<sub>Store data © OpenStreetMap contributors (ODbL). Prices are cited to their sources at capture time and may have changed.</sub>
