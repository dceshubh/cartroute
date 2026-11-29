# CartRoute

**A chat-first grocery planner that knows your usual products and your cards. For a shopping list, it decides which of up to 3 nearby stores to buy each item at and which card to pay with.**

> **Status: foundation built.** These parts are implemented and tested:
> - the exact planner
> - the price-data layer
> - store discovery
> - the evaluation harness
> - the chat-graph skeleton
>
> The LLM chat planner, receipt reading, memory, website scouts, the offers agent and the scheduler come next. See [`docs/PLAN.md`](docs/PLAN.md) and the [interactive HLD](docs/hld.html).

## The problem
US grocery prices aren't fixed. The same item costs different amounts at Walmart, Costco, Safeway or Whole Foods in the same week, and the cheapest store changes from week to week. Three other factors change what you actually pay:
- promotions;
- memberships (Costco; Prime pricing at Whole Foods);
- card rewards that depend on the store (2–5%).

No existing tool combines *your* habitual products, *your* cards, and a route across several stores.

## Quick start
Requires Python 3.12 and [uv](https://docs.astral.sh/uv/). No API keys are needed for anything below.

```bash
make setup              # = uv sync
make test               # ~500 tests, ~1 s
make lists              # the demo world's shopping lists
make demo-plan          # plan trips on the SYNTHETIC demo world, each checked against brute force
make demo-chat          # offline scripted chat: intent routing + a thread persisted in SQLite
make verify             # solver vs brute force (with travel) and vs a MILP (without travel)
make e0                 # baseline experiment on the demo world → .cartroute/runs/ (git-ignored)
```

Everything under `examples/demo_world/` is **synthetic** and flagged as such everywhere it appears. It exists so you can run the system end to end. It is never a source of results.

### Configuration
Copy `.env.example` to `.env` (git-ignored). Optional keys:

| Variable | Used for | Needed now? |
|---|---|---|
| `OPENAI_API_KEY`, `CARTROUTE_LLM_PROVIDER=openai` | LLM intent routing / planning | Not yet (the default is an offline fake model) |
| `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET` | Live QFC / Fred Meyer prices and locations | For real prices |

Personal data goes in `data/private/`, which is git-ignored: `profile.yaml` (home location, memberships) and `cards.yaml` (card **metadata only**). Templates are in `config/examples/`. See [`data/README.md`](data/README.md).

## What works today

| Capability | Command | Notes |
|---|---|---|
| Exact multi-store plan: items → stores → card per stop, visiting order, travel cost | `cartroute plan --list <id>` | Add `--verify` to cross-check against brute force. Filters: `--max-stops`, `--radius` (straight-line miles), `--only-chains costco,walmart` |
| Pack-size optimisation | (inside `plan`) | Mixes pack sizes and interchangeable products for one item (e.g. 2-pack + single); buys extra only with `bulk_ok` |
| Card and membership rules | (inside `plan`) | Network acceptance (Costco: Visa-only credit), category, chain and base rewards, inclusive validity dates, points valued in cents, member prices, promo end dates. Implausible reward rates (> 15 %) are rejected as data errors |
| Store discovery near a point | `cartroute discover --lat --lon --radius` | OpenStreetMap / Overpass with endpoint fallback, a 7-day atomic cache, and rejection of partial results. **Verified live on 2026-11-29**: 56 shops within 5 mi of downtown Bellevue, 21 mapped to our chains (incl. Target) |
| Kroger API client (QFC / Fred Meyer) | `cartroute kroger-locations --zip` | Endpoints match Kroger's published docs. Retries on 429 and 5xx, token refresh on 401, one failed lookup doesn't abort a run. **Tested against mocks only; not yet run live** (needs your keys) |
| Receipt prices as a price source | (library) | From hand-labelled or extracted receipts (format in `data/README.md`) |
| Reproducible experiments | `cartroute e0`, `cartroute check-runs` | Each run records git SHA, config, models and synthetic flags. `check-runs` (in CI) rejects runs from a fake model or on synthetic data |
| Chat graph skeleton (LangGraph) | `cartroute demo-chat` | Router + running list + SQLite checkpointer; other intents reply "not implemented yet" |

## How the planner works
The LLM handles language and messy inputs. **Code does all the arithmetic.**

- **Eligible stores** must meet four conditions: inside the straight-line radius, not banned, in an allowed chain, and you hold any required membership.
- **Cost of an item at a store, g(i, s):** the cheapest combination of packs that covers the quantity (a small knapsack over every acceptable product and pack size, honouring `bulk_ok`). Each pack uses the best of its shelf, valid promo and member price. The total is reduced by the reward rate of the best card that store accepts.
- **Objective:** for every set T of at most k stores, it computes `Σ_i min_{s∈T} g(i,s) + λ·|T| + μ·shortest round trip(home, T)` and keeps the minimum. λ is the cost of each stop and μ is the cost per mile.
- **Items:** an item no eligible store sells is reported, not guessed. An optional skip penalty lets an expensive item be left out.
- **Correctness** is checked independently:
  - an exhaustive search over item→store assignments and pack-count vectors (`solver/verify.py`) on 300 randomized instances;
  - a PuLP/HiGHS MILP on the travel-free version.
  - Displayed money reconciles to the cent: lines → stop subtotals → plan totals.

  See [`docs/DECISIONS.md`](docs/DECISIONS.md) ADR-007/008.

## Repository layout
```
src/cartroute/
  domain/models.py     Pydantic models: Product, Store, Chain, Card, RewardRule, PriceObservation, PlanRequest, Plan
  solver/              rules.py (cards/membership/price) · travel.py · context.py (price selection)
                       solver.py (exact planner) · verify.py (brute force + MILP)
  data/                world.py (loaders, list resolution) · providers.py (snapshot, receipts, Kroger)
                       discovery.py (OSM)
  graph/chat_graph.py  LangGraph: router → handlers, SQLite checkpointer
  evals/               harness.py (run folders, check-runs) · baselines.py (E0)
  llm.py · config.py · cli.py
config/chains.yaml     real chain policies (membership, accepted networks, merchant category)
examples/demo_world/   SYNTHETIC end-to-end fixture
data/                  real data (see data/README.md); data/private/ is git-ignored
tests/                 unit, randomized-agreement, recorded-response tests
docs/                  PLAN, HLD (+ interactive hld.html), DECISIONS (ADRs), FAILURE_LOG
```

## Contributing
Read [`AGENTS.md`](AGENTS.md) first. It covers conventions for people and AI agents: data-integrity rules, commit style, and what every change must include. Run `make lint test` before opening a PR. The PR template has the review checklist.

## Results
_No reportable results yet. Real numbers need real data: receipts, lists and a Kroger price capture (see `data/README.md`, then `make e0 REAL=1`). Every number added here will link to its run folder in `runs/`._

## Failure analysis
Kept continuously in [`docs/FAILURE_LOG.md`](docs/FAILURE_LOG.md). It is compiled into this section for submission.

---
Individual capstone, AI System Design cohort (Nov 2026). All code is written fresh in this repository. Cohort project ideas #17 (agent memory) and #20 (trajectory eval) were inspiration only. Store data © OpenStreetMap contributors (ODbL).
