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
- **Context:** Four review agents assessed feasibility, correctness, compliance and grading. They found that the full design-doc scope does not fit the time available, about 95–100 h of which 35–45 h is work only the maintainer can do.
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

## ADR-006 — Website scouts, offers agent and scheduler to Core · 2026-11-21 · Superseded in part by ADR-015 (website scouts → web-search price agents, Nov 30)
- **Context:** More build time became available from Nov 26 to Dec 20. Website price search was part of the agreed design.
- **Decision:**
  - Website scouts for every chain are Core: Walmart, Whole Foods, Trader Joe's, Target, Safeway, and Costco.com, whose prices are labelled online-only and are overridden by receipt prices.
  - The offers research agent is Core, and every rule it proposes needs user confirmation.
  - The scheduler is Core: night-before plan, morning-of refresh, weekly offers refresh.
- **Guardrails:**
  - Each site gets a timebox of about 3 h. If it fails, the scout falls back to receipt and weekly-ad prices, and the failure is logged.
  - Prices are parsed from structured page data without an LLM and checked against the DOM.
  - HAR captures make results replayable.
  - A per-thread lock stops the scheduler from colliding with interrupts.
- **Consequences:** P4 becomes the largest phase. It runs Dec 1–5 with asynchronous review. Feature freeze moves to Mon Dec 7.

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

## ADR-010 — Accounts and conversational onboarding: the LLM proposes, code validates, the user confirms · 2026-11-29 · Accepted
- **Context:** a shopper should sign up once, then describe cards, memberships and discounts in chat, e.g. "20% off at Whole Foods through my employer". CartRoute should also fetch each card's reward rates.
- **Decision:**
  - **Accounts:** local username and password, salted PBKDF2-HMAC-SHA256 (600k iterations, stdlib), SQLite storage. The profile is one validated JSON document per user, with an append-only event log (action, summary, source).
  - **Onboarding** runs in three steps:
    1. The LLM, using structured output, extracts *only stated* facts (`ProfileExtraction`). It is told never to invent numbers and to ask instead.
    2. Deterministic code turns the extraction into `Proposal`s. It maps store names to known chain ids, bounds percentages (0–50), flags missing details (unknown card network, missing %), and geocodes home through Nominatim.
    3. The user accepts proposals in the UI. Only `apply_proposals` writes to the profile.
  - **Card rewards:**
    - A web-search model researches each card and cites its sources.
    - An extraction model turns that research into candidate rules. A candidate is **dropped unless its source URL is one the search actually cited**, and it must also use known chain ids and categories and pass the rate cap.
    - The user confirms each rule.
    - With no citations, nothing is proposed. There is no fallback to model knowledge.
  - **Store discounts (`Perk`):** a percentage off at a chain, optionally tied to a membership, with validity dates. Applied before card rewards: g = c·(1−d)·(1−r). The largest perk at a chain wins, and perks do not stack.
- **Alternatives:**
  - Let the LLM write the profile directly. Rejected: unverifiable, and one hallucinated rate would distort every plan.
  - OAuth / hosted auth. Rejected as overkill for a single-machine capstone.
- **Consequences:**
  - Each LLM step is testable with fakes, and its guardrails are plain code with unit tests.
  - The chat needs `OPENAI_API_KEY`. A manual form covers the same facts without it.

## ADR-011 — Model per role, chosen by measurement on our own tasks · 2026-11-29 · Accepted
- **Context:** the question was whether to use reasoning ("decision") models for routing and larger or GPT-6 models for the other roles, given that cost is not a concern. The API key has access to the GPT-5.x and GPT-6 families. Third-party pricing pages broadly agree on GPT-6 Luna as the low-cost tier, Terra and Sol as mid tiers and Astra as the flagship. Exact prices are not verified on OpenAI's own page.
- **Measured:** `cartroute bakeoff` runs on hand-written, synthetic, labelled cases; numbers are from run folder `.cartroute/runs/…_model_bakeoff`.

  | Model | Router (16 cases) | Router median | Extraction (33 checks) | Extraction median |
  |---|---|---|---|---|
  | gpt-5.4-nano | 100% | 0.68 s | 97% | 1.16 s |
  | gpt-5.4-mini | 100% | 0.63 s | 100% | 1.03 s |
  | gpt-6-luna | 100% | 0.69 s | 100% | 1.68 s |
  | gpt-6.1-terra | 100% | 1.11 s | 100% | 3.56 s |
  | gpt-6.2-sol | 100% | 0.96 s | 100% | 2.45 s |
  | gpt-5.5 | 100% | 1.19 s | 100% | 2.60 s |
  | gpt-6.2-astra | 100% | 1.47 s | 100% | 3.75 s |

- **Card research:** two real cards, run once per model.
  - Luna, Sol, gpt-5.5 and Astra all extracted the same issuer-cited rules: Costco Anywhere Visa 2% at Costco and 1% base (citi.com); Prime Visa 5% at Whole Foods and 1% base (chase.com).
  - Time per card was 14–24 s for Luna, Sol and Astra, and 40–48 s for gpt-5.5.
- **Decision:**
  - **Router: `gpt-6-luna`.** It is perfectly accurate, fast, and the cheapest tier. A reasoning model adds seconds per message on a 6-way classification that even small models get fully right.
  - **Extractor, research and planner: `gpt-6.2-sol`.** Accuracy ties with Astra here; the cost of Sol is acceptable and buys headroom for messier real input. Astra showed no measurable gain.
  - All four roles can be overridden in `.env` without code changes.
- **Limits of this evidence:**
  - The cases are few, hand-written and saturated: most models score 100%. They show what is sufficient, not which model is best.
  - Revisit when harder real data arrives: receipts and multi-turn planning in P2/P3. E1 will include a reasoning-model arm for the LLM-only planner.

### ADR-011 amendment (2026-11-29): research search step → `gpt-6-luna`
- **Why:** after research was broadened to capture every earning feature, searching took noticeably longer. Live runs of 3 cards in parallel:
  - Sol for search and extraction: 119 s.
  - Luna for search, Sol for extraction: 73–78 s, with equivalent captured features. The Costco gas tiers, Apple Pay 2%/3% merchants, and Prime-conditional Whole Foods rates were all found by both.
- **Decision:** the web-search step defaults to Luna. Structured extraction stays on Sol for precision.

## ADR-012 — Chat planner as a LangGraph graph with a confirm interrupt; LangSmith for tracing · 2026-11-29 · Accepted
- **Context:** P2 needs a conversational planner: log items over many messages, ask for a trip, confirm, then edit ("skip Walmart", "you forgot paneer") without starting over. The question was whether LangChain or LangGraph fits, with LangSmith required for observability and evals. The course guidance (Week 1 Day 1–2, Week 4 Day 1–2) is: LangGraph for the agent loop and deterministic flows via conditional edges, explicit human-in-the-loop checkpoints, and an orchestrator with static workers rather than swarms.
- **Decision:**
  - **LangGraph for orchestration, LangChain for components.** The planner is a `StateGraph`: understand (one structured LLM call: intent + items + trip changes) → update list (code) → resolve items (exact/alias → word overlap → LLM pick-or-abstain) → **confirm (`interrupt`, first statement of the node, no side effects)** → solve (exact optimiser with the user's cards, discounts, memberships) → respond. State persists per user in a SQLite checkpointer, so edits re-plan from where the conversation left off, across restarts. Edits after a plan exists re-plan without asking again.
  - **One structured call per turn, not separate router + extractor agents.** The cohort's guidance (multi-agent ≈ 15× tokens; prefer a single agent until measured) and the latency budget favour it. Parallel workers (`Send`) are reserved for where work is truly independent: per-card research today, per-chain price scouts in P4.
  - **LangSmith tracing** turns on when `LANGSMITH_API_KEY` is set. LangChain/LangGraph calls are traced automatically; our own steps are named spans (`onboarding.turn`, `onboarding.extract`, `research.card_agent`, `planner.turn`, `planner.understand`, `planner.resolve_item`, `voice.transcribe`). Parallel research threads keep their parent trace via context propagation. Offline evals in LangSmith (datasets + experiments) follow once the golden conversations exist.
  - **Voice input** uses `st.audio_input` → OpenAI transcription (`gpt-4o-transcribe`, configurable). The transcript enters the same pipeline as typed text, so it adds no new trust path.
- **Rejected:** plain LangChain chains (no durable multi-turn state or interrupt); a swarm of chat agents (cost, no measured need); the OpenAI Decisions API as router (the key lacks `api.decisions.write`; kept as a config option, `CARTROUTE_ROUTER_BACKEND`).
- **Known limits:** prices on the Shop page are the synthetic demo world until real price sources land (P3/P4). Item resolution is lexical + LLM; the retrieval ablation (BM25/embeddings/RRF) is still to run. Trace inputs are not yet PII-masked.

## ADR-013 — Card offers change: dated, activatable, capped rules, refreshed weekly · 2026-11-29 · Accepted
- **Context:** card offers change (rotating quarterly categories, issuer promotions, targeted in-app offers such as Chase Offers / Amex Offers), so one-time research "defeats the purpose". The profile must also show which researched features are used for planning and which are ignored (e.g. 5% on gas).
- **Decision:**
  - `RewardRule` gains `offer`, `needs_activation` / `activated`, `max_reward_usd`, plus the existing `valid_from` / `valid_until`. The rules engine skips unactivated and out-of-date rules, so expired offers stop counting on their own.
  - **Two sources of offers.** Research asks for live and upcoming (60-day) offers with dates, caps and activation, cited like every other rate; ended offers are dropped. Targeted offers are not public, so the user reports them in chat ("10% back at Safeway, up to $5, until Dec 31"); these become `user-offer-*` rules that a research refresh keeps.
  - **Freshness:** each card records `rates_checked_on`; older than 7 days is flagged on Home, My profile and Shop, with one-click refresh. A scheduled background refresh belongs to the P4 scheduler (roadmap F3/F5).
  - **Caps:** the optimiser ranks stores with the full rate; the plan reports the capped reward and adds a note. Exact cap modelling is roadmap F7.
  - **Explanations:** every researched feature is classified as used / on hold for this user (with the reason: missing membership, not activated, no Apple Pay at that chain, not started, ended) / ignored (gas, dining, travel, or no confirmable store rule). Each plan stop names the rule that earned its reward.
- **Rejected:** logging into card accounts or scraping issuer apps for targeted offers (credentials, ToS; AGENTS.md hard rules); assuming every advertised offer is activated.

## ADR-014 — Items without prices stay on the trip; trips have a lifecycle · 2026-11-30 · Accepted
- **Context:** a request for "milk, bread and tomato" found no catalog match for tomato, and the itinerary silently showed only two items. Separately, the planned trip should be shown first, updated when items are added, and closed ("executed") when the shopping is done.
- **Decision:**
  - An item the planner can't price is **never dropped**. It is placed at a planned grocery stop (or, if nothing on the list is priceable, the nearest eligible store) and listed as "also pick up, no price data yet", outside the totals. Prices are never invented.
  - The planner thread keeps `plan_date`, `unpriced` and `past_trips`. Adding or removing items, or changing limits, on a planned trip re-plans without a second confirmation. "Mark done" (button) or saying "done shopping" archives the trip (date, stores, items, cost) and starts an empty list; store limits are kept, the day is not.
  - This is the basic form of P3's trip memory; receipts will close trips automatically in P3.
- **Why not ask the user to rename the item?** The point of the app is less typing; the item still belongs on the trip, and catalog coverage (P3 receipts, P4 store prices) is what removes the gap.

## ADR-015 — Live market: every grocery store in range, priced by parallel agents · 2026-11-30 · Accepted
- **Context:** the core of the product is to find *all* grocery stores near home (not a fixed list of chains), get current prices for whatever is on the list, and combine them with cards and offers. Receipts are history, not today's prices. The P4 plan assumed one hand-built website scraper per chain (Playwright), which covers only a few chains, is slow to build, and fights bot protection and terms of service.
- **Decision:**
  - **Discover** with OpenStreetMap Overpass: supermarkets, grocers, greengrocers and warehouse clubs within the radius, chains and independents alike (H Mart, PCC, Uwajimaya, Metropolitan Market…). Stores group into brands; chains and supermarkets rank first; the nearest `CARTROUTE_MAX_BRANDS` (15) are scanned. Flaky public servers: four endpoints, expired cache as a fallback, then a smaller radius (stated in the reply).
  - **Price agents, fanned out with LangGraph `Send`** (orchestrator–worker, one worker per brand, all in one superstep). QFC and Fred Meyer use the **official Kroger API** at the nearest store when keys are set. Every other brand gets a **web-search agent**: one search call for all list items, then structured extraction. Code validates: the price's URL must be among the search citations, the item must be on the list, the price plausible. Source kind (store site, weekly ad, Kroger API, delivery app) sets a confidence; delivery-app prices may carry markups and are labelled.
  - **Comparable units:** when any store prices an item by weight, all offers convert to pounds (one tomato at 0.25 lb → $/lb; a 25 lb case is a 25 lb pack you must buy whole); per-piece prices with unknown weight are left out rather than compared wrongly.
  - **Cache** (brand, item) → price or "not found" for 3 days, so re-planning is instant; a new list takes about 1–2 minutes.
  - The planner graph takes a `market` callable; with it, items are priced by name at plan time (no catalog matching), and unpriced items still stay on the trip (ADR-014).
- **Why web search instead of per-site scrapers:** it covers every store, including independents, with no site-specific code, at human-scale request volume, and every number is citable. Per-site scrapers remain an option for chains where search is thin.
- **Not doing: logging into store accounts** (e.g. Costco member prices). The assistant never enters passwords, and using a member session to collect prices conflicts with the sites' terms. Costco: public costco.com / delivery listings via search, plus receipts.
- **Measured live (2026-11-30, Bellevue):** 5 mi: 15 brands, every list item priced at 5–8 brands, 124 s cold. 10 mi: 15 brands / 129 stores, 4/4 items priced; plan: 1 stop, $9.96.

## ADR-016 — Committed synthetic runs live in `runs/synthetic/`; traces are PII-masked · 2026-12-01 · Accepted
- **Context:** the injection suite (its attack cases are synthetic by nature) and the λ/μ sweep on the demo world must be committed as run folders. But `check-runs` rejects synthetic data in `runs/`, and CI runs it strictly.
- **Decision:** such runs go to `runs/synthetic/`. `check-runs` checks that folder as its own root with synthetic data allowed; every other rule still applies (no fake model, `any_synthetic` present), and a run there with `any_synthetic: false` is an error. Top-level `runs/` stays real-data-only. Summaries carry a SYNTHETIC banner.
- **Security metrics:** "before defenses" = the attacker's effect appears in the raw structured LLM output; "after defenses" = it survives code validation into what the planner, the saved profile or the user would get. Attack success rates with 95% Wilson CIs.
- **Tracing:** PII masking via `traceable(process_inputs/process_outputs)` for our spans, plus a global `Client(anonymizer=…)` for LangChain's LLM runs (LangSmith supports both; `LANGSMITH_HIDE_INPUTS` can only hide everything). Chosen over hiding all inputs so that traces stay useful for debugging.

## ADR-017 — Receipts, purchase history and preferences (P3 memory) · 2026-12-01 · Accepted
- **Receipt agent:** images go to the vision model, PDFs to their text layer; structured lines are validated in code (lines must reconcile with the printed subtotal within $0.05, implausible amounts dropped, 13–19-digit runs redacted, store mapped to a chain). Each line also gets the shopper-level item ("KS ORG A2 4C" → "a2 milk"). Verified live on a Walmart photo, a Costco PDF and an India Metro photo: all reconciled exactly.
- **Storage split (PLAN P3):** purchase history is a SQLite time series (range queries); preferences live in the LangGraph `Store` under `("user", uid, "prefs")`, each with source, updated_at and confidence. Write policy: explicit statements are written immediately and win; inferred preferences need 3+ purchases and never overwrite an explicit one.
- **Use:** preferences become hints for the price agents; recent receipt prices (≤ 60 days) fill in where a brand had no live price, and a live price always wins. A receipt dated within 3 days of the planned trip closes it and records the actual spend.

## ADR-018 — Compaction + structured memory adopted (E3) · 2026-12-01 · Accepted
- **Measured:** `runs/synthetic/…_e3_memory` (synthetic shopper histories, 4 users × 6 sessions × 30 turns, 19 probes): recall 100% vs 100%; prompt tokens per turn 5,123 → 1,488 (−71%, 95% CI 70–71%). Pre-registered rule met → adopt.
- **Mechanism:** at the first turn boundary past 60% of a 4k-token budget, the memory writer stores lasting preferences, then older turns become a running summary; the model sees preferences + summary + the last 6 turns.
- **Prompt caching:** prompts put fixed instructions first with a per-role `prompt_cache_key`. The measured cached-token share was 0%: our prompts are under the provider's 1,024-token caching minimum. Caching is therefore not claimed as a saving.
- **Limits:** synthetic conversations; recall scored by keyword; one model family.

## ADR-019 — Scheduler, fault tolerance and the price judge (P4/P5) · 2026-12-01 · Accepted
- **Scheduler:** `cartroute scheduler --once | --hour H`. Trips dated today/tomorrow are re-priced and re-planned (a planner entry point that skips the chat and the confirmation) and the change is posted to the chat; stale cards are re-researched and parked for review at the next sign-in. A plain daily loop instead of APScheduler: one job, no extra dependency; cron/launchd keep it alive.
- **Fault tolerance per price agent:** one retry with backoff (searches are idempotent reads), a per-brand circuit breaker (3 failures in 6 h), the last known price as a labelled *stale* fallback, and an anomaly flag when a price moves > 50% from the last one seen; stale/anomalous rows get half confidence.
- **Judge criterion:** the planner's explanations are produced by code from solver output, so "explanation faithfulness" would be trivially 100%. The LLM step that can be unfaithful is price extraction, so the judge checks *is this extracted price supported by the search notes?* (binary, reasoning first, judge = gpt-5.5 ≠ extractor gpt-6.2-sol). Live: 22/22 perturbed rows rejected, 24/25 real rows accepted (`runs/synthetic/…_judge_price_faithfulness`). κ (human–human, judge–human, with CIs) needs a human labelling pass (not done; agreement with an AI labeller is κ 0.96).

## ADR-020 — Official Kroger API for QFC / Fred Meyer · 2026-12-01 · Accepted
- With real Kroger API keys (Products API, client-credentials, `product.compact` scope; Locations needs no extra scope), the nearest store of each Kroger chain is priced exactly per location in ~10 s (vs 30–60 s for a web-search agent).
- Kroger search is fuzzy ("paneer" returned frying pans and a ready-made Palak Paneer): a product is used only if its name contains the item's words (plural-safe), prepared dishes are skipped unless the item asks for one, and a stated brand preference is required; package sizes are parsed.

## ADR-021 — Receipt-line resolution: hybrid retrieval + LLM pick-or-abstain (retrieval ablation) · 2026-12-01 · Accepted, provisional on label review
- **Task:** map a receipt line ("KS ORG A2 4C", "DKB RW ORG") to the shopper's canonical item (`evals/datasets/real/canonical_items.yaml`, 139 items incl. household, baby and non-grocery categories). Aliases are generic synonyms and Hindi names only, never the receipts' abbreviations, so the vocabulary does not leak answers.
- **Data:** all 119 lines of the 13 real redacted receipts. Gold labels are **AI-drafted** (`labelled_by` records the AI drafter, `needs_human_review: true`), so the run records `labels_ai_drafted: true`. They are not synthetic, because the inputs are real receipts, so the run sits in `runs/`, not `runs/synthetic/` (ADR-016), following the precedent of the card-research gold set. The maintainer spot-checked them and a second agent re-checked every line (Dec 9); `make review-labels` supports a full human review.
- **Measured** (`runs/20261201T204738316040Z_retrieval_ablation`, 117 scored lines, 95% bootstrap CIs): top-1 exact 63.2% [53.8, 71.8], BM25 + char 3-grams 78.6% [70.9, 85.5], embeddings 79.5%, RRF hybrid 81.2%, + history prior 82.1%, **hybrid → LLM 86.3% [79.5, 92.3]**, history → LLM 86.3%. The LLM arm adds about 2 s per line (mean 3.1 s, p95 5.3 s vs 1.05 s for the hybrid).
- **Decision (pre-registered rule, PLAN §4: simplest arm within 2 points of the best top-1):** `llm` (hybrid RRF → `gpt-6-luna` picks from the top 10 or abstains). Its CI overlaps the hybrid's, so the gain is suggestive, not significant at n = 117. The rule decides on point estimates.
- **Why the LLM is still worth it:** it abstains well. When it answers it is right 98.1% of the time; 14 abstentions with 92.9% precision. The cascade asks the user on abstention instead of filing the wrong item. Almost every remaining miss is a recall failure: the gold item was not in the top 10 (brand-only lines such as BOUNTY, PALMOLIVE, MGNM MINI, 32D FZ JKT). The next gain is the learned alias table / history prior once mappings are confirmed by a human, not a stronger reranker.
- **History prior:** +0.9 points over hybrid alone. Most repeats (A2 milk, salad kits) were already resolved, and the prior is fed AI-drafted gold. It is kept in the cascade at zero cost, because it encodes confirmed mappings.
- **Re-run** after label review: `make retrieval-ablation` (the Dec 9 agent pass fixed 2 of 119 labels; not yet re-run). If the choice changes, amend this ADR.

## ADR-022 — Final choice: what ships, and why (P5) · 2026-12-03 · Accepted (E2 decided Dec 5; judge κ vs an AI labeller 0.96, human κ not done)
Every number below comes from a run folder listed in [RESULTS.md](../RESULTS.md).

| Decision | Chosen | Rejected | Evidence | Status |
|---|---|---|---|---|
| Planning (E1) | LLM for language, **exact solver** for the plan | LLM-only plan | Re-run Dec 5 (per-problem CIs): Sol matched the solver (0.00% gap, 0/18 violations, CI 0–17.6%); Luna 16.7% violations (CI 5.8–39.2%), 0.00% gap on valid plans. (First run Dec 1: Luna +1.90%, 11% violations.) Pre-registered rule met for Luna, not for Sol on these small lists (≤ 8 items, 10 stores). The solver stays: exact by construction, < 0.1 s vs ~10 s, auditable, no arithmetic in the LLM | Decided; CIs to be recomputed (re-run `make e1`: the committed run bootstrapped repeats as independent) |
| Price retrieval (E2) | Orchestrator + one price agent per store brand (LangGraph `Send`) | One agent for all stores | Dec 5 run: Multi-agent coverage 48.3% vs 19.7% (+28.6 pts [21.8, 34.3]); p95 latency 109 s vs 233 s; usable plans 100% vs 56% clean, 100% vs 57% under 20% faults; pre-registered rule met | Decided |
| Memory (E3) | Compaction + structured memory | Full history | Recall 100% vs 100%; tokens/turn −71% (CI 70–71%) | Decided (synthetic sessions) |
| Receipt-line → item (retrieval ablation) | Hybrid RRF → LLM pick-or-abstain | exact, BM25, embeddings, hybrid, +history | top-1 86.3% (CI 79.5–92.3) vs hybrid 81.2%; abstains correctly 92.9% | Decided: labels maintainer spot-checked + agent full pass (Dec 9) |
| Card research | Per-card agents, cited sources, in-store channel / eligibility checks | Uncited or online-only rates | 33/33 effective in-store rates correct on the issuer gold set | Decided (gold not human-verified) |
| Security | Validation in code after every LLM step; PII-masked traces | Prompt-only defences | Raw LLM output attacked 12/38; after code validation 0/38 (Wilson CI 0–9%) | Decided (synthetic attacks) |
| Price-faithfulness judge | gpt-5.5, reasoning-then-verdict, binary | — | 22/22 perturbed rows rejected; 24/25 real rows accepted; κ 0.96 vs an AI labeller | Decided; human κ not done |
| Stop / mile trade-off (λ, μ) | λ = $5/stop, μ = $0.67/mi defaults | — | Sweep on the real snapshot: λ $0 → $40 cuts stops 3.00 → 1.33; μ barely matters below $3/mi (2–3 mi round trips) | Decided (real prices, synthetic lists) |

**Cost and latency (observed):** a new list's live scan takes ~1–2 min for ~15 store brands (cached 3 days); Kroger chains ~10 s; receipt extraction 10–18 s; card research ~1–2.5 min for 4 cards in parallel. A connection outage invalidated the first E2 run (Dec 1) and the OpenAI project's spend limit stopped the re-run (Dec 3); every LLM feature is unavailable until it is raised.

## ADR-023 — Which store brands a live scan covers · 2026-12-08 · Accepted
- **Context:** the scan prices at most `max_brands` (15) brands to bound cost and latency. Ranking by distance alone dropped Walmart and Costco in Bellevue (FAILURE_LOG Dec 8).
- **Decision:** tiers, nearest first within each: (0) the shopper's chains: memberships and chains on their receipts; (1) known chains in `config/chains.yaml`; (2) independent supermarkets and warehouse clubs; (3) small grocers. The cap stays at 15 (`CARTROUTE_MAX_BRANDS`).
- **Why:** the shopper's own and the major chains are where card rules, memberships and receipts apply; independents still fill the remaining slots. **Trade-off:** with 11 known chains, only ~4 independents fit.

## ADR-024 — Prices are for a specific store, with a store → city → radius fallback · 2026-12-08 · Accepted
- **Decision:** each brand is priced for its store nearest home (OSM address). The web agent searches that store first, then another store of the chain in the same city, then one within the search radius, never outside it; every row carries `location_scope` (store / city / nearby / unknown) and `location`. Confidence is scaled by scope (1.0 / 0.9 / 0.8 / 0.7). Kroger API rows are store-level. The cache key includes the target store id.
- **Limitation:** a brand's price is applied to all of its stores in the radius (the solver picks the store for travel); per-store prices for every store of a chain would multiply searches by the number of stores.

## ADR-025 — Production monitoring: own run records + LangSmith, online evals, alarms · 2026-12-08 · Accepted
- **Decision:** every agent run (chat turn, list confirmation, scheduled re-plan; since Dec 8 also onboarding turns, card research, receipt reading, voice and memory compaction) writes a run record to `monitoring.sqlite`, our own trace store that works without LangSmith: execution status, task outcome, stop reason, latency, LLM calls, tokens and cost per model plus web-search calls, the sampled judge and speech-to-text (ADR-030; OpenAI list prices in `config/model_prices.yaml`, unknown models reported as unknown, never $0), price coverage, store failures, and the LangSmith trace id. Deterministic online evals run on every record (money reconciles, stop limit, reply amounts grounded in solver output, coverage); an LLM judge (gpt-5.5) checks 1 in 10 freshly scraped prices against their notes in a background thread. Eval results are also attached to the LangSmith trace as feedback. Six alarm rules (error rate > 10%, p95 > 180 s, coverage < 50%, store failures > 30%, online-eval failures > 5%, cost > $5 per window; rate alarms need ≥ 5 runs) are checked by the scheduler, the Monitoring page and `cartroute monitor` (exit 1 when firing, so cron/CI can page). User ids are stored only as salted hashes.
- **Rejected:** LangSmith-only monitoring (nothing when the key is absent, and the course asks for traces stored in a database); a metrics stack such as Prometheus/Grafana (too heavy for a single-host demo; revisit with the deployment).

## ADR-026 — Offline eval gates in CI · 2026-12-08 · Accepted
- **Decision:** CI runs, after tests, two deterministic evals on the frozen real-price snapshot: solver vs brute force / MILP (`verify-snapshot`, fails on any disagreement) and E0 with `--gate` (fails if any feasible baseline beats the exact solver). LLM-judge evals stay out of CI (cost, keys); they run live and online.


## ADR-027 — Two run modes: local, and a gateway-based container stack for AWS · 2026-12-08 · Accepted
- **Context:** the course's deployment pattern (Week 5 Day 1, §3.14–3.15) puts an API gateway in front of the app server, and an LLM gateway and an MCP gateway between the agent harness and the outside world. Each provider key should sit in one place, and egress should be limited per container. CartRoute ran as one process holding every key. The hosting decision is still open, so the stack must run unchanged on a laptop and on one AWS Lightsail instance, and nothing is deployed yet.
- **Decision:** `CARTROUTE_DEPLOY_MODE` = `local` (default; unchanged behaviour) or `aws`. In `aws` mode, one image runs six containers (`deploy/compose.yaml`):

  | Container | Role | Holds | Network |
  |---|---|---|---|
  | `edge` (nginx) | API gateway: the only public port, per-IP rate and connection limits, 15 MB body cap, websocket proxy, security headers; TLS here or at a Lightsail load balancer | nothing secret | public + frontend |
  | `app` | Streamlit UI + LangGraph agents (the harness); sign-in | its own gateway key and MCP token | frontend, backend, egress (LangSmith only) |
  | `scheduler` | daily re-pricing | its own gateway key and MCP token | backend, egress (LangSmith only) |
  | `llm-gateway` | OpenAI-compatible proxy: pinned-model allow-list, no streaming, per-user rate limit, daily budgets (service and per user), card-number guardrail, one retry, usage ledger (tokens, web-search calls, cost) | the only `OPENAI_API_KEY` | backend + egress |
  | `mcp-gateway` | caller tokens, per-caller tool allow-list, **pinned tool definitions** (a changed description or schema hides the tool: rug-pull defence), per-user rate limit, card-number guardrail on arguments, a **60-s signed token per call** (caller, user, tool), audit log (metadata only) | caller tokens, signing key | backend + tools (no internet) |
  | `mcp-tools` | MCP server `cartroute-tools`: `geocode`, `discover_stores`, `kroger_locations`, `kroger_search_products`, `kroger_product`; refuses any call without a valid gateway token for that tool | Kroger keys, signing key | tools + egress |

- **Users:** the app tags every LLM and tool call with a hashed user id (`X-CartRoute-User`), so limits and budgets apply per user without the gateways ever seeing who the user is.
- **Model router:** not added. Each agent role pins its model in config, and the LLM gateway's allow-list is exactly those ids, so a model can't change without the evals changing with it (Week 5: pin model versions).
- **Not added:** one container per task or session (§3.14). The agents run inside the app process. Per-session isolation is the next step if users share a host at scale; today the blast radius is limited by the gateways (no keys in the app, tool allow-list, budgets).
- **Rejected:** LiteLLM / a hosted gateway. A hosted gateway is one more dependency and account. LiteLLM is a large proxy whose policies we'd configure rather than show. Ours is about 300 lines with tests for each policy, and it can be swapped for LiteLLM later without app changes: the app sees an OpenAI-compatible base URL. The web-search tool stays OpenAI-hosted (it runs inside the model call, so it goes through the LLM gateway, not MCP).
- **Verified:** offline tests for every policy, plus a full HTTP test (client → MCP gateway → guarded tool server); `deploy/local_stack.py` runs the five services without Docker and was checked live; CI builds the image and checks the wiring of the six-container stack on every push (no real keys).
- **Remaining for a real deployment:** TLS certificate, secrets in SSM Parameter Store, backups of the `app-data` volume, alert delivery, egress allow-list for the app's LangSmith traffic. See `deploy/aws/README.md`.

## ADR-028 — Price sources: the store's own website before delivery apps · 2026-12-08 · Superseded by ADR-029 (the order is now enforced in code, not the prompt)
- **Context:** the Dec 8 live scan priced Safeway and PCC from DoorDash and Costco and Target from Uber Eats. Delivery apps publish store-specific prices that search engines index, but their prices are usually marked up over in-store prices, and in-store accuracy is the product's point.
- **Decision:** the web price agent now tries, in order: the chain's own website or weekly ad for the shopper's store; the same for another store in the city; only then a delivery-app listing (store, then city); then any store of the chain in the radius. Delivery-app rows keep `source_kind = delivery_app`, are flagged `online_only`, and are labelled on the plan.
- **What the solver does with source and confidence:** it **does not use confidence** (0.6–1.0 per source and location): confidence is shown, never optimised on. One source rule applies: when the same product at the same store has both an in-store price and an online-only price, the in-store one is used (ADR-008). A delivery-app price that is the only price is used as-is, so it can make a store look more expensive than it is. Correcting for markup needs measured markups per app and chain, which we don't have.
- **Not done, and why:**
  - **Costco:** costco.com has no warehouse prices (online prices include delivery). Its search pages are disallowed in robots.txt, and a product page returned HTTP 429 to a plain request. Accurate Costco prices come from the user's own receipts.
  - **Safeway** allows crawling (robots.txt). A plain fetch gets no prices; they render in the browser for the chosen store. In a real browser, without signing in, safeway.com listed bananas at $0.19 each ($0.59/lb) for its default store, against $0.32–0.89 for Safeway bananas on DoorDash and Uber Eats in our scans. A headless-browser scout per chain (Playwright, human pace, store set by ZIP; ADR-015) is therefore feasible and is the next accuracy step. It isn't built yet: it needs per-site code and handling of bot protection, and the capstone deadline is Dec 10.
- **Measured (Dec 8, same 2 items × 15 brands, empty caches):** own-website prices went from 3 of 23 to 6 of 24 with the new order (Target moved from Uber Eats to target.com). Delivery apps still supply most independent-grocer and Safeway/PCC prices, because those sites don't expose prices to search.

## ADR-029 — Strict price-source order, enforced in code · 2026-12-08 · Accepted

**Context.** ADR-028 asked the price agent, in its prompt, for the chain's own website before delivery apps. Measured: only 6 of 24 web prices came from a store's own site; the model still preferred delivery-app and aggregator pages (once a restaurant-review site). The requirement: accurate prices, in a fixed order, for every store, Costco included.

**Decision.** Every brand is priced in passes, each only for the items still unpriced:

1. **The store's own website or weekly ad.** The hosted web-search tool is restricted to the chain's domains (`websites` in `config/chains.yaml`; an independent's OSM `website` tag, minus social and listing sites). QFC / Fred Meyer: the Kroger official API.
2. **Delivery apps.** Search restricted to instacart.com, doordash.com, ubereats.com.
3. **The shopper's receipts** (past trips), then
4. **the last price seen** (cache), labelled stale with its age.

Code enforces it, not just the prompt: a row whose cited URL is not on the pass's domains is dropped, and the source kind is set from the pass, not from the model. Anything else (aggregators, review sites, coupon sites) is never a price source. A cached "not found" now keeps the last real price, so step 4 works after a miss. Costco's site shows online/delivered prices, so a costco.com price counts as online-only (in-store and receipt prices win ties). The E1/E2 experiments and recorded snapshots keep their original single pass (`source_order=False`) so their results stay comparable.

**Measured (live, Dec 8, 2 items × 15 brands, empty cache, 83 s).** Own website / weekly ad: **17 of 28** prices (was 6 of 24), Kroger API 4, delivery apps 5 (Costco 2 via Uber Eats, PCC 2 via DoorDash, Uwajimaya 1 via Instacart), unpriced: India Metro, H Mart, two small grocers (no site, no listing found). The domain filter is honoured by the live model.

**Not done.** A browser (Playwright) scout is not needed for the chains measured: restricted search reached safeway.com, target.com, walmart.com and traderjoes.com prices. It stays on the roadmap (F12) for sites whose prices only render in a browser. Some cited pages are category or bundle pages rather than the product page; the sampled judge checks support, and a product-page requirement is a possible next step.

**Addendum (same day, after an independent price check).** A reviewer fetched the cited pages of the 22 priced rows: 7 cited category, bundle, store or home pages, and one price was wrong (Safeway eggs extracted as $3.99; the page shows $1.99). Added, in code:
- **Product pages only:** home, category, bundle, store-landing and city-landing pages are rejected (`not_a_price_page`); delivery-app store listings and weekly ads are allowed.
- **Quoted evidence:** the extractor must copy the notes' sentence that states each price; code checks the price is in that sentence and the sentence and price are in the research notes (`evidence_problem`). This catches an extractor that changes a price, not a search model that misreads a page (the sampled judge covers that).
- **Online storefronts on the store's domain** (sameday.costco.com, delivery.pccmarkets.com) count as delivery-app prices.
- **Pack counts:** counted goods (eggs) are compared per the common pack size (e.g. per 12); a row with an unknown count is left out.
- From the code review: a failed website pass now stops (a delivery price may not stand in for it in the cache); OSM website tags pointing at delivery apps or holding several URLs are cleaned; configured domains are normalised; the anomaly flag compares like with like; price coverage no longer counts stale fallbacks (`stale_used` is reported separately).

Re-run live (empty cache, 77 s): fewer rows survive (Whole Foods and Walmart pages were category pages and are now rejected), but every surviving web row cites a product page or listing. **Accuracy over coverage**, by design; an item with no acceptable source falls back to receipts, then the last price seen.

**ADR-027 addendum (2026-12-08, after an independent security review).** Fixed: one internet-facing network per service (the shared `egress` network let the app reach `mcp-tools` directly; CI now asserts it can't, and that the tool server refuses unsigned calls); the LLM gateway refuses JSON with repeated keys (what it checks must be what the provider reads), `background` and `n>1` requests (unmeterable), reserves $0.05 per in-flight request under a lock (parallel calls can't all pass one budget check), budgets the `anonymous` tag like any user, and no longer resends after a read timeout (it may be billed); the card guard no longer skips text starting with `data:` or under a `data` key, checks dict keys and dotted separators; judge threads and async clients keep the user tag; `make_env.py --ci` won't overwrite real env files outside CI; the `live-evals` workflow shows a warning when the secret is missing instead of a silent pass; nginx documents real-IP handling behind a load balancer. The two items left open here were fixed the same day (second addendum below).

**ADR-027 second addendum (2026-12-08).** The two open items are fixed. (1) A tool token now carries a SHA-256 of the canonical JSON arguments and a random id; the tool server refuses a token used with other arguments or a second time (ids kept until expiry), so a captured token can't be replayed or re-aimed inside its 60 s window. Tested end to end over HTTP (swapped arguments refused, first use works, replay refused). (2) Transcriptions are metered by `audio_input` tokens (else `input`), or by `per_minute` for duration-billed models; a transcription without a usage block is charged the $0.05 reservation and flagged as an estimate, never $0. Multipart requests are now checked like JSON ones: `stream=true`, `response_format` other than json/verbose_json (no usage to meter) and repeated form fields are refused. Pricing checked on the OpenAI pricing page (gpt-4o-transcribe $2.50 / $10 per 1M, about $0.006/min).

## ADR-030 — End-to-end cost per run · 2026-12-08 · Accepted
- **Context:** run records counted model tokens only, so the Monitoring page under-reported cost: a 2-item × 15-brand scan measured $0.72 at the gateway, $0.59 of it hosted web-search calls (FAILURE_LOG, Dec 8). The judge's background calls and speech-to-text were not counted at all, and onboarding, card research, receipts and compaction weren't recorded as runs.
- **Decision:** every run records four parts and their total: model tokens (search-content tokens included, as OpenAI bills them as input), hosted web-search calls counted from the model responses × $0.01, the sampled judge (measured in its own counter and added to its run's row with an atomic upsert, whether it finishes before or after the run is saved), and speech-to-text (from the transcription's usage). Every LLM-using action is a run (`onboarding.turn`, `cards.research`, `receipt.extract`, `voice.transcribe`, `memory.compact`, besides the planner and scheduler runs); non-planner runs skip the plan checks. The Monitoring page shows cost by component and by run kind, cost per run, and the web-search count. Costs that are not per query are stated beside it: Kroger, OpenStreetMap and Nominatim are free tiers ($0); hosting is a fixed $12–24/month on Lightsail (2–4 GB) in aws mode, $0 locally.
- **Consequence:** app-side cost and the LLM gateway's ledger now count the same things; the gateway remains the enforcement point for budgets in aws mode.


## ADR-031 — No headless-browser price scouts · 2026-12-09 · Accepted
- **Context:** sites that need JavaScript (Safeway) or show no warehouse prices (Costco) fall back to delivery apps. A headless-browser scout (Playwright, Chromium) was planned as F12 to read the stores' own search pages at human pace.
- **Evidence (Dec 9, one page per site, 4 s apart, robots.txt checked first):**
  - robots.txt disallows search on target.com and walmart.com; traderjoes.com refuses robots.txt itself (403).
  - wholefoodsmarket.com answers a headless browser with 403; pccmarkets.com with a Cloudflare challenge.
  - safeway.com loads the page frame with a default Oakland store (5100 Broadway) but no product grid. A second attempt timed out after 60 s.
  - costco.com search has no grocery staples such as paneer, and its own page says warehouse items may not be online.
- **Decision:** don't ship browser scouts. Each remaining path would mean getting around bot detection, or signing in and choosing a store on someone's account. Both are against the "personal use, human pace, no evasion" rule (ADR-029). Playwright was removed from the dependencies.
- **Consequence:** the source order stays as in ADR-029: own website via domain-restricted search, delivery apps, receipts, last cached price. Receipts remain the best source for Costco warehouse prices and for India Metro.

## ADR-032 — The price judge is an LLM, not an encoder or the Decisions API · Accepted
- **Context:** the course covered encoder judges (Jev, Laya) and the OpenAI Decisions API as fast, cheap alternatives to an LLM judge. The online judge answers one binary question: is this extracted price supported by the research notes it came from?
- **Options:**
  - **OpenAI Decisions API:** returns HTTP 403 for the course key, which lacks the `api.decisions.write` permission. The same happened when it was tried as the router (FAILURE_LOG).
  - **Jev:** needs a TypeSafe API key and model name, which the project doesn't have.
  - **Laya:** would need hosting and labelled training rows.
- **Decision:** keep the LLM judge (gpt-5.5, a different model from the extractor; binary verdict, reasoning first; 1 in 10 fresh prices, in a background thread).
- **Why:**
  1. The check needs reasoning. The judge finds one product in up to 6,000 characters of notes and matches its size, including per-lb and multi-pack arithmetic. The course frames encoders as "System 1" classifiers and LLMs as the choice when the judge must reason.
  2. The System-1 layer already exists in code, free and on every row: the price must be quoted word for word in the notes, and the source must be a product page.
  3. Volume is low. In a measured demo session the judge cost $0.01 of $1.63; web searches cost $1.10.
- **Revisit when:** a Decisions-enabled or Jev key is available, or volume grows. The judge test set (22 corrupted and 25 real rows) can score both judges. The choice should follow agreement with human labels (κ), which needs a human labelling pass (agreement with an AI labeller: κ 0.96). An encoder screening every row, with the LLM judging only uncertain ones, is the likely design at scale.

## ADR-033 — Store-browser price agent: built, opt-in, honest about what sites allow · Accepted (supersedes ADR-031)
- **Context:** the requirement is the price at the store the shopper would visit. Web search can't give it: it reads pages as an anonymous visitor and can't pick a store. In a real browser, signed out, safeway.com, target.com, walmart.com and costco.com all price for a chosen store; costco.com labels these "Selected warehouse price shown" for warehouse items. 13 of 30 agent prices were within 5% of those store prices (`make price-quality`).
- **Built (`agents/store_browser.py`):** one generic agent for any chain with a website, no per-chain code.
  - It finds the store's own page by web search restricted to the chain's domain, and follows that page's "Shop this store / Make this my store / Set as my warehouse" control. The choice lives in the agent's own browser profile, never the user's account.
  - It searches with the site's own search, where robots.txt allows it, and learns each site's search URL.
  - Otherwise it re-reads, with the store selected, the product page that web search found.
  - Rows are kept only if the price and product name appear next to each other on the page. Prices labelled online or delivered are rejected. A row is tied to the store only if the page shows its street address (else its city).
  - It records sales, offers and coupons shown on the product's tile. A screenshot is kept as evidence.
  - It runs Kroger API → store browser → web search → delivery apps → receipts → stale. `CARTROUTE_BROWSER_CDP_URL` points it at a remote browser.
- **Rules kept:** robots.txt honoured (RFC 9309), human pace, one page at a time. A "verify you are human" page or a page without prices stops that chain. No stealth, no CAPTCHA solving, no residential proxies.
- **Measured (live, Bellevue, 15 brands):**
  - Safeway, Target and Whole Foods load and select the store, but serve no prices to a browser under automation (`navigator.webdriver`).
  - Walmart shows a human check.
  - Costco's product pages load blank.
  - Target and Walmart search paths are disallowed by robots.txt.
  - Trader Joe's product pages work ("My Store: Bellevue", bananas $0.23).
  - Whole Foods search worked in one exploratory run, but for its default ZIP rather than the chosen store.
  - The full scan produced no store-page rows. It then stopped on the OpenAI project's spend limit.
- **Decision:** ship the agent **opt-in** (`CARTROUTE_STORE_BROWSER=1`). It slows a scan by ~100 s per brand, and today the large chains withhold prices from it. Hiding automation would be evasion. A remote cloud browser faces the same detection, from datacenter IPs, so it doesn't change the picture.
- **Accurate prices for the large chains, without evasion:**
  - QFC/Fred Meyer: the Kroger API, already in use.
  - Receipts.
  - A user-present refresh in the user's own browser. This is how the store-verified ground truth was collected.
  - Walmart's affiliate API, which needs a partner account.
  - Delivery-app prices are labelled as estimates.
