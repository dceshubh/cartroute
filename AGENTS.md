# AGENTS.md

Guidance for AI coding agents (Claude Code, Codex, Cursor, and others) and human contributors working in this repository. This file is the harness-neutral source of truth. `CLAUDE.md` imports it.

## What this repo is
**CartRoute** is a chat-first, card-aware grocery planning agent, built as an individual capstone for the AI System Design cohort (Nov 2026).

- The user logs grocery items in a single chat and asks for a trip ("shopping Saturday, ≤3 stores, 15 mi").
- The system returns an itinerary: which store to buy each item at, and which card to pay with.
- It learns from receipts the user uploads.
- Stack: LangGraph (Python 3.12) with OpenAI models. A deterministic solver does the optimization.

**Read first:**
- `docs/PLAN.md`: the phased plan. **Work only on the current phase.**
- `docs/HLD.md` and `docs/hld.html`: the architecture.
- `docs/reference/capstone_spec.txt`: the grading spec.
- `docs/reference/design_doc_submitted.pdf`: the approved scope.

## Working agreement (phase-gated)
1. **One phase at a time.** Don't start phase N+1 work until the phase N PR is reviewed and merged by the maintainer.
2. **Every phase PR includes:**
   - code
   - tests
   - a `make` demo target that shows the new functionality, named after what it does (e.g. `demo-plan`)
   - updated `docs/FAILURE_LOG.md`, recording what was tried, what failed, and what changed
   - ADRs in `docs/DECISIONS.md` for non-obvious choices
3. **Baseline before complexity.** Deterministic version first, then single agent, then multi-agent. Each added component must be justified by a measured result or a stated reason in an ADR.
4. **Branches and commits describe functionality, not the plan's phase numbers.**
   - Branch names: `feat/<capability>`, `fix/<problem>`, `docs/<topic>`.
   - Commit messages use conventional style and say what the system can now do, e.g. `feat(solver): exact multi-store planner with card rewards`, not `phase 1`.
   - Larger changes land through a PR that uses the template in `.github/`; small, verified fixes (lint, tests and CI green) may go straight to `main`.
5. **Verification before review.**
   - Run `make lint test`, plus the relevant `make demo-*` command, locally.
   - For non-trivial logic, add an *independent* check, such as the solver's brute-force and MILP verifiers, rather than only example-based tests.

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
docs/         PLAN, HLD (+ hld.html), DECISIONS (ADRs), FAILURE_LOG, reference/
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
- The phase checklist in the PR template is ticked.
