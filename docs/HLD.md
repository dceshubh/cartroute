# CartRoute — High-Level Design (v0.3)

This is the companion to `PLAN.md`. The interactive version is `docs/hld.html`. Tiers are marked as **[Core]** and **[Stretch]**.

## 1. System context
- **User:** one household. Onboarding is a set of config files (an onboarding UI is a stretch goal). After that, everything happens in one chat thread.
- **External services:**
  - Kroger Products/Locations API [Core]
  - OSM Overpass [Core]
  - chain websites through browser scouts [Core]: Walmart, Whole Foods, Trader Joe's, Target, Safeway, Costco.com (online prices only)
  - weekly-ad pages and receipts [Core]
  - card issuer pages and web search, through the offers agent [Core]
  - OpenAI API
- **No logins** to retailer or bank accounts.

## 2. Components

| Component | Type | Responsibility | Tier |
|---|---|---|---|
| Chat UI / CLI | Streamlit page / CLI | Single thread, file upload, plan table | Core |
| Intent Router | LLM node (nano, structured output) | Classifies each message as log / plan / receipt / profile / edit / question | Core |
| Item Resolver | Match cascade | UPC/PLU → alias table → BM25+embeddings (RRF) → history prior → LLM choice from top-k (or abstain) | Core |
| Trip Planner | LangGraph subgraph (orchestrator) | Confirm list (`interrupt`) → fan out to scouts (`Send`) → merge results → solve → explain → edits (`interrupt`) | Core |
| Price Scouts | Sub-agents, one per chain | Wrap a `PriceProvider`: Kroger API, snapshot/receipt/weekly-ad prices, **website scouts** (Playwright; prices parsed from structured page data and checked against the DOM; every visit saved as a HAR capture) | Core (each site timeboxed with a fallback) |
| Receipt Agent | Vision LLM + match cascade | Extracts receipt lines, matches products, updates history, prices and preferences, closes the trip | Core |
| Solver + Rules engine | Deterministic Python | Exact optimum (PLAN §6) and effective price per card and membership | Core |
| Verifier | Deterministic Python | Brute force over all assignments, plus a PuLP cross-check | Core |
| Memory writer | LLM node (nano) | Runs on profile, receipt and edit intents, and in one batch before each compaction | Core |
| Compactor | Harness node | Summarizes old turns at the first turn boundary after 60% of the budget, or when a trip closes | Core |
| Refresh command | CLI (can run from cron) | Re-plans a trip on a new run of that trip's thread, with a per-thread lock | Core |
| Discovery (deterministic) | OSM query + chain mapping | Finds stores in the radius and maps each to a chain | Core |
| Discovery agent (unknown stores) | LLM sub-agent | Researches stores that aren't a known chain | Stretch |
| Offers Research Agent | LLM sub-agent | Card terms, rotating categories, perks and weekly deals. Each rule needs 2 independent sources. New rules need user confirmation, and any rate above 10% is rejected. Runs on a profile change and weekly | Core |
| Scheduler | APScheduler service | Night-before plan, morning-of refresh with a change summary, weekly offers refresh. Uses a per-thread lock | Core |
| Eval harness | Python | Datasets → runs → metrics; replays HAR captures | Core |

## 3. State and memory

- **Working memory** (thread state, SQLite checkpointer on the parent graph):
  - `messages`, `intent`, `pending_confirmation`, `active_trip_id`, `token_count`
  - `prices: Annotated[list[PriceObservation], operator.add]`, which merges results from the fan-out
- **Trip memory:** one `thread_id` per trip. Status is `open | planned | closed | expired`. A trip closes when its receipt comes in, or expires after the trip date.
- **Long-term, LangGraph Store** (tuple namespaces):
  - `("user", uid, "profile")`
  - `("user", uid, "cards")`
  - `("user", uid, "prefs", "brand")`
  - `("user", uid, "prefs", "store")`
  - `("user", uid, "running_list")`
- **Long-term, SQLite tables** (time series):
  - `purchases`
  - `price_observations`
  - `discovered_stores`
  - `alias_table`
- **Record metadata:** every record carries `source`, `updated_at` and `confidence`.

## 4. Key flows

1. **Log:** router → append to the running list → one-line confirmation.
2. **Plan:**
   1. The router creates a Trip on a new thread.
   2. The resolver matches each item.
   3. `interrupt` asks the user to confirm. This node has no side effects, because it re-runs when the graph resumes.
   4. Discovery finds stores (cached).
   5. `Send` fans out to the scouts, with a retry policy.
   6. The reducer merges the scouts' results.
   7. Anomaly and staleness flags are added.
   8. The solver runs.
   9. The explanation uses only numbers from the solver.
   10. `interrupt` handles edits, then the plan is re-solved.
3. **Receipt:** router → receipt agent → line items → match cascade → history and prices written → preferences updated by policy → matching trip closed.
4. **Profile change:** router → memory writer → confirmation back to the user → offers agent researches the new card → the user confirms the new rules.
5. **Scheduled or manual refresh:** the scheduler (night before, morning of) or `make refresh TRIP=id` → new run on that trip's thread → live prices → re-solve → diff against the previous plan → notification.

## 5. Cross-cutting concerns

- **Trust boundary:**
  - Only IDs, enums and validated rows reach the planner.
  - Browser prices come from structured page data (JSON-LD) and are checked against the DOM.
  - Navigation is limited to an allowlist of domains.
  - Prices that move more than ±50% are flagged as anomalies.
  - New reward rules need user confirmation.
- **Reliability:**
  - Every scout has a `RetryPolicy`, a timeout and a circuit breaker.
  - If live prices fail, the planner falls back to the cache and labels the prices as stale.
- **Prompt caching:**
  - Prompt prefix order: system prompt, then fixed tool schemas, then a versioned profile snapshot.
  - `prompt_cache_key` is set.
  - `cached_tokens` is logged.
  - Cache-hit rate is reported separately within an agent loop and across turns.
- **Observability:** every node logs latency, tokens and cost to `runs/`.
- **Privacy:**
  - Cards are stored as metadata only.
  - Location is read only when a trip is being planned.
  - Raw receipts are kept out of git; only redacted extractions are committed.

## 6. Modes

- **Live:** real providers.
- **Replay/eval:** snapshot and HAR providers with deterministic seeds. Every reported metric is reproducible with `make eval-replay`.
