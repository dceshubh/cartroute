# Memory

[← Architecture index](README.md)

CartRoute keeps two kinds of memory. Short-term memory is the planner thread in a LangGraph checkpointer: list, constraints, plan and the recent conversation. When the conversation grows past 60% of a 4,000-token budget, it is compacted into a summary, and a memory writer saves durable facts. Long-term memory is per-user preferences in a LangGraph Store and purchase history from receipts. Explicit preferences ("only Organic Valley milk") are saved immediately and filter prices from every source. Inferred preferences need 3 or more purchases and only rank results.

```mermaid
flowchart TB
    subgraph short["Short-term · per thread"]
        CK[("planner.sqlite<br/>SQLite checkpointer")]
        TURNS["recent turns<br/>keep last 6"] --> NC{"needs_compaction<br/>> 60% of 4k tokens"}
        NC -->|yes| CMP["compact · gpt-6-luna<br/>summary + Facts"]
        CMP --> SUM["summary in state"]
    end
    subgraph long["Long-term · per user"]
        PREF[("memory.sqlite · LangGraph Store<br/>(user, uid, prefs)")]
        HIST[("history.sqlite<br/>receipts, purchase lines")]
    end
    CMP -->|memory writer| PREF
    UL["planner update_list<br/>explicit preference"] -->|remember_explicit| PREF
    HIST -->|infer_preferences<br/>≥ 3 purchases| PREF
    PREF -->|hints_for| MKT["price agents<br/>(hints) and build_view filter"]
    HIST -->|receipt prices,<br/>last 60 days| MKT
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
