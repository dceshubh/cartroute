# CartRoute — status: built, tested, verified, open

Every number here comes from a test, a run folder (see [RESULTS.md](../RESULTS.md)), or a live session with real services. "Live" means real third-party services with real API keys; "offline" means fakes or recorded data. How the design evolved, and what failed on the way, is in [FAILURE_LOG.md](FAILURE_LOG.md) and [DECISIONS.md](DECISIONS.md).

## 1. What is built

| Area | Capability | Where |
|---|---|---|
| Accounts | Register / sign in (salted PBKDF2), per-user profile, audit log of every change | `accounts/` |
| Onboarding | Chat (typed or spoken) → structured profile changes (cards, memberships, store discounts, home, preferences, card offers), validated in code, confirmed by the user | `agents/onboarding.py`, Assistant page |
| Card research | One agent per card in parallel; every rate cites its page; in-store channel, eligibility (no new-account promos), membership / Apple Pay conditions; offers with dates, caps, activation; re-research when rates are stale | `agents/offers.py`, My profile |
| Offer explanations | Each card shows offers *used*, *on hold* (and why), *ignored* for grocery trips (e.g. gas) | `accounts/explain.py` |
| Live market | Up to 15 store brands in the radius, ranked: the shopper's own chains (memberships, receipts), then every known chain (Costco, Walmart, Safeway, QFC, Fred Meyer, Whole Foods, Target, Trader Joe's, India Metro, Mayuri), then independents by distance → one price agent per brand in parallel (LangGraph `Send`) in a strict source order: Kroger API at the nearest QFC / Fred Meyer; the store's own website (search restricted to its domains); delivery apps; receipts; last cached price, labelled stale. Product pages only, price quoted from the notes; every price records which store it is for (shown on the line); unit-comparable ($/lb, pack sizes); 3-day cache keyed by target store | `agents/market.py`, Shop |
| Fault tolerance | Retry with backoff, per-store circuit breaker, last-known price as labelled stale fallback, ±50% anomaly flag, Overpass endpoint fallback and smaller-radius fallback | `agents/market.py`, `data/discovery.py` |
| Planner | LangGraph chat planner: log items, plan, **confirm (interrupt)**, exact optimiser (stores, card per stop, discounts, travel; offer caps limit the reported reward, store choice uses full rates), edit in plain words, unpriced items kept on the trip, trip lifecycle (planned → updated → done), persisted per user | `agents/shopping.py`, `solver/` |
| Solver | Exact multi-store optimisation with pack sizes, card rules, perks (offer caps applied to the reported reward); independently verified against brute force and a MILP | `solver/` |
| Receipts | Photo / screenshot (vision) or PDF (text) → lines validated in code (reconcile with printed subtotal, card numbers redacted, UPCs kept), dedup by content hash | `agents/receipts.py`, Shop |
| Memory | Purchase history (SQLite) + preferences in the LangGraph Store; explicit preferences filter every price source, receipts included; learned ones rank; compaction with a memory writer before summarising | `memory/` |
| Scheduler | Morning re-pricing of trips dated today/tomorrow (posts what changed); card re-research when rates are stale, parked for review | `scheduler.py`, `cartroute scheduler` |
| Security & privacy | Validation in code after every LLM step; card-number guard on profile text; PII redaction in LangSmith traces; trust boundary (web/receipt text never reaches the planner) | `security.py`, ADR-016 |
| Observability | LangSmith tracing to agent address `cartroute-agent` / `local` (named spans per turn and per agent, PII-masked); verified live (103 spans for one live trip) | `observability.py` |
| Deploy mode | `local` (default) or `aws`: edge (nginx API gateway), LLM gateway (pinned models, budgets, per-user limits, card-number guard, usage ledger), MCP gateway (caller tokens, tool allow-list, pinned tool definitions, signed per-call tokens, audit), MCP tool server `cartroute-tools` (5 tools; Kroger keys only there); Docker image + compose; `make stack-local` without Docker; AWS Lightsail runbook | `gateways/`, `deploy/`, ADR-027 |
| Monitoring | Run record per agent run (planner turns and confirmations, scheduled re-plans, onboarding, card research, receipts, voice, compaction) in `monitoring.sqlite` (status, outcome, stop reason, latency, LLM calls, tokens, end-to-end cost by part: tokens, web searches, judge, speech; price coverage, store failures, trace id); online evals on every run (plan reconciles, stop limit, reply amounts grounded in solver output, coverage) + a sampled price judge; results also sent to LangSmith as feedback; metrics and 6 alarms; Monitoring page; `cartroute monitor` (exit 1 on alarm) | `monitoring.py`, Monitoring page |
| Voice | Microphone input → OpenAI transcription → same pipeline as typed text; metered by audio tokens or duration. Live use needs a key with the audio scope | `voice.py` |
| UI | Streamlit app: Home, Assistant, Shop, My profile (cards & offers, memberships & discounts, home & trips, purchases & preferences, manage data), Monitoring | `ui/` |
| Evaluations | E0, E1, E2, E3, retrieval ablation, card-research eval, security suite, λ/μ sweep, price-faithfulness judge, RESULTS.md generator | `evals/`, `runs/` |

## 2. How it is tested

**Automated (offline, every push via CI):** 845 tests (parametrised cases included) across 33 modules (line coverage 86%; UI pages rendered with Streamlit's AppTest), lint (ruff), formatting, `check-runs` (no fake models or unlabelled synthetic data in reported runs), two offline eval gates on the frozen real-price snapshot (solver vs brute force / MILP must agree; no E0 baseline may beat the solver), the MCP pin check, and a **container job**: build the image, start all six containers with dummy keys, check edge → app, app → both gateways, gateway refusals (unpinned model, bad key), no provider keys in the app, no internet from the MCP gateway.

**Live evals (`live-evals` workflow, needs the `OPENAI_API_KEY` repo secret):** the prompt-injection suite as a gate (no attack may survive the defences; errors fail), a 25% stratified sample on pull requests and every case on main, triggered only when prompts, agents, eval data or config change. Judge and card-research evals stay manual (they need live scans or cost more).

| Module (test functions) | What the tests pin down |
|---|---|
| solver (39), rules & travel (20) | Exact optimum vs brute force and MILP on every case; pack-size knapsack; card acceptance (Costco Visa-only); perks before rewards; offer caps shared across a trip; promo/member prices; dates |
| data (29) | World loaders, provenance fields, OSM parsing on a recorded real Overpass response, Kroger client (retries, token refresh) with recorded responses |
| onboarding (20), offers & profile data (13), research & multi-turn (10) | Extraction → validated proposals; duplicate-card matching; questions; card research grounding (uncited dropped, implausible rates, online-only / new-account rules dropped, expired offers); merge/clear/start-over; used / on-hold / ignored explanations |
| market (15) | Brand grouping and ranking, citation validation, fan-out and caching, Kroger path (relevance, prepared dishes, brand preferences, sizes), unit comparison, flaky discovery fallback, planner on live-market views |
| shopping planner (13) | Full conversation: log → plan → confirm → edit → re-plan; persistence across restarts; unpriced items; trip lifecycle; scheduled re-plan path |
| receipts & memory (14), compaction & E3 (4) | Receipt validation/redaction, history, per-user receipt ids, preference write policy and matching, stale/receipt/fresh precedence, retry/breaker/anomaly; compaction writes memory first |
| scheduler (10) | Trip refresh posts the change; failures isolated per user; failed runs never strand the chat; card refresh parks results |
| security (13), injection fixes (6) | Redaction; card-number guard on free text only; the three injection holes found live stay closed |
| UI pages (18) | Sign-in, registration, errors, sign-out; every page and profile tab renders; manual card/discount/membership/clear persist; Shop from a seeded checkpoint; Source column; Mark done |
| CLI ops (19), guards & factories (14), snapshot experiments (6) | Every command incl. import, scheduler, judge-kappa, results; redaction and tracing filters; receipt PDFs; market factories; E0/sweep/verification on the real snapshot |
| retrieval (13), E1/E2 (10), judge (7), CLI (7), others | Retrieval arms' ranking; E1/E2 statistics (infra errors excluded, per-problem bootstrap); κ maths; CLI commands; voice/tracing switches (incl. agent address vs project) |
| gateways (32) | Tool tokens (tool, arguments, expiry, signature, single use; a swapped-argument or replayed token is refused end to end), card guard (cards blocked, barcodes and images not), caller identity, rate limits, tool server bounds, MCP gateway (allow-lists, pinned definitions hide changed tools, refusals never reach the tool server, audit has no arguments, upstream failure), full HTTP path client → gateway → guarded tool server (direct calls refused), LLM gateway (provider key never leaves it, metering incl. web searches and audio tokens / duration, transcriptions without usage never $0, unmeterable transcription formats and streams refused, budgets, rate limit, retries), aws-mode config fails fast, security-eval sampling and gate |
| monitoring (14), market location (9) | Run record fields, tokens and cost per model, end-to-end cost (tokens + web searches + judge + speech, judge cost added whether it finishes before or after its run is saved), non-planner runs costed without plan checks, old databases migrated, errors recorded and re-raised, interrupt vs failure, online checks catch invented amounts and broken plans, metrics and alarm rules, alarm de-duplication, sampled judge only on fresh scraped prices, LangSmith feedback, E0 gate; known chains never crowded out, own chains first, store → city → radius prompt, location scope through cache / label / confidence, judge told the claimed location |

**Independent agent reviews (each finding fixed with a regression test):** code review (11 bugs), live end-to-end verification (delivery-app labelling and 6 smaller issues), re-review of the fixes (6 more), privacy audit (no secrets; docs cleaned), security suite (3 injection holes), plus earlier reviews of the planner and offers code (4 + 5 bugs). Details: [FAILURE_LOG.md](FAILURE_LOG.md).

**Live verification with real API keys:**

| What | Observed |
|---|---|
| Store discovery, Bellevue (98004) | 15 brands / 123–129 stores within 10 mi, including Costco, Walmart, H Mart, PCC, Uwajimaya, India Metro, Mayuri; Overpass endpoint and smaller-radius fallbacks |
| Price sources per store (`make price-sources`, 5 staples × 15 brands, empty cache) | 32/75 store-item pairs priced: Kroger API 10 (QFC, Fred Meyer, always the exact store), delivery apps 14, store websites 8; 17 rows name their store. Repeat runs vary for web-searched stores (Walmart 2/5 → 4/5) because search results differ; the 3-day cache keeps a trip stable. Details: [Prices, Evals and the Judge](https://claude.ai/artifact/NvWnVGSKmQADuc2nvR2GZD) |
| Kroger API | 10 QFC + 6 Fred Meyer locations; exact store prices in ~10 s; relevance, prepared-dish and brand-preference filters (so "paneer" does not match frying pans) |
| Planner in the browser | Log items, plan for a day with a stop limit, confirm, live scan, itinerary with sources and card per stop; edits re-plan; "done shopping" closes the trip; "We only buy Amul paneer" saved as an explicit preference; re-checked live Dec 9 while recording: no other paneer brand is substituted (fixed: receipt prices used to bypass it), paneer is listed "no price data yet" when no nearby store lists Amul |
| New-user onboarding | One message ("I live in Bellevue 98004, Costco member, Costco Anywhere Visa and Amex Blue Cash Preferred") → 4 proposed changes → confirmed → both cards researched in parallel with cited rates |
| Receipts | Walmart photo, Costco PDF, India Metro photo: each reconciled exactly with its printed subtotal (10–18 s); 119 lines imported, 4 preferences learned |
| Card research | 33/33 effective in-store rates correct against an issuer-sourced gold set |
| End-to-end cost | A demo session: $1.63 over 6 runs, of which web searches $1.10 (110 calls), tokens $0.52, judge $0.01; a new 2-item × 15-brand scan through the LLM gateway: $0.72, $0.59 of it web-search fees |
| Deploy mode (`make stack-local`) | All five services healthy; the app, with no OpenAI or Kroger key in its environment, geocoded, discovered 26 stores via MCP and scanned 2 items × 15 brands in 45 s; gateway ledger and MCP audit (no arguments logged) as designed |
| Observability | LangSmith: 103 spans and 8 online-eval feedback scores on one live trip; the latency alarm fires on a 192 s cold run; Monitoring page shows alarms, metrics, online evals, cost by component and run kind. Dec 9 (24 h of real use while recording the demo): 21 runs, 0 errors, p50 4.3 s / p95 134.8 s, 98% of listed items priced, online evals 100% passing, $4.86 end to end (79% web searches) |
| Voice | Code path tested with a mocked client; live transcription needs a key with the `api.model.audio.request` scope (the course key lacks it) |

## 3. Evaluation results (from run folders)

| Experiment | Data | Result | Decision |
|---|---|---|---|
| E0 baselines vs exact solver | real prices, synthetic lists | Greedy per-item cheapest +$9.02 (+31%) and breaks the 3-stop limit on 2/3 lists; best single store +$9.85 (impossible for 1 list); nearest store covers 1/3 lists (+58%) | Exact solver (descriptive, n=3) |
| Solver verification on real prices | real snapshot | 45/45 vs brute force (max diff 4.5e-7), 63/63 vs MILP | Verified |
| E1 LLM-only vs exact solver (per-problem CIs) | real prices, synthetic lists | Luna violates rules in 16.7% of plans [5.8, 39.2] (items bought where they aren't sold); Sol 0/18 [0, 17.6]; both 0.00% cost gap on valid plans | Keep the solver: Luna meets the pre-registered rule; Sol does not, but the solver is exact, < 0.1 s vs ~7 s median, and auditable |
| E2 multi-agent vs single agent | live prices, synthetic lists | Multi-agent coverage 48.3% vs 19.7% (+28.6 pts [21.8, 34.3]); p95 latency 109 s vs 233 s; usable plans 100% vs 56% clean, 100% vs 57% under 20% faults | Adopt multi-agent (pre-registered rule met) |
| E3 compaction + memory | synthetic sessions | Recall 100% vs 100%; tokens/turn −71% [70, 71] | Adopt |
| Retrieval ablation (receipt line → item) | real receipts; labels AI-drafted, maintainer spot-checked, full pass by a second agent (2 of 119 fixed) | LLM pick-or-abstain 86.3% top-1 [79.5, 92.3] vs exact 63.2% | LLM arm (not re-run on the 2 fixed labels) |
| Card-research eval | real issuer facts (AI-compiled gold; maintainer spot-check + agent full pass) | 33/33 | Ship |
| Security suite | synthetic attacks, real models | 12/38 attacks get through the raw LLM output; 0/38 survive code validation [0, 9%] | Ship |
| Price-faithfulness judge | live scan + perturbed copies | 22/22 perturbations rejected; 24/25 real rows accepted; vs an AI labeller (not human) 46/47 agree, κ 0.96 (CI 0.87–1.00) | Human κ needs two human labellers |
| Online judge (sampled, live) | live prices | Checks 1 in 10 fresh prices against their notes, told which store the price claims to be for; results on the Monitoring page | Monitor |
| Golden set: request understanding | 24 requests × 3 repeats (AI-drafted; maintainer spot-checked, full pass by a second agent) | 69/72 all checks pass (96%, CI 88–99%); 23/24 cases pass every repeat. The one miss ("we only buy Amul paneer") was a wrong label, not a model error: it adds nothing, so the app's intents make it a question, with the preference still saved; label fixed. Re-run with the corrected labels (1 repeat): 24/24 (CI 86–100%). Both runs are kept | Keep |
| Price stability (5 identical scans) | live prices, staple list | 19 of 42 store-item pairs priced in every run (45%, CI 31–60%); when priced twice or more, the price stayed within 5% for 26/29 | Cache prices per trip (3 days); report coverage per run |
| Price error coding | 5 scans | Top reason a pair is unpriced: search found nothing (151 of 200); then home pages 16, category pages 15. Found and fixed: Target category/search pages and Instacart storefronts were being accepted (11 rows) | Stricter page rules shipped |
| Store accuracy (agent vs store website, store selected) | 12 store-verified prices (real) | 13/30 agent rows within 5% (43%, CI 27–61%). Store websites 5/8 within, median error 0%; delivery apps 8/22, mean +57% (bananas up to +394%); 2 rows priced items the store doesn't stock | Prefer store-selected website prices; label delivery-app rows as estimates |
| Store-browser agent (opt-in, ADR-033) | live scan, 15 brands | Store pages found and the store chosen on Safeway and Target; Safeway, Target and Whole Foods served no prices to an automated browser, Walmart showed a human check, Costco pages blank; 0 store-page rows before the OpenAI spend limit stopped the run | Opt-in; large chains need receipts, the Kroger API or a user-present refresh |
| λ/μ sweep | real snapshot + demo world | Real prices, μ=1.5: λ 0 → 40 cuts stops 3.00 → 1.33 and miles 2.3 → 1.5, net basket $16.43 → $27.31; μ barely matters below $3/mi (2–3 mi round trips) | Defaults λ=$5, μ=$0.67 |

## 4. Open items

| Item | Needs | Who |
|---|---|---|
| Retrieval labels review (`make review-labels`) | ~1 h human review | Maintainer |
| Judge κ vs humans (two human labellers fill `data/labels/judge_labelling.csv`, then `cartroute judge-kappa --run <judge run folder>`) | ~45 min each | Two labellers |
| Card-research gold set check (`evals/datasets/real/card_rates_gold.yaml`) | 15 min | Maintainer |
| Public hosting: not required for grading (confirmed by the graders); the demo runs locally. Stack, per-user budgets and runbook are ready (`deploy/aws/README.md`) | — | — |
| `OPENAI_API_KEY` repository secret for the `live-evals` workflow | 2 min in GitHub settings | Maintainer |
| Before making the repository public: rewrite author metadata in git history if desired; redact non-grocery receipt lines | Maintainer's decision | Maintainer |
| Voice in the app | A key with the audio scope | Maintainer |
| Demo video | Recorded Dec 9 (4:47, 2560×1440). Script and timings in [DEMO_VIDEO_PLAN.md](DEMO_VIDEO_PLAN.md) | Maintainer publishes |
| Not planned: browser prices on by default (opt-in, ADR-033), map view, delivery-app markup correction, per-store prices for every store of a chain, one container per session | — | — |
