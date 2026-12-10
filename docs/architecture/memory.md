# Memory

[← Architecture index](README.md)

CartRoute keeps two kinds of memory, both on SQLite in the state directory (`.cartroute/` by default).

**Short-term memory** is the planner thread: one LangGraph thread per user, persisted by a `SqliteSaver` checkpointer. It holds the list, trip limits, the current plan, past trips and the conversation. When older turns pass 60% of a 4,000-token budget, a **memory writer** first copies durable facts (preferences) into long-term memory, then those turns are folded into a running summary. From then on the model sees the summary plus the last 6 turns; the full transcript is still kept.

**Long-term memory** outlives any conversation. Preferences live in a LangGraph `SqliteStore` under the namespace `("user", <id>, "prefs")`. An **explicit** preference ("only Amul paneer") is saved the moment it is said and filters prices from every source, receipts included. An **inferred** preference needs 3 or more purchases of the item on receipts and only ranks results. Purchase history is a plain SQLite table with one row per receipt line, and the profile (card metadata, memberships, perks, home) lives in the accounts database.

## What is stored where

| Memory | What it holds | Backend | Lifetime |
|---|---|---|---|
| Planner thread (short-term) | List, trip limits, plan, past trips, conversation, running summary | LangGraph `SqliteSaver` → `planner.sqlite`, thread id = user id | Per user, until the trip is archived (past trips kept) |
| Compaction | Summary of older turns; last 6 turns sent verbatim | Same thread state | Triggered past 60% of 4,000 tokens |
| Preferences (long-term) | item → preference, kind (explicit / inferred), source, confidence, updated_at | LangGraph `SqliteStore` → `memory.sqlite`, namespace `("user", id, "prefs")` | Until the user removes it ("Forget") |
| Purchase history (long-term) | One row per receipt line: item, product, store, price, date | SQLite → `history.sqlite` | Until the user deletes the receipt |
| Profile (long-term) | Cards (issuer, name, reward rules; never numbers), memberships, perks, home | SQLite → `accounts.sqlite` | Until edited; changes are audited |
| Price cache (not memory) | Price per brand, item, store and preference | SQLite → `market.sqlite` | 3 days; older rows reused only as labelled stale prices |

In production the same interfaces would sit on a managed database (the checkpointer and store have Postgres implementations); SQLite keeps the single-node deployment simple.

```mermaid
flowchart TB
    subgraph short["Short-term · one thread per user"]
        CK[("planner.sqlite<br/>LangGraph SqliteSaver")]
        TURNS["conversation turns"] --> NC{"older turns<br/>> 60% of 4,000 tokens?"}
        NC -->|yes| MW["1 · memory writer<br/>durable facts out first"]
        MW --> CMP["2 · compaction<br/>running summary + last 6 turns"]
        CMP --> CK
    end
    subgraph long["Long-term · per user"]
        PREF[("memory.sqlite · LangGraph SqliteStore<br/>(user, id, prefs)")]
        HIST[("history.sqlite<br/>one row per receipt line")]
        ACC[("accounts.sqlite<br/>profile · card metadata")]
    end
    MW -->|remember_explicit| PREF
    UL["planner update_list<br/>stated preference"] -->|remember_explicit| PREF
    HIST -->|infer_preferences<br/>≥ 3 purchases| PREF
    PREF -->|hints_for| MKT["price agents (rank)<br/>build_view (explicit filters)"]
    HIST -->|receipt prices,<br/>last 60 days| MKT
    ACC -->|cards · memberships · home| SOLVER["solver and store ranking"]
```

Preference record: item → {preference, kind (explicit or inferred), source, updated_at, confidence}. A broad list item never takes a narrower preference: "milk" does not inherit the preference saved for "organic a2 milk".

![Purchases and preferences (receipt details blurred)](../images/preferences.png)
![An explicit preference honoured in the plan](../images/preference-honoured.png)

## Components

| Name | File | Responsibility |
|---|---|---|
| `needs_compaction`, `compact`, `unsummarized` | `src/cartroute/memory/compaction.py` | `TOKEN_BUDGET = 4000`, `COMPACT_AT = 0.6`, `KEEP_LAST = 6`; summary plus structured facts |
| `PurchaseHistory` | `src/cartroute/memory/history.py` | Receipts (content-hash ids) and purchase lines per user |
| `remember_explicit` | `src/cartroute/memory/history.py` | Writes an explicit preference immediately; explicit wins over inferred |
| `infer_preferences` | `src/cartroute/memory/history.py` | `MIN_PURCHASES_FOR_INFERENCE = 3` |
| `hints_for`, `preferences`, `prefs_ns` | `src/cartroute/memory/history.py` | Namespace `("user", uid, "prefs")`; hints for the price agents |
| `meets_preference` | `src/cartroute/agents/market.py` | Drops rows that miss an explicit preferred brand |
| `sqlite_checkpointer` | `src/cartroute/graph/chat_graph.py` | Thread persistence |
| Purchases and preferences page | `src/cartroute/ui/views/profile.py` | View, edit and delete preferences and receipts |

## Decisions

- ADR-017: receipts, purchase history and preferences.
- ADR-018: compaction with structured memory, adopted after E3 (−71% tokens per turn, recall 100%).
- ADR-022: what ships.

## Failure modes

| Failure | Handling |
|---|---|
| A fact is lost in compaction | The memory writer saves preferences before turns are summarised; E3 measures recall |
| A single purchase becomes a "preference" | Inference needs 3+ purchases; inferred preferences only rank |
| An inferred preference conflicts with a stated one | Explicit always wins |
| Preference leaks to a broader item | `hints_for` refuses narrower-to-broader matches |
| A receipt price bypasses a preference | `build_view` applies `meets_preference` to receipt rows too (FAILURE_LOG, Dec 9) |
| The user wants data removed | Manage data on the profile page; profile changes are audited |

## How to verify

| Command | What it shows |
|---|---|
| `uv run pytest tests/test_compaction_e3.py tests/test_receipts_memory.py` | Compaction trigger, writer, inference threshold, preference filter across sources |
| `make e3` | LIVE: full history vs compaction + memory |
| `make import-receipts USER_NAME=u` | Load structured receipts into a user's history |
