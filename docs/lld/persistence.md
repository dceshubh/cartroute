# Persistence

Every file CartRoute writes at runtime lives under the state directory: `CARTROUTE_STATE_DIR`, default `.cartroute/` locally and `/data` in the containers. That directory is git-ignored. Back to the [LLD index](../LLD.md). The memory model is explained at HLD level in [architecture/memory.md](../architecture/memory.md).

All stores are SQLite (or JSON files) on purpose: one process and one user base fit on one disk, and every store sits behind a small class, so swapping the backend touches one file. The last column of each table says what would move to a managed service in production.

## Map

```mermaid
erDiagram
    USERS ||--o| PROFILES : "user_id"
    USERS ||--o{ CHAT_MESSAGES : "user_id"
    USERS ||--o{ PENDING_RESEARCH : "user_id"
    USERS ||--o{ CHECKPOINTS : "thread_id = user_id"
    USERS ||--o{ STORE_PREFS : "prefix user.<uid>.prefs"
    USERS ||--o{ RECEIPTS_V2 : "user_id"
    RECEIPTS_V2 ||--o{ PURCHASES : "user_id, receipt_id"
    USERS ||--o{ RUNS : "salted hash only"
    RUNS ||--o{ ONLINE_EVALS : "run_id"
    USERS {
        text user_id PK
        text username UK
        text password_hash
        text created_at
    }
    PROFILES {
        text user_id PK
        text doc "UserProfile JSON"
        text updated_at
    }
    CHAT_MESSAGES {
        int id PK
        text user_id FK
        text thread "planner, onboarding, ..."
        text role "user or assistant"
        text content
        text at
    }
    PENDING_RESEARCH {
        text user_id PK
        text card_id PK
        text result "JSON"
        text at
    }
    CHECKPOINTS {
        text thread_id PK
        text checkpoint_ns PK
        text checkpoint_id PK
        blob checkpoint "PlannerState"
    }
    STORE_PREFS {
        text prefix PK
        text key PK "normalised item"
        text value "preference JSON"
    }
    RECEIPTS_V2 {
        text receipt_id PK
        text user_id PK
        text chain_id
        text purchased_at
        real total
    }
    PURCHASES {
        text receipt_id
        text user_id
        text item
        text product
        real quantity
        real line_total
    }
    RUNS {
        text run_id PK
        text kind
        text user "salted hash"
        real cost_usd
    }
    ONLINE_EVALS {
        text run_id
        text check_name
        int passed
    }
    PRICES_V4 {
        text brand PK
        text item PK
        text hint PK "store id + preference hash"
        text row "JSON"
        real at
    }
```

`PRICES_V4` (in `market.sqlite`) is shared by all users and has no user column.

## Databases

| File | Owner class / function | Tables | Read and written by | Retention | Production |
|---|---|---|---|---|---|
| `accounts.sqlite` | `accounts/store.py` `AccountStore` | `users`, `profiles`, `chat_messages`, `pending_research` | Web app, scheduler, CLI | Until the user clears them (profile **Manage data**, `clear_messages`) | Managed Postgres (RDS) |
| `planner.sqlite` | LangGraph `SqliteSaver` (`ui/state.py` `planner_saver`) | `checkpoints`, `writes` | Planner graph; scheduler re-plans | Every checkpoint is kept | Postgres checkpointer (`langgraph-checkpoint-postgres`) |
| `memory.sqlite` | LangGraph `SqliteStore` (`ui/state.py` `memory_store`) | `store`, `store_migrations` | Planner (`remember_explicit`), compaction memory writer, receipt upload (`infer_preferences`), price agents (`hints_for`) | Until **Forget** on the profile page | Postgres store |
| `history.sqlite` | `memory/history.py` `PurchaseHistory` | `receipts_v2`, `purchases` | Receipt upload, `make import-receipts`; read by `recent_prices`, `infer_preferences`, brand ranking | Kept; `recent_prices` only uses the last 60 days | Postgres (it's a time series with range queries) |
| `market.sqlite` | `agents/market.py` `PriceCache` | `prices_v4`, `failures` (older `prices_v2`/`v3` are ignored) | Every price agent | Rows expire for reads after 3 days but are kept as the stale fallback | Shared Redis or Postgres across app replicas (HLD §7) |
| `monitoring.sqlite` | `monitoring.py` `Monitor` | `runs`, `online_evals`, `alarms` | Every monitored run; the Monitoring page; `cartroute monitor` | Kept; views read a time window (default 24 h) | Time-series store / CloudWatch metrics |
| `llm_gateway.sqlite` | `gateways/llm_gateway.py` `UsageLedger` | `usage` | LLM gateway only (deploy mode) | Kept; budgets read today's rows | Postgres, or the gateway's own metering |
| `demo_chat.sqlite`, `demo_shop.sqlite` | `cli.py` demo commands | checkpoints | `make demo-chat`, `make demo-shop` | Scratch | — |

### `accounts.sqlite`

| Table | Columns | Notes |
|---|---|---|
| `users` | `user_id TEXT PK`, `username TEXT UNIQUE`, `password_hash TEXT`, `created_at TEXT` | Password hash format `pbkdf2_sha256$<iterations>$<salt hex>$<hash hex>`, 600,000 iterations (`accounts/security.py`). |
| `profiles` | `user_id TEXT PK → users ON DELETE CASCADE`, `doc TEXT`, `updated_at TEXT` | `doc` is the `UserProfile` JSON ([domain models](domain-models.md#the-shoppers-profile)). Card metadata only. |
| `chat_messages` | `id INTEGER PK AUTOINCREMENT`, `user_id`, `thread`, `role CHECK IN ('user','assistant')`, `content`, `at` | Index `chat_by_user (user_id, thread, id)`. The planner thread is `planner`. This is the **full transcript**; compaction never deletes from it. |
| `pending_research` | `user_id`, `card_id`, `result`, `at`; PK `(user_id, card_id)` | Card-research results waiting for the user to accept them on **My profile**. |

Foreign keys are on (`PRAGMA foreign_keys = ON`); each write runs in a transaction.

### `planner.sqlite`: short-term memory

LangGraph's own schema: `checkpoints(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint BLOB, metadata BLOB)` and `writes(thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, value BLOB)`. The thread id is the user id, so each user has one planner thread holding `PlannerState` ([planner graph](planner-graph.md#state-schema-plannerstate)): the list, constraints, current plan, past trips, the summary and the pending interrupt.

### `memory.sqlite`: long-term preferences

LangGraph `SqliteStore`: `store(prefix, key, value, created_at, updated_at, expires_at, ttl_minutes)`, PK `(prefix, key)`. Namespace `("user", <user_id>, "prefs")` (`memory/history.py` `prefs_ns`), so the prefix is `user.<uid>.prefs`. The key is the normalised item.

| Value field | Explicit (stated) | Inferred (learned) |
|---|---|---|
| `item` | "paneer" | "organic a2 milk" |
| `preference` | "only Amul paneer" | the most common receipt product, e.g. "KS ORG A2 4C" |
| `kind` | `explicit` | `inferred` |
| `source` | "planner chat" (or the memory writer) | "N purchases on receipts" |
| `usual_chain` | — | the most common chain |
| `confidence` | 1.0 | share of purchases that were that product |
| `updated_at` | ISO time | ISO time |
| Written by | `remember_explicit` | `infer_preferences`, after `MIN_PURCHASES_FOR_INFERENCE` = 3 purchases; never overwrites an explicit one |
| Effect on prices | **Filters** every source (`meets_preference`) | **Ranks** only |

`hints_for(store, user_id, items)` maps list items to preferences: the same item (plurals ignored), or a broader learned item whose words are all in the list item and end in the same word ("a2 milk" covers "organic a2 milk"). A broader preference applied to a narrower item is downgraded to `inferred`.

### `history.sqlite`: purchase history

| Table | Columns |
|---|---|
| `receipts_v2` | `receipt_id`, `user_id`, `store_name`, `chain_id`, `purchased_at`, `total REAL`, `reconciled INTEGER`, `added_at`; PK `(user_id, receipt_id)` |
| `purchases` | `receipt_id`, `user_id`, `chain_id`, `store_name`, `purchased_at`, `item` (canonical item, from retrieval), `product` (receipt product text), `raw_text`, `quantity REAL`, `by_weight INTEGER`, `line_total REAL`; index `(user_id, item, purchased_at)` |

A v1 `receipts` table keyed globally is migrated into `receipts_v2` on open. Only structured, redacted receipt lines are stored; raw receipt images never are.

### `market.sqlite`: price cache

| Table | Columns | Notes |
|---|---|---|
| `prices_v4` | `brand`, `item` (normalised), `hint`, `row` (JSON), `at REAL` (epoch s); PK `(brand, item, hint)` | `hint = "<store_id>\|<preference hash>"`. `row` is a validated price row, or `{"not_found": true, "last": {...}}`. Semantics on the [price pipeline](price-pipeline.md#5-cache-and-circuit-breaker-pricecache) page. |
| `failures` | `brand`, `at REAL` | Circuit breaker: 3 rows in 6 h opens it. |

### `monitoring.sqlite`

| Table | Columns |
|---|---|
| `runs` | `run_id PK`, `kind`, `user` (salted hash), `started_at`, `status`, `outcome`, `stop_reason`, `error`, `latency_s`, `llm_calls`, `tokens_in`, `tokens_out`, `models` (JSON), `cost_usd`, `tokens_usd`, `search_usd`, `judge_usd`, `audio_usd`, `search_calls`, `items`, `items_priced`, `brands`, `brands_failed`, `trace_id`, `langsmith_run_id`; index on `started_at` |
| `online_evals` | `run_id`, `at`, `check_name`, `passed`, `detail`; index on `at` |
| `alarms` | `at`, `name`, `severity`, `metric`, `value`, `threshold`, `help` |

Older databases gain the cost-breakdown columns by `ALTER TABLE` on open. Field meanings are on the [monitoring](monitoring.md) page.

### `llm_gateway.sqlite`

`usage(ts, day, caller, user, model, endpoint, status, input_tokens, cached_tokens, output_tokens, web_searches, cost_usd, cost_estimated, latency_ms, decision)`. Metadata only: never prompt text. `user` is the hashed user tag from the `X-CartRoute-User` header.

## File caches

| Path under the state dir | Written by | Content | Lifetime |
|---|---|---|---|
| `cache/osm_<hash>.json` | `data/discovery.py` `OsmDiscovery` | Raw Overpass responses per query | 7 days; an expired file is used if every server fails |
| `store_pages.json` | `agents/store_browser.py` `StorePages` | Store id → its page on the chain's site | Kept (store pages don't move) |
| `mcp_audit.jsonl` (deploy: `/data/mcp_audit.jsonl`) | `gateways/policy.py` `AuditLog` | One line per MCP decision: caller, user tag, tool, decision, latency; never arguments | Append-only |
| Browser profile (store browser) | Playwright | The agent's own site cookies (the chosen store), never the user's accounts | Kept |

## What is committed to git, and what isn't

| Path | In git? | Why |
|---|---|---|
| State directory (`.cartroute/`) | No | User data, caches, secrets-adjacent |
| `data/private/`, `data/receipts/raw/` | No | Personal data; raw receipts are PII |
| `data/receipts/extracted/*.json` | Yes | Redacted, structured extractions with provenance |
| `evals/datasets/` | Yes | Labelled eval data with provenance headers |
| `runs/` | Yes | Every reported number comes from a run folder |

## Change guide

| To… | Edit | Then update tests |
|---|---|---|
| Add a column | The owning class's `CREATE TABLE`, plus an `ALTER TABLE ... ADD COLUMN` guarded by `PRAGMA table_info` for existing files (as `Monitor.__init__` does) | The owning test file: `tests/test_accounts_onboarding.py`, `tests/test_receipts_memory.py`, `tests/test_monitoring.py`, `tests/test_market.py` |
| Change the price-cache format | Bump `PriceCache.TABLE` (old tables are then ignored, as v2/v3 are) | `tests/test_market.py` |
| Move a store to Postgres | Only the owning class: `AccountStore`, `PurchaseHistory`, `PriceCache`, `Monitor`, `UsageLedger`; LangGraph has Postgres checkpointer and store packages | The same tests, against the new backend |
| Add a new kind of long-term memory | A new namespace beside `prefs_ns` in `memory/history.py`, and a reader that the planner or market uses | `tests/test_receipts_memory.py`, `tests/test_compaction_e3.py` |
