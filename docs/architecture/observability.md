# Monitoring and tracing

[← Architecture index](README.md)

Every agent run (planner turn, list confirmation, scheduled re-plan, onboarding, card research, receipts, voice, compaction) runs inside `Monitor.run(...)` and leaves one row in `monitoring.sqlite`. The row records status, outcome, latency, tokens per model, price coverage, a salted hash of the user id, the LangSmith trace id and the run's full cost in four parts: model tokens, hosted web searches ($10 per 1,000), the sampled judge and speech-to-text. Deterministic online checks run on every run; an LLM judge checks 1 in 10 fresh prices off the user's path. Six alarm rules fire on the aggregates. The same data appears on the Monitoring page and through `cartroute monitor`. LangSmith receives PII-masked traces with eval scores as feedback.

```mermaid
flowchart LR
    RUN["agent run<br/>Monitor.run(...)"] --> MEAS["measured(): token usage<br/>per model"]
    RUN --> CH["charge(): search · judge · audio"]
    RUN --> OC["online_checks<br/>every run"]
    RUN -. 1 in 10 fresh prices .-> J["price judge · gpt-5.5<br/>background"]
    MEAS & CH & OC & J --> DB[("monitoring.sqlite<br/>run records · eval results · alarms")]
    DB --> AL{"ALARMS<br/>6 rules"}
    DB --> PG[Monitoring page]
    DB --> CLI["cartroute monitor<br/>exit 1 on alarm"]
    RUN -.->|"redact() on spans"| LS[(LangSmith<br/>cartroute-agent)]
    OC & J -.->|feedback| LS
```

## Online checks and alarms

| Online check | Fails when |
|---|---|
| `plan_reconciles` | Line costs, subtotal, discounts and rewards don't add up to the plan's net cost (±$0.02) |
| `price_coverage_ok` | Under 50% of list items are priced |
| `reply_amounts_grounded` | The reply mentions an amount that isn't in the solver output |
| `respects_max_stops` | The plan has more stops than the shopper allowed |
| Price judge (sampled) | A price is not supported by the agent's own research notes |

| Alarm | Rule | Severity |
|---|---|---|
| `error_rate_high` | error rate > 10% | critical |
| `latency_p95_high` | p95 latency > 180 s | warning |
| `price_coverage_low` | coverage < 50% | warning |
| `store_failures_high` | brand scan failure rate > 30% | warning |
| `online_eval_failing` | online check fail rate > 5% | critical |
| `daily_cost_high` | AI cost > $5 in the window | warning |

Rate alarms need at least 5 runs. Over 24 h of live use on Dec 9: 21 runs, 0 errors, p50 4.3 s, p95 134.8 s, 98% of items priced, online checks 100% passing, $4.86 total (79% web searches).

![Monitoring page: runs, latency, cost](../images/monitoring.png)
![Monitoring page: online evals and alarms](../images/monitoring-evals.png)

## Components

| Name | File | Responsibility |
|---|---|---|
| `Monitor`, `RunRecord`, `RunHandle` | `src/cartroute/monitoring.py` | Run records and their storage |
| `measured`, `charge`, `cost_usd`, `count_web_searches` | `src/cartroute/monitoring.py` | Cost by part; prices from `config/model_prices.yaml` |
| `online_checks`, `EvalResult`, `JUDGE_EVERY = 10` | `src/cartroute/monitoring.py` | Online evals |
| `ALARMS`, `AlarmRule` | `src/cartroute/monitoring.py` | Alarm rules |
| `judge` | `src/cartroute/evals/judge.py` | Single-metric binary judge |
| `configure_tracing`, `traced`, `install_redacting_client` | `src/cartroute/observability.py` | LangSmith spans per turn and per agent, PII-masked |
| Monitoring page | `src/cartroute/ui/views/monitoring.py` | Charts, run table, evals, alarms |
| Scheduler alarm check | `src/cartroute/scheduler.py` | Checks alarms on each daily pass |

## Decisions

- ADR-025: own run records plus LangSmith, online evals, alarms.
- ADR-030: end-to-end cost per run.
- ADR-032: the judge is an LLM, sampled.
- ADR-016: traces are PII-masked.

## Failure modes

| Failure | Handling |
|---|---|
| LangSmith is off or unreachable | Run records are local and kept regardless |
| The judge is slow or fails | It runs in the background; its cost is added when it finishes |
| Personal data in a trace | `redact()` masks card-like digits, emails, phones and street addresses; coordinates are rounded |
| Cost drift | `daily_cost_high` alarm; LLM gateway budgets in aws mode |
| A run crashes | Recorded with status `error` and the error; counted in `error_rate_high` |

## How to verify

| Command | What it shows |
|---|---|
| `make monitor` (`HOURS=24`) | Metrics, online evals and alarms; exits 1 when an alarm fires |
| `uv run pytest tests/test_monitoring.py tests/test_judge.py tests/test_voice_and_tracing.py` | Records, cost parts, checks, alarms, redacting tracer |
