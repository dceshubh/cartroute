# Architecture Decision Records

Format: `ADR-NNN — Title · Date · Status`, then Context / Decision / Alternatives / Consequences. Reference ADRs from code and docs.

## ADR-001 — Deterministic solver for store and card selection · 2026-11-20 · Accepted
- **Context:** Choosing which store to buy each item at, under a store limit, a radius, and card rules, is a combinatorial optimization problem. LLMs drop items and miscalculate totals on problems like this.
- **Decision:** An exact solver enumerates every store subset of size ≤ k, plus the visiting order, to compute travel. The LLM only interprets requests and explains results.
- **Alternatives:** an LLM-only planner, which will be compared against the solver in E1; an ILP solver (PuLP), kept in reserve in case enumeration stops scaling.
- **Consequences:** Plans are exact and auditable. E1 must show the measured gap between the LLM-only planner and the solver.

## ADR-002 — LangGraph as the orchestration framework · 2026-11-20 · Accepted
- **Context:** The system needs persistence across days for scheduled trips, human-in-the-loop confirmation and edits, parallel fan-out to sub-agents, and long-term memory.
- **Decision:** LangGraph. It provides a checkpointer, `interrupt`, `Send`, and a Store, which cover all four needs.
- **Alternatives:**
  - Pydantic AI: strong typing, but persistence and interrupts would have to be built by hand. Pydantic models are still used for all schemas.
  - smolagents: built around code-writing agents, with loose schemas.
- **Consequences:** We are tied to LangGraph's API. Node logic stays in plain functions so it can be tested without the framework.

## ADR-003 — Sub-agents only where there is a concrete reason · 2026-11-20 · Accepted (to be validated by E2)
- **Context:** Multi-agent designs are often added for show.
- **Decision:** Discovery, the price scouts, offers research and receipt parsing run as sub-agents. Each split has a stated reason: context isolation, parallelism, the trust boundary, or a different schedule. The solver, rules engine and store lookup are plain tools.
- **Consequences:** E2 (single agent vs orchestrator + sub-agents) decides whether this design is kept. If E2 shows no benefit, the README reports that honestly.

## ADR-004 — Core/Stretch scope split and deviations from the submitted design doc · 2026-11-21 · Accepted (amended by ADR-006)
- **Context:** Four review agents assessed feasibility, correctness, compliance and grading. They found that the full design-doc scope does not fit the time available, about 95–100 h of which 35–45 h is work only the owner can do.
- **Decision:**
  - (a) Split the scope into Core and Stretch. Stretch covers: the offers research agent, discovery of unknown stores, the APScheduler night-before run, the Target and Trader Joe's scouts, the onboarding UI and the map view.
  - (b) Shrink the catalog to about 40–50 products. Only Kroger prices are pulled automatically. Other chains get prices from receipts and weekly ads, and a missing price means the item is unavailable at that store.
  - (c) Make the objective precise. Replace λ·(stops + travel) with λ·|T| + μ·TSP miles, so each term has its own unit.
  - (d) Move E2 earlier and run it on replay data in P2. The old E4 becomes E2's fault-recovery column.
  - (e) Add a retrieval ablation.
- **Alternatives:** Keep the full scope and risk ending up with a half-built system, which is a red flag for graders.
- **Consequences:** The README's "built vs stretch" table and the docs list these deviations openly. All 8 chains stay in scope as data sources wherever receipts or weekly ads exist.

## ADR-005 — Multi-agent is a hypothesis tested by E2, not a premise · 2026-11-21 · Accepted
- **Decision rule (pre-registered):** adopt the orchestrator with sub-agents only if both of these hold:
  - price-retrieval accuracy is no worse than the single agent;
  - fault recovery or p95 latency improves beyond the 95% CI.

  Otherwise ship the single agent and log the pivot. Both arms use the same model, tools, budget and replayed pages.

## ADR-006 — Owner restores website scouts, offers agent and scheduler to Core · 2026-11-21 · Accepted
- **Context:** The owner will be on leave from Nov 26 to Dec 20, which adds a lot of build time. Website price search was part of the agreed design.
- **Decision:**
  - Website scouts for every chain are Core: Walmart, Whole Foods, Trader Joe's, Target, Safeway, and Costco.com, whose prices are labelled online-only and are overridden by receipt prices.
  - The offers research agent is Core, and every rule it proposes needs user confirmation.
  - The scheduler is Core: night-before plan, morning-of refresh, weekly offers refresh.
- **Guardrails:**
  - Each site gets a timebox of about 3 h. If it fails, the scout falls back to receipt and weekly-ad prices, and the failure is logged.
  - Prices are parsed from structured page data without an LLM and checked against the DOM.
  - HAR captures make results replayable.
  - A per-thread lock stops the scheduler from colliding with interrupts.
- **Consequences:** P4 becomes the largest phase. It runs during the owner's travel week, Dec 1–5, with asynchronous review. Feature freeze moves to Mon Dec 7.

## ADR-007 — MILP cross-check uses PuLP 2.9 with the HiGHS backend · 2026-11-29 · Accepted
- **Context:** The latest PuLP release (4.3) is a rewrite with a new variable API, and it ships with no solver. PuLP 2.9 bundles CBC, but only as an x86 binary, which fails on Apple Silicon with `Bad CPU type in executable`.
- **Decision:** Pin `pulp>=2.8,<3` for its stable, documented API, and add `highspy`, a native HiGHS wheel, as the solver (`pulp.HiGHS`).
- **Consequences:**
  - The MILP is used only as an independent check of the solver, never in the product path.
  - On Linux CI, HiGHS is installed the same way, through its wheel.

## ADR-008 — Solver semantics for edge cases · 2026-11-29 · Accepted (revised after 4-agent review)
- **Unavailable items:** an item that no eligible store can supply is reported in `unavailable_item_ids` and excluded before optimisation. No store set could cover it, so failing the whole plan would help nobody.
- **Pack sizes:** for each item at each store, a min-cost covering knapsack runs over every acceptable product and pack size, so packs can be mixed (a 2-pack plus a single).
  - Without `bulk_ok`, the solver buys exactly the requested quantity.
  - With `bulk_ok`, it may buy more, up to quantity + largest pack − 1. Anything beyond that is never optimal.
  - Quantities count *product units*, so the acceptable products for one item must share size and unit. The solver raises an error otherwise, rather than comparing ½ gal with 1 gal.
- **Empty trip:** when a skip penalty is set, a trip with no stores, where every item is skipped, is a valid candidate.
- **Ties:** an item at a store already in the plan is bought when its price equals the skip penalty. Between whole plans, ties break on objective, then fewer stops, then store ids. Output is deterministic.
- **Request validation:**
  - `required_store_ids` and `banned_store_ids` are de-duplicated.
  - A store both banned and required is rejected.
  - `allowed_chain_ids=()` is rejected; use `None` for no filter.
- **Radius** is straight-line (haversine) distance from home, which matches what "within 10 miles" means to users. Travel *cost* uses the road estimate, haversine × 1.3, labelled as an estimate. OSRM or Google can replace it behind the same function signature.
- **Price selection,** applied per (product, store, pack size):
  - In-store observations beat online-only ones; this is the Costco.com rule.
  - The newest observation wins. Exact ties break on lower price, then `source_ref`.
  - Naive timestamps are treated as UTC.
  - A promo price applies only up to its `promo_valid_until` date.
- **Cards:**
  - A credit card is accepted if its network is in the chain's `accepted_credit_networks`, or that field is `None`. A debit card is accepted if the chain accepts debit.
  - The rate is the best applicable rule: chain, category not excluded, or base. Validity dates are inclusive.
  - A computed rate above 15 % is rejected as a data-entry error (`ImplausibleRewardRate`).
- **Money:** the optimiser works on exact values. Displayed money is rounded per line and summed upward (lines → stop subtotal → plan totals; rewards per stop), so every displayed total reconciles to the cent. `Plan.objective` stays the optimiser's exact value.
- **Scale:** with 25 eligible stores and 30 items, k = 3 solves in about 0.06 s and k = 4 in about 1.2 s (measured during review).

## ADR-009 — Verification strategy: independent checks plus mutation testing · 2026-11-29 · Accepted
- **Context:** example-based tests passed while the solver still had real bugs: zero-stop plans, duplicate required stores, and single-pack-size lines.
- **Decision:**
  - Every non-trivial optimiser change is checked against an independently written verifier. The verifier enumerates item→store assignments × pack-count vectors, and a MILP covers the travel-free case. Both run on 300 randomized instances, with a guard test that keeps those instances non-trivial.
  - The pure rules and the price-selection policy, which the verifier shares with the solver, get direct boundary tests. The review's mutation run confirmed these catch flipped comparisons, ignored promos and expiry dates, and broken tie-breaks.
- **Consequences:** about 500 tests run in about 1 s. A rule change must keep the targeted mutants caught.
