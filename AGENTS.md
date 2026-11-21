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
   - a `make demo-pN` command
   - updated `docs/FAILURE_LOG.md`, recording what was tried, what failed, and what changed
   - ADRs in `docs/DECISIONS.md` for non-obvious choices
3. **Baseline before complexity.** Deterministic version first, then single agent, then multi-agent. Each added component must be justified by a measured result or a stated reason in an ADR.
4. **Branches:** `phase-N/<short-desc>`. Use conventional commit messages. Never push directly to `main`.

## Hard rules
- **Never fabricate evaluation data.**
  - Every price, receipt and label under `data/` carries `source` and `captured_at`.
  - Synthetic data is allowed only in `tests/fixtures/`, and it must be marked `synthetic: true`.
  - LLM-generated test scenarios must be labelled as such, and must never be reported as real user data.
- **Every reported metric** must come from a run folder in `runs/<timestamp>/`. The run folder records the git SHA, config and model IDs.
- **No secrets in git.** Keys live in `.env`; only `.env.example` is committed. Card data is **metadata only**: issuer, name and reward rules. Never store card numbers.
- **Raw receipts are PII.**
  - Raw receipts (`data/receipts/raw/`) are git-ignored.
  - Commit only redacted, structured extractions.
- **Trust boundary.** Web page, receipt and email content stays inside sub-agents. Only Pydantic-validated rows cross into the planner. Never pass raw HTML or receipt text into the planner's prompt.
- **The LLM never does the arithmetic.** Prices, totals, savings and card choice come from the solver and rules engine. LLM explanations must cite only solver output.
- **Don't scrape at volume.** Browser scouts run at human pace, for personal use only.

## Layout (target)
```
src/cartroute/
  domain/     Pydantic models (Item, Product, Store, PriceObservation, Card, RewardRule, Trip, Plan, Receipt)
  data/       PriceProviders (snapshot, kroger, receipt, browser), catalog, discovery
  solver/     deterministic optimizer + brute-force verifier + rules engine
  agents/     router, item resolver, receipt agent, discovery, scouts, offers research
  graph/      LangGraph graphs/subgraphs, state, checkpointer wiring
  memory/     Store namespaces, memory writer, compaction policy
  evals/      datasets, runners, metrics, judge
  ui/         Streamlit onboarding + chat
  llm.py      model factory (config-driven; FakeChatModel in tests)
data/         snapshots, catalog, labels (real, dated)
runs/         eval outputs (results.jsonl, summary.md)
tests/        pytest; fixtures marked synthetic
docs/         PLAN, HLD, DECISIONS, FAILURE_LOG, RESULTS, reference/
```

## Commands (from P0 onward)
`make setup` · `make test` · `make lint` · `make demo-pN` · `make chat` · `make eval EXP=e1`

## Definition of done for any task
- Tests pass locally and in CI.
- No new lint errors.
- Docs are updated where behaviour changed.
- The phase checklist in the PR template is ticked.
