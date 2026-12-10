# AGENTS.md

Guidance for AI coding agents (Claude Code, Codex, Cursor and others) and human contributors. This file is the harness-neutral source of truth; `CLAUDE.md` imports it.

## What this repo is
**CartRoute** is a chat-first, card-aware grocery trip planner.

- The shopper says what they want (items, quantities, the day, how many stores, how far) in one chat, typed or spoken.
- OpenStreetMap finds the grocery stores in the radius; one price agent per store brand prices the list in parallel, each price cited to its source.
- An exact solver (not the LLM) returns the itinerary: which stores in which order, what to buy at each, and which card to pay with, minimising total cost including travel.
- It remembers the shopper: preferences (stated and learned from receipts), purchase history, cards and memberships.
- Stack: Python 3.12, LangGraph, OpenAI models, Streamlit, SQLite; optional deploy mode with an LLM gateway and an MCP gateway.

The project is feature-complete and maintained. Start with [`docs/README.md`](docs/README.md), the documentation hub.

**Read first:**
- [`docs/HLD.md`](docs/HLD.md): the high-level design; [`docs/architecture/`](docs/architecture/README.md): one page per component.
- [`docs/LLD.md`](docs/LLD.md): the low-level design (models, state, schemas, interfaces).
- [`docs/DECISIONS.md`](docs/DECISIONS.md): why things are the way they are (ADR-n). Don't reverse an ADR without a new one.
- [`docs/FAILURE_LOG.md`](docs/FAILURE_LOG.md): what already went wrong, so you don't repeat it.

## Working conventions
1. **Small, verified changes.** Larger changes land through a PR that uses the template in `.github/`; small, verified fixes (lint, tests and CI green) may go straight to `main`.
2. **Branches and commits describe functionality.** Branch names `feat/<capability>`, `fix/<problem>`, `docs/<topic>`. Conventional commit messages that say what the system can now do, e.g. `feat(solver): exact multi-store planner with card rewards`.
3. **Baseline before complexity.** A new component must beat a simpler one on a measurement, or carry a stated reason in an ADR.
4. **Verification before review.** Run `make lint test` and the relevant `make demo-*` or eval command. For non-trivial logic add an *independent* check (as the solver has brute-force and MILP verifiers), not only example-based tests.
5. **Record what you learn.** Behaviour changes update the docs that describe them; failures go in `docs/FAILURE_LOG.md`; non-obvious choices get an ADR.

## Codebase map for agents
| Concern | Code | Explained in | Guarded by |
|---|---|---|---|
| Planner graph (understand → confirm → plan), trip lifecycle | `src/cartroute/agents/shopping.py` | `docs/architecture/planner.md` | `tests/test_shopping_planner.py`, `test_research_and_multiturn.py` |
| Store discovery, brand ranking, price agents, source order, cache | `src/cartroute/data/discovery.py`, `agents/market.py`, `agents/store_browser.py` | `docs/architecture/price-agents.md` | `test_market.py`, `test_market_location.py`, `test_price_sources.py`, `test_store_browser.py` |
| Solver, rules engine, travel, verifiers | `src/cartroute/solver/` | `docs/architecture/solver.md` | `test_solver.py`, `test_rules_and_travel.py`, `make verify` |
| Memory: thread, compaction, preferences, purchase history | `memory/compaction.py`, `memory/history.py`, `graph/chat_graph.py`, `ui/state.py` | `docs/architecture/memory.md` | `test_compaction_e3.py`, `test_receipts_memory.py` |
| Receipts and retrieval | `agents/receipts.py`, `agents/retrieval.py` | `docs/architecture/receipts.md` | `test_receipts_memory.py`, `test_retrieval.py` |
| Onboarding and card research | `agents/onboarding.py`, `agents/offers.py` | `docs/architecture/card-research.md` | `test_accounts_onboarding.py`, `test_offers_and_profile_data.py` |
| Gateways and MCP | `src/cartroute/gateways/`, `deploy/` | `docs/architecture/gateways.md` | `test_gateways.py`, `cartroute mcp-pin --check` in CI |
| Monitoring, tracing, scheduler | `monitoring.py`, `observability.py`, `scheduler.py` | `docs/architecture/observability.md` | `test_monitoring.py`, `test_voice_and_tracing.py`, `test_scheduler.py` |
| Security: trust boundary, PII, injection | `security.py`, validation in `agents/market.py` | `docs/architecture/security.md` | `test_security.py`, `test_injection_fixes.py`, `test_guards_and_factories.py` |
| Evaluations and run folders | `src/cartroute/evals/` | `docs/architecture/evaluation.md` | `test_evals.py`, `test_e1_e2.py`, `test_judge.py`, `make check-runs` |
| Web app | `src/cartroute/ui/` | `docs/USER_GUIDE.md` | `test_ui_pages.py` |
| Models and config | `llm.py`, `config.py`, `config/` | `docs/LLD.md` | `test_model_bakeoff.py`, `test_cli.py` |

## How to make a change
1. Find the concern in the map above; read its architecture page and the relevant ADRs.
2. Write or update the test first; keep offline tests offline (the fake model is the default).
3. Make the change. Keep business rules and arithmetic in code, never in a prompt.
4. Run `make lint test`; for the solver also `make verify`; for evals `make check-runs`.
5. If behaviour changed: update the architecture page, `docs/LLD.md`, `docs/USER_GUIDE.md` and `README.md` where they describe it.
6. If a run produced reported numbers: commit the run folder and regenerate `RESULTS.md` with `uv run cartroute results`.
7. Commit with a conventional message; open a PR for anything larger than a fix.

## Hard rules
- **Never fabricate evaluation data.**
  - Every price, receipt and label under `data/` carries `source` and `captured_at`.
  - Synthetic data is allowed only in `tests/` and `examples/demo_world/`.
    - It must be marked: `synthetic: true` on profiles and lists, `source: synthetic` on price rows.
    - The loaders propagate this flag, and run folders record `any_synthetic`.
  - LLM-generated test scenarios must be labelled as such, and must never be reported as real user data.
- **Every reported metric** must come from a run folder in `runs/<timestamp>/`. The run folder records the git SHA, config and model IDs.
- **No secrets in git.** Keys live in `.env` (and generated `deploy/env/*.env`, git-ignored); only `.env.example` is committed. In aws mode the app container holds no provider keys: OpenAI only via the LLM gateway, tools only via the MCP gateway. Card data is **metadata only**: issuer, name and reward rules. Never store card numbers.
- **Raw receipts are PII.**
  - Raw receipts (`data/receipts/raw/`) are git-ignored.
  - Commit only redacted, structured extractions.
- **Trust boundary.** Web page, receipt and email content stays inside sub-agents. Only Pydantic-validated rows cross into the planner. Never pass raw HTML or receipt text into the planner's prompt.
- **The LLM never does the arithmetic.** Prices, totals, savings and card choice come from the solver and rules engine. LLM explanations must cite only solver output.
- **Don't scrape at volume.** Price agents (and any future browser scouts) run at human pace, for personal use only; prices come from the store's own site, then delivery apps (ADR-029).

## Layout
```
src/cartroute/
  domain/     Pydantic models (Product, Store, Chain, Card, RewardRule, PriceObservation, PlanRequest, Plan)
  solver/     rules engine, travel, price selection, exact solver, independent verifiers (brute force, MILP)
  data/       world loaders + list resolution, price providers (snapshot, receipts, Kroger), OSM discovery
  graph/      LangGraph graphs, state, checkpointer wiring
  evals/      run-folder harness, experiments (E0–E3, retrieval ablation, card research, security, sweep, judge)
  accounts/   local accounts (hashed passwords), user profiles (SQLite)
  agents/     onboarding, card-offers research, live market (price agents), planner, receipts, retrieval
  memory/     purchase history, preferences (LangGraph Store), compaction with a memory writer
  ui/         Streamlit web app
  llm.py      model factory (offline fake model by default; OpenAI when configured)
  observability.py  LangSmith tracing (agent address, PII-masked spans)
  monitoring.py     run records, online evals, metrics, alarms (monitoring.sqlite)
  gateways/   deploy mode: LLM gateway, MCP gateway, MCP tool server, app-side MCP client, tokens, policies
  cli_platform.py   serve / platform-check / mcp-pin commands
  scheduler.py      daily trip re-pricing and card re-research (also checks alarms)
  security.py       PII redaction, card-number guard
  voice.py          speech-to-text input
  cli.py      `cartroute <command>` entry point
config/       chains.yaml (real chain policies), model_prices.yaml (LLM list prices), mcp_tool_pins.json (reviewed MCP tool definitions) + examples/ (templates for private config)
deploy/       Dockerfile, compose.yaml (edge, app, scheduler, llm-gateway, mcp-gateway, mcp-tools), nginx/, make_env.py, local_stack.py, aws/README.md (Lightsail runbook)
examples/     demo_world/ — SYNTHETIC end-to-end fixture
data/         real, dated data (see data/README.md); data/private/ and raw receipts are git-ignored
runs/         experiment outputs (meta.json, results.jsonl, summary.md)
tests/        pytest; fixtures/recorded/ holds real third-party responses, with attribution
docs/         README (hub), HLD (+ hld.html), LLD + lld/, architecture/, DECISIONS (ADRs), FAILURE_LOG, REPORT, USER_GUIDE, reference/
```

## Commands
| Command | What it does |
|---|---|
| `make setup` | `uv sync --extra browser` (Playwright for the store-browser price agent; it drives your installed Chrome) |
| `make app` | web app at http://localhost:8501 |
| `make test` | pytest |
| `make lint` | ruff check + format check |
| `make format` | auto-format |
| `make demo-plan` | plan trips on the synthetic demo world, with optimality checks |
| `make demo-chat` | scripted offline chat, with a persisted thread |
| `make demo-shop` | scripted offline planner chat: log items, plan, confirm, edit and re-plan |
| `make verify` | solver vs brute force vs MILP |
| `make e0` | baseline experiment on the demo world → `.cartroute/runs/`; `make e0 REAL=1` → `runs/` |
| `make e0-snapshot` | E0 baselines (best single store, nearest store, greedy per-item cheapest) vs the exact solver on the newest REAL-price market snapshot (synthetic lists) → `runs/synthetic/`; `SNAPSHOT=path` |
| `make verify-snapshot` | solver vs brute force (with travel) and MILP (travel-free) on the newest market snapshot, every list × max_stops → `runs/synthetic/` |
| `make lists` | list the demo world's shopping lists |
| `make check-runs` | reject run folders that aren't reportable (`runs/synthetic/` may hold labelled synthetic runs) |
| `make security` | LIVE prompt-injection suite (synthetic attacks, real models) → `runs/synthetic/`; `ENV=path/to/.env`; `cartroute security --sample 0.25 --gate` is what the `live-evals` CI workflow runs |
| `make sweep` | λ (stop penalty) / μ (mile cost) sweep with the exact solver on the demo world and every real market snapshot (JSON or world dir) → `runs/synthetic/` |
| `make discover LAT= LON= RADIUS=` | live OSM store discovery |
| `make stack-local` | deploy mode without Docker (tool server, both gateways, app on :8502) |
| `make stack-env` / `stack-up` / `stack-check` / `stack-logs` / `stack-down` | deploy mode with Docker (six containers on :80); never deploys anywhere |
| `make mcp-pin` | re-pin MCP tool definitions after review; CI runs `cartroute mcp-pin --check` |
| `make monitor` | metrics, online evals and alarms from the run records (`HOURS=24`); exits 1 when an alarm fires |
| `make retrieval-ablation` / `make review-labels` | receipt-line → item retrieval ablation (LIVE) / human review of AI-drafted labels |
| `make eval-cards` | LIVE card-research eval against the issuer gold set |
| `make import-receipts USER_NAME=u` | load structured receipts into a user's purchase history |
| `make scheduler` | refresh planned trips and stale card rates once (LIVE) |
| `make e3` | LIVE E3: full history vs compaction + memory → `runs/synthetic/` |
| `uv run cartroute results` | regenerate RESULTS.md from run folders |
| `make record-market` | LIVE: freeze a real-price market scan (Bellevue, 5 mi, 10 brands) for E1/E2 → `evals/datasets/real/market_snapshots/`; `ENV=path/to/.env` |
| `make price-sources` | LIVE: price 5 staples at every brand within 5 mi with an empty cache; reports source and store tie per store → `runs/synthetic/` |
| `CARTROUTE_STORE_BROWSER=1 make price-sources` | same scan with the opt-in store-browser price agent (chain's own site, store selected, robots.txt honoured; ADR-033); `CARTROUTE_BROWSER_CDP_URL` = remote browser |
| `make price-quality` | error coding, stability and store accuracy over all price-sources runs (offline) → `runs/synthetic/` |
| `make golden` | LIVE: golden request set (message → intent, items, trip fields) × 3 repeats → `runs/synthetic/` |
| `make e1` / `make e2` | LIVE E1 (LLM-only vs exact solver, replayed snapshot) / E2 (multi-agent vs single agent, 20% fault injection) → `runs/synthetic/` (lists are synthetic) |

The CLI itself: `uv run cartroute --help`.

## Definition of done for any task
- Tests pass locally and in CI.
- No new lint errors.
- Docs are updated where behaviour changed.
- The checklist in the PR template is ticked.
