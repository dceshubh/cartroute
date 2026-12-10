# CartRoute — capstone report

*AI System Design cohort · individual project · repo: `dceshubh/cartroute`*

## 1. Problem, scope, headline

**Problem.** For a 10–30 item grocery list, which nearby stores should you visit, what should you buy at each, and which card should you pay with? Prices differ by store and week; memberships (Costco, Prime), employee discounts and card rewards (2–5%, conditional on store, membership or Apple Pay) change the real cost; and every extra stop costs time and miles. No consumer tool combines *your* products, *your* cards and a multi-store route.

**Scope.** A chat-first planner: describe yourself once, log groceries in plain words, ask for a trip, get an itinerary that is provably cheapest under your constraints, edit it in conversation, close it with a receipt. Bellevue, WA is the test area; nothing is hard-coded to it.

**Headline.**
- The core works end to end on live data: the nearest 15 store brands (129 stores) within 10 mi, independents included; every list item priced by parallel price agents (Kroger API for QFC/Fred Meyer, cited web prices for the rest); exact plan in < 0.1 s.
- The exact solver is the right planner: planning with an LLM alone, gpt-6-luna put items at stores that don't sell them in 16.7% of plans (95% CI 5.8–39.2%); gpt-6.2-sol matched the solver but takes ~7 s per plan (median) vs < 0.1 s (E1).
- One price agent per store brand beats a single agent: 2.5× the prices found, half the p95 latency, and a usable plan every time even with 20% of model calls failing (E2).
- Memory compaction keeps recall at 100% with 71% fewer tokens per turn (E3, synthetic sessions).
- Every LLM step is followed by code validation: 0/38 injection attacks survive (95% CI 0–9%).

## 2. Architecture and the evolution ladder

```
Streamlit UI ── Assistant (onboarding agent) ── My profile (cards/offers, memory) ── Shop (planner)
                                                                                    │
           LangGraph planner: understand → update_list → resolve → confirm(interrupt) → plan
                                                                                    │
                     live market: OSM discovery → Send fan-out: price agent per store brand
                                  (Kroger API | web-search + extraction) → validate → cache
                                                                                    │
                     exact solver (store subsets × pack knapsack × card rules × TSP) ── verifiers
   memory: purchase history (SQLite) · preferences (LangGraph Store) · compaction · scheduler
   aws mode: nginx edge → app → LLM gateway → OpenAI;  app → MCP gateway → MCP tool server → Kroger/OSM
```

Diagrams generated from the real graphs: `docs/diagrams/planner_graph.mmd`, `docs/diagrams/market_graph.mmd`. Detailed HLD: `docs/HLD.md`, `docs/hld.html`.

**Evolution ladder (baseline before complexity, AGENTS.md):**

| Step | What was added | Why (evidence) |
|---|---|---|
| 0 | Deterministic exact solver + independent verifiers on a synthetic world | Baseline that is correct by construction (E0, `make verify`) |
| 1 | LLM onboarding (extract → validate → confirm) | Messy natural language; code keeps it safe |
| 2 | Per-card research agents in parallel, citation-grounded | Rates change and must be sourced; parallel cut wall-clock |
| 3 | LangGraph planner with `interrupt` confirmation and checkpointed threads | Multi-turn edits, human in the loop, persistence |
| 4 | Live market: OSM discovery + `Send` fan-out of price agents | Stores near me beyond a fixed chain list (product requirement); E2: +28.6 pts coverage, p95 109 s vs 233 s |
| 5 | Kroger API path | Exact per-store prices, 10 s vs 30–60 s per brand |
| 6 | Receipts, purchase history, preferences (LangGraph Store) | Your products and real paid prices |
| 7 | Compaction + memory writer | E3: same recall, −71% tokens |
| 8 | Fault tolerance, scheduler, security suite, tracing | Production behaviour under failure and attack |

## 3. Data, ingestion, retrieval

- **Prices:** live, with provenance on every row (`source`, `source_ref` URL or Kroger product@location, `captured_at`, confidence). Sources, in a strict order enforced in code (ADR-029): the store's own website or weekly ad (search restricted to its domains; Kroger API for QFC/Fred Meyer), then delivery apps (Instacart/DoorDash/Uber Eats), then the user's receipts (≤ 60 days), then the last cached price (labelled stale). Only product pages with the price quoted in the research notes are accepted. A real snapshot (10 brands, 127 prices) is frozen for replayable experiments.
- **Stores:** OpenStreetMap Overpass (supermarket, grocery, greengrocer, wholesale; department stores only for known chains), cached 7 days, four endpoints and fallbacks.
- **Receipts:** 13 real receipts (Costco, Walmart, Whole Foods, India Metro) transcribed and redacted; uploads go through the vision/text receipt agent, validated by reconciliation with the printed subtotal.
- **Cards:** research agents with issuer citations; a 33-case gold set of effective in-store rates.
- **Retrieval (receipt line → item):** exact/alias, BM25 over character n-grams, embeddings, hybrid RRF, + history prior, + LLM pick-or-abstain. Chosen: hybrid → LLM pick-or-abstain, **86.3% top-1 [79.5, 92.3]** vs 63.2% exact; abstains correctly 92.9%. Labels AI-drafted, under human review.
- **Item → product at a store:** the price agents search by item name; Kroger results must name the item (plural-safe), skip prepared dishes, honour stated brand preferences; units are normalised ($/lb for loose produce, whole packs for bulk).

## 4. Evaluation method and results

**Method.** Every number comes from a run folder (`runs/` real data, `runs/synthetic/` synthetic data, labelled); runs record git SHA, models and dataset provenance; `check-runs` blocks fake models and unlabelled synthetic data in CI. Decision rules were pre-registered (PLAN §4). CIs: bootstrap (resampling problems, not repeats) or Wilson for rates. Live infrastructure errors (rate limits, outages) are excluded from metrics and counted.

| Experiment | Data | Result [95% CI] | Decision |
|---|---|---|---|
| E0 baselines vs solver | real prices, synthetic lists (n=3) | Greedy per-item cheapest +31% and breaks the stop limit on 2/3 lists; best single store +$9.85; nearest store covers 1/3 lists | Exact solver |
| Solver verification | real snapshot | 45/45 vs brute force, 63/63 vs MILP | Verified |
| E1 LLM-only vs solver | real prices, synthetic lists | Luna violates rules in 16.7% of plans [5.8, 39.2] (items bought where they aren't sold); Sol 0/18 [0, 17.6]; both 0.00% cost gap on valid plans | Keep solver |
| E2 multi-agent vs single agent | live prices, synthetic lists | Multi-agent coverage 48.3% vs 19.7% (+28.6 pts [21.8, 34.3]); p95 latency 109 s vs 233 s; usable plans 100% vs 56% clean, 100% vs 57% under 20% faults | Adopt multi-agent |
| E3 memory | synthetic sessions (4 shoppers × 6 × 30 turns) | Recall 100% vs 100%; tokens −71% [70, 71] | Adopt compaction |
| Retrieval ablation | 119 real receipt lines (labels: maintainer spot-check + agent full pass) | 86.3% top-1 [79.5, 92.3] | LLM pick-or-abstain |
| Card research | real issuer facts (AI-compiled gold; maintainer spot-check + agent full pass) | 33/33 effective rates | Ship |
| Security | 38 synthetic attacks × real models | Raw LLM output 12/38 attacked → 0/38 survive code validation [0, 9%] | Ship |
| Judge (price faithfulness) | live scan + perturbed copies | 22/22 perturbations rejected; 24/25 real accepted; κ 0.96 vs an AI labeller (46/47) | Ship; human κ not done |
| λ/μ sweep | real snapshot | λ $0 → $40 cuts stops 3.00 → 1.33; μ barely matters below $3/mi | Defaults λ $5, μ $0.67 |

Full table: [RESULTS.md](../RESULTS.md) (generated). All gold sets were AI-drafted, spot-checked by the maintainer and fully re-checked by a second agent; judge agreement with a second human labeller (κ) was not done.

## 5. Decisions, failure analysis, limitations, cost

**Design-doc targets vs achieved** (the approved design doc's component targets; every number from a run folder):

| Component | Target (design doc) | Achieved | Verdict |
|---|---|---|---|
| Item resolution | > 85% top-1 (usual product = later bought) | Receipt line → item, hybrid + LLM 86.3% top-1 (CI 79.5–92.3), 119 real lines; a different metric from "later bought" | Met, on a proxy |
| Receipt agent | line F1 > 90% | Not measured as F1; receipts are checked by reconciling line totals to the printed subtotal | Not measured |
| Price scouts | price matches hand-checked value > 95% | 13/30 within 5% of the store-selected price (43%, CI 27–61%); Kroger API rows exact | **Missed**: store-selected prices need a browser the large chains block (ADR-033) |
| Discovery | recall > 90% vs a manual survey | 15 brands / 123–129 stores found in Bellevue; no manual survey done | Not measured |
| Solver + planner | cost gap < 1%, 0 violations | 0 gap vs brute force (45/45) and MILP (63/63); 0 violations | Met |
| Memory | fact recall > 90% | 100% for both arms, −71% tokens per turn (E3, synthetic sessions) | Met (synthetic) |
| Router | intent accuracy > 95% | Golden set 69/72 all fields correct (96%, 3 repeats); after one label fix (disclosed), 24/24 (1 repeat) | Met (labels agent-verified, not fully human) |
| Security | 0 injections succeed | 0/38 survive code validation (raw LLM 12/38) | Met |
| System | validity > 95% at 20% tool faults | Usable plans 100% (multi-agent) vs 57% single agent under 20% faults (E2) | Met |
| Judge | κ ≥ 0.6 vs two humans on ~50 items | 22/22 perturbations rejected, 24/25 real rows accepted; vs an AI labeller on all 47 items: 46/47 agree, κ 0.96 (CI 0.87–1.00); human κ not computed (no two human labellers) | **Partly**: AI-labeller agreement only |
| Data | ~30 real lists, ~25–30 receipts, no synthetic prices | Real prices and 13 real receipts; experiment lists are synthetic | Partly |
| Cost | $0.03–0.05 per plan, < $100 total | A cached plan costs cents; a cold 15-brand scan costs ~$0.72 (web-search fees dominate); the course key's spend limit was reached twice | **Missed**: a cold scan costs ~15–25× the target |

**Key decisions** (ADRs in `docs/DECISIONS.md`): LangGraph for orchestration, LangChain for components (ADR-012); per-role models chosen by measurement (ADR-011); card offers as dated, capped, activatable rules (ADR-013); live market with parallel price agents instead of per-site scrapers (ADR-015); Kroger API where available (ADR-020); compaction adopted (ADR-018); final choice table (ADR-022); store ranking and store-level prices (ADR-023/024); monitoring and CI eval gates (ADR-025/026); deploy mode with LLM and MCP gateways (ADR-027, argument-bound single-use tool tokens); strict price-source order enforced in code (ADR-028/029); end-to-end cost per run (ADR-030).

**Failure analysis** (full log: `docs/FAILURE_LOG.md`) — the failures that changed the design:
- *Silent drops:* an unmatched item vanished from the itinerary → items without prices stay on the trip.
- *Wrong rates from research:* online-grocery 3x became an in-store rate; a new-account promo became a rule → channel and eligibility fields, dropped in code; a 33-case gold eval.
- *Fuzzy search:* Kroger "paneer" returned frying pans and a ready meal → name, prepared-dish and brand-preference filters.
- *Unit mismatch:* "1 tomato $0.29" vs "$2.19/lb" → per-pound normalisation with pack sizes.
- *Unreliable infrastructure:* public OSM servers down; an outage and then a spend limit invalidated E2 runs → fallbacks, infra-error exclusion, no decision without data.
- *Injection holes:* a cited fake 50% cashback, an inflated point value, a card number in a card name → caps, bounds and guards in code.
- *Wrong prices for your store:* comparing agent prices with store-selected prices read in a browser found only 13/30 within 5%; delivery apps ran +57% on average → store-accuracy eval, stricter page rules, and an opt-in store-browser agent that the large chains block (ADR-033).
- *A preference bypassed:* recording the demo, "only Amul paneer" was ignored because receipt and web prices skipped the brand filter only the Kroger path applied → the filter moved to where every source converges, with a test.
- *Review findings:* 11 + 6 bugs from independent agent reviews (e.g. a failed scheduler run stranding the chat, stale prices beating fresh ones), each fixed with a regression test.

**Monitoring.** Every run is recorded (status, outcome, stop reason, latency, tokens, end-to-end cost by part: tokens, web searches, judge, speech; coverage, trace id) and checked by online evals; alarms on error rate, latency, coverage, store failures, eval failures and cost; LangSmith traces with eval feedback. In a live check: 2 trips, 0 errors, 100% coverage; the p95-latency alarm fired on a 192 s cold scan. Over 24 h of real use (Dec 9): 21 runs, 0 errors, p95 135 s, 98% of items priced, online evals 100%, $4.86 end to end.

**Limitations.** Only Kroger API prices (QFC, Fred Meyer) and receipts are always tied to the exact store; store-website prices are usually chain-wide, and delivery-app prices can differ from shelf prices (labelled, not corrected). Web-search results vary between runs; the 3-day cache keeps a planned trip stable. Each brand is priced at its store nearest home (or, failing that, another store in the city or radius, labelled), and that price is applied to every store of the brand in range. Offer caps limit reported rewards but the store choice uses full rates. E1 and E3 use synthetic lists/sessions; several gold sets are AI-drafted pending human review. Voice is not verified live (the key lacks the audio scope). Receipt photos reach the vision model before redaction (only the extracted lines are redacted). One test region (Bellevue).

**Cost and latency (observed).** New list: ~1.5–3 min for 15 brands with store-level search (95–192 s observed; cached 3 days), ~0.8M tokens ≈ $0.16–0.22 in tokens, but web-search fees ($0.01 per search) dominate: a new 2-item scan measured $0.72 in total through the LLM gateway ($0.59 of it searches; live observation from the gateway ledger, not a run folder); Kroger brands ~10 s; receipt 10–18 s; card research 1–2.5 min for 4 cards; plan < 0.1 s; chat turn ~3 s.
