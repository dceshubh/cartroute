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
1. **One phase at a time.** Don't start phase N+1 work until the phase N PR is reviewed and merged by the owner.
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
   - Never push directly to `main`. Changes land through a PR that uses the template in `.github/`.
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
- **No secrets in git.** Keys live in `.env`; only `.env.example` is committed. Card data is **metadata only**: issuer, name and reward rules. Never store card numbers.
- **Raw receipts are PII.**
  - Raw receipts (`data/receipts/raw/`) are git-ignored.
  - Commit only redacted, structured extractions.
- **Trust boundary.** Web page, receipt and email content stays inside sub-agents. Only Pydantic-validated rows cross into the planner. Never pass raw HTML or receipt text into the planner's prompt.
- **The LLM never does the arithmetic.** Prices, totals, savings and card choice come from the solver and rules engine. LLM explanations must cite only solver output.
- **Don't scrape at volume.** Browser scouts run at human pace, for personal use only.

## Layout
Packages marked *(planned)* do not exist yet. Create them only when you are working on that feature.
```
src/cartroute/
  domain/     Pydantic models (Product, Store, Chain, Card, RewardRule, PriceObservation, PlanRequest, Plan)
  solver/     rules engine, travel, price selection, exact solver, independent verifiers (brute force, MILP)
  data/       world loaders + list resolution, price providers (snapshot, receipts, Kroger), OSM discovery
  graph/      LangGraph graphs, state, checkpointer wiring
  evals/      run-folder harness, experiments (E0 baselines so far)
  agents/     (planned) item resolver, receipt agent, scouts, offers research
  memory/     (planned) Store namespaces, memory writer, compaction
  ui/         (planned) Streamlit chat
  llm.py      model factory (offline fake model by default; OpenAI when configured)
  cli.py      `cartroute <command>` entry point
config/       chains.yaml (real chain policies) + examples/ (templates for private config)
examples/     demo_world/ — SYNTHETIC end-to-end fixture
data/         real, dated data (see data/README.md); data/private/ and raw receipts are git-ignored
runs/         experiment outputs (meta.json, results.jsonl, summary.md)
tests/        pytest; fixtures/recorded/ holds real third-party responses, with attribution
docs/         PLAN, HLD (+ hld.html), DECISIONS (ADRs), FAILURE_LOG, reference/
```

## Commands
| Command | What it does |
|---|---|
| `make setup` | `uv sync` |
| `make test` | pytest |
| `make lint` | ruff check + format check |
| `make format` | auto-format |
| `make demo-plan` | plan trips on the synthetic demo world, with optimality checks |
| `make demo-chat` | scripted offline chat, with a persisted thread |
| `make verify` | solver vs brute force vs MILP |
| `make e0` | baseline experiment on the demo world → `.cartroute/runs/`; `make e0 REAL=1` → `runs/` |
| `make lists` | list the demo world's shopping lists |
| `make check-runs` | reject run folders that aren't reportable |
| `make discover LAT= LON= RADIUS=` | live OSM store discovery |

The CLI itself: `uv run cartroute --help`.

## Definition of done for any task
- Tests pass locally and in CI.
- No new lint errors.
- Docs are updated where behaviour changed.
- The phase checklist in the PR template is ticked.
