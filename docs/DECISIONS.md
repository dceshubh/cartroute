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
