# Monitoring

Production monitoring is our own run store plus LangSmith tracing. It lives in `monitoring.py` (run records, cost, online checks, sampled judge, metrics, alarms) and `observability.py` (LangSmith, PII masking). The decisions are ADR-025 (monitoring) and ADR-030 (end-to-end cost). Back to the [LLD index](../LLD.md). The HLD view is [architecture/observability.md](../architecture/observability.md).

## Flow of one run

```mermaid
sequenceDiagram
    autonumber
    participant UI as planner_turn / confirm_list / scheduler
    participant M as Monitor.run
    participant G as planner graph
    participant DB as monitoring.sqlite
    participant J as judge thread
    participant LS as LangSmith
    UI->>M: with monitor().run("planner.turn", user_id) as run
    M->>M: RunRecord(salted user hash), usage counter, acting_for(user)
    M->>G: (caller) graph.invoke(...)
    G-->>LS: traced spans (PII masked)
    G->>J: sample_prices_for_judge(scans): 1 in 10 fresh prices
    UI->>M: run.observe(state, waiting)
    M->>M: tokens → cost, searches → cost, describe(outcome, coverage)
    M->>DB: save(runs row)
    M->>DB: online_checks → online_evals rows
    M-->>LS: feedback per check (when traced)
    J->>DB: add_judge_cost + judge_price_supported eval (later)
```

`Monitor.run(kind, user_id, evals=True)` is a context manager. Exceptions are recorded (`status=error`, `stop_reason=exception:<Type>`) and re-raised. Recording itself never raises: a monitoring failure is logged as a warning and the app carries on.

## Run kinds

| `kind` | Recorded at | Online checks |
|---|---|---|
| `planner.turn` | `ui/views/shop.py` `planner_turn` | yes |
| `planner.confirm` | `ui/views/shop.py` `confirm_list` (this is where live prices are scanned) | yes |
| `scheduler.replan` | `scheduler.py` `_replan` | yes |
| `memory.compact` | `planner_turn`, before the graph | no |
| `onboarding.turn`, `cards.research`, `receipt.extract`, `voice.transcribe` | their UI pages | no |

## Run record: `RunRecord`

Stored as one row of `runs` ([persistence](persistence.md#monitoringsqlite)).

| Field | Meaning |
|---|---|
| `run_id`, `kind`, `started_at` | uuid4 hex, run kind, ISO UTC |
| `user` | `sha256(salt:user_id)[:12]`; never the raw id |
| `status` | `ok` or `error` |
| `outcome` | `plan`, `no_plan`, `awaiting_confirmation`, `answer`, `no_reply`, `error` (`describe`) |
| `stop_reason` | `completed`, `interrupt:confirm_list`, `exception:<Type>` |
| `error` | First 300 characters of the exception |
| `latency_s` | Wall time of the run |
| `llm_calls`, `tokens_in`, `tokens_out`, `models` | From LangChain usage callbacks; `models` = model → total tokens |
| `search_calls` | Hosted web-search calls (`count_web_searches`) |
| `tokens_usd`, `search_usd`, `judge_usd`, `audio_usd`, `cost_usd` | The cost parts and their total (below) |
| `items`, `items_priced`, `brands`, `brands_failed` | Live-market coverage from `state["market"]` (`describe_market`) |
| `trace_id`, `langsmith_run_id` | Links a bad run to its LangSmith trace |

## Cost accounting

| Part | How it's measured | Source of the price |
|---|---|---|
| `tokens_usd` | Per model: fresh input × `input` + cached input × `cached_input` + output × `output`, per 1M tokens (`cost_usd`). `None` if any model used has no configured price: unknown, never $0. | `config/model_prices.yaml` (`load_prices`, `price_for` matches dated snapshots by longest prefix) |
| `search_usd` | `search_calls × $0.01` | `WEB_SEARCH_USD_PER_CALL` ($10 per 1k calls) |
| `judge_usd` | The background judge's tokens + searches, added by `add_judge_cost` when it finishes, before or after the run row is saved (atomic upsert) | as above |
| `audio_usd` | Speech-to-text, added by `charge("audio_usd", usd)` from `voice.py` | `model_prices.yaml` (`audio_input` or `per_minute`) |
| `cost_usd` | Sum of the four; `None` if `tokens_usd` is unknown | — |

Data APIs (Kroger, OpenStreetMap, Nominatim) are free tiers and cost $0 per run. Hosting isn't per-run; see `deploy/aws/README.md`.

## Online checks: `online_checks`

Deterministic and free, run on every `planner.*` and `scheduler.replan` run that ended `ok`:

| Check | Passes when | Runs when |
|---|---|---|
| `plan_reconciles` | Σ line costs = Σ stop subtotals = `item_cost` (±$0.02) and `item_cost − discounts − rewards = net_cost` (±$0.02) | an `optimal` plan exists |
| `respects_max_stops` | number of stops ≤ `constraints.max_stops` | an optimal plan and a stop limit |
| `reply_amounts_grounded` | every `$` amount in the reply is within $0.01 of some number in the state (plan, market, …), excluding the user's message and history | a reply was sent (not while waiting for confirmation) |
| `price_coverage_ok` | ≥ 50% of list items priced at some brand | a live-market plan |

`reply_amounts_grounded` is deliberately coarse: an invented amount that happens to equal some number in the state passes. It catches a model that does arithmetic, which is the failure that matters (the LLM never computes money).

## Sampled judge

| Aspect | Value |
|---|---|
| What | Is this extracted price supported by the search agent's own research notes? Binary `SUPPORTED` / `NOT_SUPPORTED`, reasoning written before the verdict (`evals/judge.py` `Verdict`, `judge`). |
| Model | `CARTROUTE_MODEL_JUDGE`, default `gpt-5.5`: a different model from the extractor (ADR-022, ADR-032). |
| Sample | 1 in `JUDGE_EVERY` = 10 fresh web prices per scan; not cached rows, not receipts, not Kroger API prices, not stale prices (`sample_prices_for_judge`). |
| Where | A daemon thread per sampled price, with the run's context copied so the gateway meters the right user. Off the user's path. |
| Output | An `online_evals` row `judge_price_supported` and the judge's cost on the run. |
| Enabled by | `ui/state.py` `monitor()` calls `enable_online_judge(monitor, chat_model("judge"))` when AI is on. |

## Metrics and alarms

`Monitor.metrics(hours=24)` → `compute_metrics(runs, evals)`: `runs`, `errors`, `error_rate`, `latency_p50_s`, `latency_p95_s`, `tokens`, `cost_usd`, `cost_parts`, `cost_per_run_usd`, `cost_by_kind`, `search_calls`, `price_coverage`, `brand_failure_rate`, `outcomes`, `online_evals` (per check: n, passed), `online_eval_fail_rate`.

`Monitor.check_alarms(hours=24)` evaluates `ALARMS`, stores each firing alarm in `alarms` and logs a warning:

| Alarm | Metric | Fires when | Severity |
|---|---|---|---|
| `error_rate_high` | `error_rate` | > 10% of runs failed | critical |
| `latency_p95_high` | `latency_p95_s` | p95 > 180 s | warning |
| `price_coverage_low` | `price_coverage` | < 50% of listed items priced | warning |
| `store_failures_high` | `brand_failure_rate` | > 30% of store scans failed | warning |
| `online_eval_failing` | `online_eval_fail_rate` | > 5% of online checks failed | critical |
| `daily_cost_high` | `cost_usd` | > $5.00 in the window (tokens + searches + judge + speech) | warning |

The two rate alarms (`error_rate`, `online_eval_fail_rate`) need at least `MIN_RUNS_FOR_RATE_ALARMS` = 5 runs: one failure in two runs is noise, not an outage.

Who checks: the scheduler after every run (`JobReport.alarms`); `cartroute monitor` / `make monitor HOURS=24`, which prints metrics and **exits 1 when any alarm fires**, so cron or CI can page on it; the **Monitoring** page.

## LangSmith tracing and PII masking: `observability.py`

| Aspect | Behaviour |
|---|---|
| On/off | On when `LANGSMITH_API_KEY` is set (`configure_tracing`); a no-op otherwise. |
| Destination | An agent address (`LANGSMITH_AGENT_ID` + `LANGSMITH_AGENT_ENVIRONMENT`) if set, else `LANGSMITH_PROJECT` (default `cartroute`). Not both: the SDK stops tracing when both are set, so a project is cleared when an address exists. |
| Our spans | `@traced("planner.understand")`, `market.scan`, `market.price_agent`, `market.kroger_agent`, … Inputs and outputs pass through `security.redact`. |
| Auto-traced LLM calls | A global LangSmith `Client(anonymizer=...)` (`install_redacting_client`) masks prompts and completions too. |
| What is masked | Card-number-like digit runs, emails, phone numbers, street addresses (`security.redact`). |
| Stronger option | `LANGSMITH_HIDE_INPUTS=true` / `LANGSMITH_HIDE_OUTPUTS=true` drop run inputs or outputs entirely. |
| Feedback | Each online check is attached to the run's trace as LangSmith feedback (`langsmith_feedback`). |

## Change guide

| To… | Edit | Then update tests |
|---|---|---|
| Add an online check | `online_checks` (deterministic, cheap) | `tests/test_monitoring.py` |
| Add an alarm | `ALARMS` (a metric that `compute_metrics` already returns, or add it there) | `tests/test_monitoring.py`; the Monitoring page `ui/views/monitoring.py` |
| Add a cost part | `RunRecord` field, `COST_PARTS`, `_total`, the `runs` table with an `ALTER TABLE` guard | `tests/test_monitoring.py` |
| Price a new model | `config/model_prices.yaml` (until then its cost shows as unknown) | `tests/test_monitoring.py` |
| Record a new kind of run | Wrap it in `monitor().run("<area>.<action>", user_id, evals=False)` | the area's tests |
| Change the judge sample rate | `JUDGE_EVERY` or `enable_online_judge(every=...)` | `tests/test_monitoring.py`, `tests/test_judge.py` |
