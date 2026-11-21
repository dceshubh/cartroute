# CartRoute — Phased Implementation Plan (v0.2, revised after 4-agent review)

**Status:** Draft for owner review · **Current phase:** none (awaiting plan approval)
**Owner:** Shubham Varshney
**Hard deadline:** Thu Dec 10 2026, 11:59 PM IST (Thu Dec 10, 10:29 AM PT). **Target submit: Wed Dec 9, evening PT.**
**Scope source:** `docs/reference/design_doc_submitted.pdf` (deviations logged in `DECISIONS.md`) · **Grading spec:** `docs/reference/capstone_spec.txt`

> **What changed from v0.1.** Four reviewers checked v0.1 for feasibility, technical correctness, spec compliance, and how a grader would score it. Here is how each finding was fixed:
>
> | Review finding | Fix in v0.2 |
> |---|---|
> | Schedule ran past the available time | Re-dated around the real time budget (about 95–100 h) |
> | Headline experiment E2 came too late and depended on live data | E2 moved to P2, run on recorded replay data |
> | Solver formulation was loose | Rewritten precisely (§6) |
> | Retrieval design would score 2/5 | Retrieval ablation added |
> | Risk of being read as fabricated data | Rules tightened (§7) |
> | No rule for picking the final approach | Decision rules written down before the experiments run |
> | Trust boundary was too thin | Hardened (§8) |
> | LangGraph pitfalls | Fixed: interrupt re-execution, scheduler collisions, Store namespaces |
> | Features at risk of not finishing | Split into **Core** and **Stretch** tiers |

## 0. Working agreement
- **Phase-gated.** Each phase ends with a review gate:
  1. Open a PR.
  2. Run `make demo-pN` and the tests, and post the results.
  3. The owner reviews (capped at about 1 h, using the tests and demo output).
  4. Fix what the review finds, then merge.
  5. Move to the next phase.
- **Baseline before complexity.** The build goes in this order: deterministic solver (E0) → LLM-only (E1) → LLM + solver → single agent → orchestrator + sub-agents (E2). Each step must be justified by a measured result. The README presents this as an **evolution ladder**.
- **Each phase leaves behind:**
  - code
  - tests
  - a demo command
  - a `FAILURE_LOG.md` entry (attempt → failure → pivot)
  - an ADR in `DECISIONS.md` for any non-obvious choice
  - run folders for every metric reported
- **LLM-agnostic until the key arrives.** All model calls go through `cartroute.llm`. `FakeChatModel` is used for tests only and **can never produce a reported metric**: CI fails if a run folder says `model=fake`.
- **Core vs Stretch.**
  - Core items are required to pass every mandatory spec requirement.
  - Stretch items are built only if their phase finishes early, in the order listed in §5.

## 1. Time budget and schedule

**Available time:** about 95–100 h in total. Weekends are 8–10 h/day (Nov 21–22, Nov 28–29, Dec 5–6), weekdays about 2.5 h, plus about 10 h over Thanksgiving. Work that only the owner can do (data, labels, reviews, docs, video) is about 35–45 h of that. The schedule is built around this.

| Phase | Dates (2026) | Key? | Theme | Review gate |
|---|---|---|---|---|
| **P0+P1** | Sat Nov 21 – Mon Nov 23 | No | Repo/harness skeleton + data layer + exact solver + E0 | Mon Nov 23 |
| **Data sprint** (owner) | Nov 21 – Wed Nov 25 | No | Kroger key, receipts, real lists, catalog, W48 snapshot | (feeds P1/P2) |
| **P2** | Wed Nov 25 – Sun Nov 29 | **Yes** | Single-agent planner + retrieval ablation + E1 + thin multi-agent path + **E2 v0 (replay)** | Sun Nov 29 (after a real shop) |
| **P3** | Mon Nov 30 – Wed Dec 2 | Yes | Receipt agent, long-term memory, compaction, prompt caching + E3 | Wed Dec 2 |
| **P4** | Thu Dec 3 – Sat Dec 5 | Yes | Live Kroger scout, Walmart browser scout (4 h timebox), fault tolerance, refresh command, offers (stretch) + final E2 | Sat Dec 5 |
| **P5** | Sat Dec 5 – Sun Dec 6 | Yes | Labelling session, judge + κ, security suite, final-choice ADR. **Feature freeze Sun Dec 6, 11:59 PM PT** | Sun Dec 6 |
| **P6** | Mon Dec 7 – Wed Dec 9 | Yes | Minimal Streamlit chat, README, docs (4–5 pp), 3-min video (Tue Dec 8), **submit Wed Dec 9 PT** | Wed Dec 9 |

**Hard decision dates:**

| Date | Decision |
|---|---|
| **Tue Nov 24, evening** | If the cohort OpenAI key hasn't arrived, use a personal key (about $20 covers E1–E3 at mini-tier pricing; check current prices). |
| **Sun Nov 29** | If E2 v0 shows no benefit, ship the single agent and log the pivot. |
| **Thu Dec 3, after 4 h** | If Walmart is still blocked, fall back to receipts/weekly ad and log the failure. |
| **Sun Dec 6** | Feature freeze. |

## 2. Phases

### P0+P1 — Foundation, data layer, exact solver, E0 (no key)

**Core tasks:**

1. **Repo/tooling.**
   - Python 3.12, `uv`, `ruff`, `pytest`.
   - Makefile targets: `setup / test / lint / demo-pN / eval / eval-replay`.
   - `.env.example`.
   - GitHub Actions running lint and tests.
   - PR template with the gate checklist.
2. **Domain models (Pydantic):**
   - `Product` (id, UPC/PLU?, brand, size, unit, category, aliases)
   - `Store` (chain, location, membership_required)
   - `PriceObservation` (product, store, pack_size, price, promo, **source**, **captured_at**, confidence)
   - `Card` and `RewardRule` (merchant/category, rate, network, cap?, **valid_until**, `cpp` for points)
   - `Membership`, `Trip`, `Plan`, `PlanStop`, `Receipt`, `ReceiptLine`
3. **LangGraph skeleton.** A `StateGraph` with a stub router and placeholder nodes. The SQLite checkpointer is attached to the **parent** graph. It runs on `FakeChatModel`.
4. **Eval harness.** `evals/run.py` takes a dataset, runs it, scores it, and writes to `runs/<ts>/`. Each run records the git SHA, config, model IDs, results.jsonl, and summary.md. A **"synthetic?" column** is mandatory in every table.
5. **Catalog (about 40–50 products).** Built from real receipts and lists, with aliases. Stored in `data/catalog.jsonl`.
6. **PriceProviders.**
   - `SnapshotProvider` reads frozen weekly snapshots.
   - `KrogerProvider` calls the live API (the `locationId` is required).
   - `ReceiptPriceProvider` uses prices seen on receipts.
   - Weekly-ad rows are entered by hand, each with its source URL or photo.
   - **Only Kroger is pulled automatically.** Other chains are filled from receipts and weekly ads. A missing price means the item is unavailable at that store; there is no exhaustive hand capture.
7. **Store discovery (deterministic).** Query OSM Overpass for supermarkets and groceries, cache the results, use a mirror endpoint plus a timeout, and map each result to a chain.
8. **Travel.** Haversine distance × road factor, cached per origin. OSRM is an option.
9. **Rules engine.**
   - Effective price per store comes from `cards.yaml` and `memberships.yaml`. These hold metadata only, with `valid_until` dates.
   - Includes card-network acceptance (Costco: credit cards on Visa only) and Prime pricing at Whole Foods.
10. **Exact solver.** Formulation in §6.
11. **Independent verifier.** On small instances it enumerates every item-to-store assignment and checks the result against the solver. As a second check it compares against a PuLP MILP on random small cases.
12. **E0 baselines:** (a) cheapest single store, (b) the user's default store. Both run on real lists against the W48 snapshot.

**Exit criteria:**
- The solver matches the verifier on 100% of cases.
- The rules tests pass.
- `make demo-p1` prints a real plan.
- The E0 table is in `runs/`.

### Data sprint (owner, in parallel with P0+P1)

| What | Target | Notes |
|---|---|---|
| Kroger developer app | Sat Nov 21 | Free, self-serve. Needs a client ID and secret. |
| Receipts | 25–30 | Photos, app screenshots, PDFs. Raw files go in `data/receipts/raw/`, which is git-ignored. Commit only redacted extractions. |
| Gold receipt labels | 10 receipts | Hand-entered line items. |
| Real shopping lists | about 20–30 | Past lists plus lists reconstructed from receipts. Each one carries its source. |
| `cards.yaml`, `memberships.yaml`, `profile.yaml` | P1 | Names and reward rules only. |
| W48 snapshot | Mon Nov 23 – Wed Nov 25 | Kroger API pull plus weekly ads and receipts. |
| Book the labelling session | Sat Dec 5 | With your wife as the second labeller. |

### P2 — Single-agent planner, retrieval, E1, thin multi-agent, E2 v0 (key)

**Core tasks:**

1. **Intent router.** Classifies each message into `log_items | plan_trip | receipt | profile_change | edit | question` using structured output.
2. **Running list.** `log_items` appends to the list only; it does not start planning.
3. **Item resolution (match cascade).**
   - The cascade tries, in order: exact UPC/PLU → learned alias table → BM25 + embeddings (fused with RRF) → a history prior → an LLM picking from the top-k candidates (enum output, or abstain).
   - **Cold start:** use a category default and ask the user.
4. **Retrieval ablation (new; rubric: Retrieval Design).**
   - Index: the catalog plus a few thousand products pulled from the Kroger API.
   - Labelled queries: about 150–300, drawn from chat phrasings and receipt lines.
   - Arms compared: exact/alias → BM25 → embeddings → hybrid RRF → + history prior → + LLM rerank.
   - Report top-1, recall@5, MRR, latency, and cost. Pick the winner in an ADR.
5. **Confirm step.** A LangGraph `interrupt`. **The interrupt is the first thing the node does, and the node has no side effects**, because the node runs again when it resumes.
6. **Solve and explain.**
   - The solver is called as a tool.
   - The explanation may only use numbers from the solver output; a code check enforces this.
   - Edits ("only Costco + Walmart") become constraint changes, and the plan is re-solved.
7. **Trip intent.** Captures date, origin (device location or home, overridable), radius, and max stops.
8. **CLI chat** via `make chat`.
9. **E1: LLM-only vs LLM + solver.**
   - Both arms get the same effective prices, card rules, and travel matrix.
   - The LLM must return structured output (item → store, card per store).
   - Scored with the solver's objective.
   - The LLM-only arm is run with a mini model and a reasoning model, so the baseline is not a straw man.
10. **Thin multi-agent path.**
    - The orchestrator uses `Send` to start one scout per chain. In P2 each scout wraps the `SnapshotProvider`.
    - Results merge through an `Annotated[list, operator.add]` reducer, then go to the solver.
    - Single-agent arm: one ReAct agent with the **same tools, same model, same token and time budget, and `parallel_tool_calls` on**.
11. **E2 v0 on replay**, run by Sun Nov 29. Pre-registered decision rule in §4.
12. **Golden conversations.** About 20 scripted multi-turn scenarios, stored under `evals/datasets/synthetic/` and marked synthetic (see §7).

**Exit criteria:**
- E1, E2 v0, and the retrieval ablation are produced.
- Router accuracy is measured.
- The owner completes a real Saturday or Sunday shop using the CLI.

### P3 — Receipts, memory, compaction, caching, E3 (key)

**Core tasks:**

1. **Receipt agent.**
   - A vision model returns structured lines.
   - Lines are matched to products with the same cascade as item resolution.
   - Updates purchase history (SQLite table) and observed prices (SQLite table).
   - Updates preferences according to the write policy.
   - Closes the matching open trip.
2. **Long-term memory.**
   - Profile, cards, and preferences live in the LangGraph `Store`, with **tuple namespaces** such as `("user", uid, "prefs", "brand")`.
   - History and prices live in plain SQLite tables, because they are time series and need range queries.
   - Every record carries `source`, `updated_at`, and `confidence`.
3. **Write policy.**
   - Explicit statements are written immediately and confirmed back to the user.
   - Inferred preferences need **3 or more purchases** (matches the design doc).
   - The latest explicit statement wins.
4. **Memory writer.**
   - Runs only on `profile_change`, `receipt`, and `edit` intents.
   - Also runs as **one batched extraction just before compaction**, after the reply has been sent.
   - E3 tests the claim that compaction loses no facts.
5. **Compaction.** Triggered at the **first turn boundary after the thread reaches 60% of the token budget**, or when a trip closes. Older turns are summarized.
6. **Prompt caching.**
   - Prefix order: system prompt → fixed tool schemas → a **versioned** profile snapshot. Dates and the running list go in the suffix.
   - Set `prompt_cache_key`.
   - Log `usage.prompt_tokens_details.cached_tokens`.
   - Report the hit rate **within an agent loop** and **across turns with realistic gaps** separately, because the cache only lives for minutes.
7. **Trip memory.** Each trip is stored on its own `thread_id` with a status of `open | planned | closed | expired`. It is closed by a receipt or expires after the trip date.
8. **E3: full history vs compaction + structured memory.**
   - About 6 sessions of about 30 turns each, built from templates with facts planted and corrected along the way.
   - Uses real catalog items and real prices. Marked synthetic.
   - Metrics: recall, tokens per turn, cached-token ratio.

**Exit criteria:**
- Receipt F1 and line→product accuracy are measured on the 10 gold receipts.
- E3 is produced.
- The owner uploads real receipts and checks that the learned preferences are right.

### P4 — Live research layer, fault tolerance, final E2 (key)

**Core tasks:**

1. **Live Kroger scout.** Replaces the snapshot provider for QFC and Fred Meyer.
2. **Walmart browser scout, timeboxed to 4 h.**
   - Playwright with a **domain allowlist**.
   - Prices are parsed **without an LLM** (JSON-LD / `__NEXT_DATA__`). The LLM is used only to navigate the site.
   - Each price must be found in the DOM next to the product, or it is rejected.
   - If the scout is blocked → fall back to receipts/weekly ad, and add a FAILURE_LOG entry.
3. **Fault tolerance.**
   - `RetryPolicy` on the scout nodes, plus timeouts and a circuit breaker.
   - Fall back to cached prices, shown with a staleness label.
   - Anomaly flag when a price is more than ±50% away from the last observed price.
4. **Refresh command.** `make refresh TRIP=<id>` (cron-able) re-runs a planned trip on a **new run of the trip's thread**, never by injecting into an interrupted thread. A lock per thread prevents two runs at once.
5. **Final E2.**
   - Live or recorded pages: **HAR captures** replayed into both arms.
   - Adds a **fault recovery** column: the % of plans that are still valid when 20% of tool calls fail. This column absorbs the old E4.

**Stretch (in order):**
- Offers research agent. New `RewardRule`s **require user confirmation**, and any rate above 10% is rejected.
- Discovery agent for unknown stores.
- Scheduled night-before run (APScheduler).
- Target and Trader Joe's scouts.

### P5 — Judge, security, final choice (key)

1. **LLM-as-judge on one primary criterion: explanation faithfulness** (binary label, balanced sample).
   - The judge is a different model and must give its reasoning before its score.
   - About 50 items, all labelled by both the owner and his wife.
   - Report human–human κ and judge–human κ, each **with a confidence interval**.
   - Secondary criteria are stretch.
2. **Security suite.**
   - About 10–15 injections planted in pages, receipts, and product names, plus attempts to extract the system prompt or card data.
   - Report **attack success rate before and after the defenses, with CIs**.
3. **λ/μ sweep.** Nearly free with a deterministic solver.
4. **Final-choice ADR.** Covers the chosen approach for each experiment, the deltas with CIs, cost and latency, and the rejected alternatives. `RESULTS.md` (generated from `runs/`) gets a "Decision" column.

### P6 — UI, docs, demo, submit

1. **Minimal Streamlit app.**
   - A single chat page with file upload and a plan table.
   - Onboarding uses config files; an onboarding UI page is stretch.
   - Map view is stretch.
2. **README.** The first screen shows:
   - a one-line problem statement
   - a GIF of a plan
   - the headline results table (n, CI, run ID)
   - the architecture diagram, **rendered from the LangGraph graph**
   - a built/stretch status table
   - a no-key quickstart: `make setup && make eval-replay`
   - links to the evolution ladder, RESULTS, and the **Failure Analysis** section
3. **Docs (5 pp).**
   - Page 1: problem, scope, headline result.
   - Page 2: architecture and the evolution ladder.
   - Page 3: data, ingestion, retrieval ablation.
   - Page 4: evaluation method (real vs synthetic, κ) and results with CIs.
   - Page 5: decisions and final choice, failure analysis, limitations, cost.
4. **Video (3:00), recorded Tue Dec 8.**

   | Time | Segment |
   |---|---|
   | 0:00 | Hook: savings result |
   | 0:10 | Architecture diagram (LLM vs code) |
   | 0:25 | Log items → resolved → confirm |
   | 0:55 | Plan request; scouts run in parallel; itinerary with staleness label |
   | 1:30 | Edit and re-solve |
   | 1:50 | Receipt upload updates memory |
   | 2:10 | Results tables |
   | 2:45 | One failure and the pivot it caused; repo link |

5. **Repo access** given to reviewers by Tue Dec 8. **Submit Wed Dec 9 PT.**

## 3. Rubric traceability

| Criterion | Where | Evidence | Core? |
|---|---|---|---|
| Problem specificity | Design doc §1; README line 1: "multi-store, card-aware plan for a 10–30 item list" | README, docs p1 | ✔ |
| Data processing | P1 providers and snapshot provenance; P3 receipt pipeline; P4 live scouts | Receipt F1, provenance columns | ✔ |
| Retrieval design | P2 match cascade + **ablation** | top-1 / recall@5 / MRR table | ✔ |
| Orchestration | P2 router / interrupt / `Send`; P3 memory and compaction; P4 fault tolerance and trust boundary | Rendered graph, E2, E3 | ✔ |
| Evaluations | E0, E1, E2 (headline), E3, retrieval ablation, judge + κ, security | `runs/`, RESULTS.md with CIs | ✔ |
| Decision reasoning | ADRs linked to run IDs; evolution ladder; final-choice ADR | DECISIONS.md, docs p5 | ✔ |
| ≥2 approaches compared + justified final choice | E1, E2 with pre-registered rules | Final-choice ADR | ✔ |
| Failure analysis | FAILURE_LOG every phase → README section | README | ✔ |
| Deliverables | P6 | Repo, 5 pp docs, 3-min video | ✔ |
| No reuse | All code written fresh in this repo; ideas #17 and #20 cited as inspiration only | Git history, README note | ✔ |

## 4. Pre-registered decision rules
Each rule is written down before its experiment runs.

- **E1:** adopt the LLM + solver if the LLM-only arm's mean cost gap is above 1%, **or** its rule-violation rate is above 0, with the 95% CI excluding zero.
- **E2:** adopt the orchestrator + sub-agents **only if** price-retrieval accuracy is no worse (CI overlaps or is better) **and** fault-recovery or p95 latency improves beyond the 95% CI. Otherwise ship the single agent and log the pivot.
- **E3:** adopt compaction + structured memory if recall is no worse **and** tokens per turn drop by at least 30%.
- **Retrieval:** choose the simplest arm within 2 points of the best top-1.

## 5. Cut order if behind (with dates)

1. **Dec 3:** Target/TJ scouts, offers agent, discovery research, scheduler (all stretch already).
2. **Dec 4:** Walmart live scout (keep HAR/recorded data instead).
3. **Dec 5:** secondary judge criteria, map/onboarding UI.
4. **Dec 6:** E3 shrinks to 3 sessions.

**Minimum viable submission:**
- W48 snapshot + live Kroger + receipt prices
- router → resolve → confirm → `Send` → solver → explain/edit
- E0, E1, E2 (replay), retrieval ablation
- judge κ on one criterion
- README failure analysis, docs, video

## 6. Solver formulation (precise)
- **Eligible stores.** `S'` = stores within the radius, not banned, where the user holds any required membership. Membership fees are treated as sunk.
- **Per-item cost at a store.**
  - `g(i,s) = min_packs ⌈q_i/size_p⌉ · price_p · (1 − max_{c∈accept(s)} r(c,s))`.
  - `g = ∞` if the store has no offer for the item.
  - Bulk packs are allowed only when `bulk_ok` is set for that item.
- **Objective.** `min over T ⊆ S', |T| ≤ k, required ⊆ T`:
  - `Σ_i min_{s∈T} g(i,s) + λ·|T| + μ·TSP(home, T)`
  - λ is in $ per stop; μ is in $ per mile.
  - TSP over at most 3 stops is brute force (at most 6 orderings).
  - `T` is infeasible if any item has `g = ∞` everywhere in `T`. Optionally, an item can be skipped at a penalty `M_i`, and the skip is reported.
- **Card choice.** The best card is chosen per store. This keeps the problem separable only while reward rates are per-merchant and uncapped. Caps or item-level rates force a switch to MILP/CP-SAT (documented in an ADR). Points are converted to dollars with a configured `cpp`.

## 7. Data integrity rules (no fabrication)

1. Prices, receipts, and lists used in reported numbers are **real** and carry `source` and `captured_at`.
2. Scripted or LLM-generated scenarios live in `evals/datasets/synthetic/`. Each records its generator (author or model), prompt, and seed, and is built **only from real catalog items and real snapshot prices**. Every results table has a "Synthetic?" column.
3. Unit-test fixtures (`tests/fixtures/`) are marked `synthetic: true` and never feed a reported metric.
4. `FakeChatModel` runs are blocked from reports by CI.
5. Every number in the docs maps to a run folder (SHA, config, raw JSONL). No hand-edited results.
6. Human labels keep the labeller ID and timestamp. κ is reported as measured, even if it is below 0.6.
7. **Time-split evaluation for item resolution.** Learn from earlier receipts, test on later ones. A held-out split is never tuned on. User override rate is logged.
8. Targets that are missed are reported as missed.

## 8. Trust boundary (hardened)
- Sub-agents return **validated rows using IDs and enums** (product_id, store_id). Free text never reaches the planner prompt.
- Browser prices come from structured page data and are **checked in the DOM**. The LLM never extracts prices.
- Anomaly flags apply to price jumps of more than ±50%.
- New reward rules need user confirmation, and any rate above 10% is rejected.
- Domain allowlist for every browser navigation.

## 9. Owner actions

| When | Action |
|---|---|
| **Today** | Kroger developer sign-up; start gathering receipts and lists. |
| Nov 22–23 | Fill in `cards.yaml`, `memberships.yaml`, `profile.yaml`; label 10 gold receipts. |
| Nov 23–25 | Review P0+P1; help capture the W48 weekly-ad rows. |
| **Nov 24** | Key decision (cohort key or personal key). |
| Nov 28–29 | Real shop using the CLI; P2 review. |
| **Dec 5** | Labelling session with your wife (about 2 h). |
| Dec 7–9 | Docs and video. |
