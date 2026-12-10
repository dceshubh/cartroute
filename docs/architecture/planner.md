# Planner graph

[← Architecture index](README.md)

The planner turns chat messages into a shopping list and then into a trip. It is a LangGraph `StateGraph` with one thread per user. One structured LLM call per turn reads the message: intent, items, trip changes and stated preferences. Everything after that is code. Before a new trip is priced, the graph pauses with `interrupt()` so the shopper can confirm the list. Pricing goes to the live market ([price-agents.md](price-agents.md)), the optimum comes from the solver ([solver.md](solver.md)), and the reply quotes only the solver's numbers.

## Graph

Generated from the compiled graph: [`../diagrams/planner_graph.mmd`](../diagrams/planner_graph.mmd).

```mermaid
flowchart TD
    START([start]) -->|normal turn| U[understand<br/>structured output]
    START -->|force_replan<br/>scheduler| R
    U -->|intent trip_done<br/>and a plan exists| C[complete<br/>finish_trip]
    U -->|otherwise| UL[update_list<br/>list, constraints,<br/>explicit preferences]
    UL -->|plan_trip, or an edit<br/>to a planned trip| R[resolve<br/>items → products]
    UL -->|question, log only| RE[respond]
    R -->|plan_trip| CF{{"confirm<br/>⏸ interrupt()"}}
    R -->|edit to a planned trip| P[plan<br/>market → solver → reply]
    CF -->|Command resume| P
    P --> END([end])
    RE --> END
    C --> END
```

![The confirm step: the list is shown before any price lookup](../images/confirm-list.png)

## Components

| Name | File | Responsibility |
|---|---|---|
| `build_planner_graph` | `src/cartroute/agents/shopping.py` | Builds and compiles the graph with checkpointer and store |
| `understand_turn`, `ShoppingTurn` | `src/cartroute/agents/shopping.py` | One structured call: intent, `ItemMention`s, `TripChanges`, `PreferenceMention`s |
| `PlannerState` | `src/cartroute/agents/shopping.py` | List, constraints, plan, plan date, unpriced items, summary, past trips |
| `confirm` node | `src/cartroute/agents/shopping.py` | `interrupt()` with the list; resumed by `Command(resume=...)` from the UI |
| `place_unpriced`, `market_summary` | `src/cartroute/agents/shopping.py` | Items with no price stay on the trip, placed at a stop (ADR-014) |
| `finish_trip` | `src/cartroute/agents/shopping.py` | Archives the trip into `past_trips`, keeps store limits, clears the list |
| `scheduled_replan_input` | `src/cartroute/agents/shopping.py` | Input that skips understanding and confirmation for a scheduled re-price |
| `pending_confirmation` | `src/cartroute/agents/shopping.py` | Tells the UI whether a thread waits on the confirm interrupt |
| `sqlite_checkpointer` | `src/cartroute/graph/chat_graph.py` | LangGraph SQLite checkpointer for `planner.sqlite` |
| `refresh_trips`, `run_daily` | `src/cartroute/scheduler.py` | Re-prices trips dated today or tomorrow; writes a change note to the chat |
| Assistant and Shop pages | `src/cartroute/ui/views/assistant.py`, `shop.py` | Chat, confirm button, itinerary, Mark done |

## Trip lifecycle

```mermaid
stateDiagram-v2
    [*] --> Listing: items logged
    Listing --> Waiting: plan_trip
    Waiting --> Planned: confirm
    Waiting --> Listing: edit list
    Planned --> Planned: edit list or limits (re-plan, no confirm)
    Planned --> Planned: scheduler re-price (change note)
    Planned --> Archived: "done" message · Mark done · receipt within 3 days
    Archived --> [*]
```

A receipt saved within 3 days of the plan date closes the trip and records `actual_spend` ([receipts.md](receipts.md)).

![Itinerary: store per item, card per stop, visiting order](../images/itinerary.png)
![A list edit re-plans a planned trip without asking again](../images/replan.png)

## Decisions

- ADR-002: LangGraph as the orchestration framework.
- ADR-011, ADR-012: model per role; one `understand` call instead of a separate router; confirm interrupt; LangSmith tracing.
- ADR-014: unpriced items stay on the trip; trips have a lifecycle.
- ADR-019: scheduler and fault tolerance.

## Failure modes

| Failure | Handling |
|---|---|
| The model misreads intent or items | The confirm step shows the list before any spend; the golden set measures this step ([evaluation.md](evaluation.md)) |
| Model output fails the schema | Pydantic validation; the turn returns a question instead of a plan |
| The process restarts mid-confirmation | State lives in the checkpointer; `pending_confirmation` restores the button |
| Some items have no price | They stay on the trip, labelled unpriced, at a stop that sells the category |
| The LLM invents an amount in the reply | The reply is built from solver output; the online check `reply_amounts_grounded` flags any amount not in the plan |
| A "done" message arrives with no plan | `after_understand` routes to `complete` only when a plan or unpriced items exist |

## How to verify

| Command | What it shows |
|---|---|
| `make demo-shop` | Offline: log items, plan, confirm, edit, re-plan |
| `make demo-chat` | Offline chat with a persisted thread |
| `uv run pytest tests/test_shopping_planner.py tests/test_chat.py tests/test_scheduler.py` | Graph routing, interrupt and resume, lifecycle, scheduled re-plan |
| `make golden` | LIVE: the understanding step on 24 requests × 3 repeats |
