# Planner graph

The chat planner is a LangGraph `StateGraph` built by `agents/shopping.py` `build_planner_graph`. The web app drives it from `ui/views/shop.py` (`planner_turn`, `confirm_list`). The scheduler drives it from `scheduler.py` (`refresh_trips`). Back to the [LLD index](../LLD.md). The HLD view is [architecture/planner.md](../architecture/planner.md).

## Graph

```mermaid
stateDiagram-v2
    [*] --> understand: chat turn
    [*] --> resolve: force_replan (scheduler)
    understand --> complete: intent trip_done and a trip exists
    understand --> update_list: otherwise
    update_list --> resolve: plan_trip, or edit/log_items while a trip is planned
    update_list --> respond: anything else
    resolve --> confirm: intent plan_trip
    resolve --> plan: edit of a planned trip, or scheduled re-plan
    confirm --> plan: resumed with Command(resume=...)
    plan --> [*]
    respond --> [*]
    complete --> [*]
    note right of confirm
        interrupt(): the graph pauses here
        until the user presses "Plan it"
    end note
```

Compiled with `checkpointer=SqliteSaver(planner.sqlite)` and `store=SqliteStore(memory.sqlite)`. The thread id is the user id (`ui/state.py` `planner_thread`), so a user's list and trip survive restarts.

## State schema: `PlannerState`

A `TypedDict(total=False)`. Keys without a reducer use LangGraph's default (the last write wins). `_replace` is an explicit "last write wins" reducer, used where a node must be able to replace a list with an empty one.

| Key | Type | Reducer | Written by | Meaning |
|---|---|---|---|---|
| `message` | `str` | default | caller | The user's text for this turn. |
| `history` | `list[tuple[str, str]]` | default | caller | Recent `(role, text)` turns the model may see, already cut by compaction. |
| `summary` | `str \| None` | default | caller | Running summary of older turns ([compaction hook](#compaction-hook)). |
| `summarized_count` | `int` | default | caller | How many transcript messages are folded into `summary`. |
| `turn` | `dict` | default | `understand` | The parsed `ShoppingTurn` (see below), as a dict. |
| `shopping_list` | `list[ListEntry]` | `_replace` | `update_list`, `resolve`, `confirm`, `finish_trip` | `ListEntry = {name, quantity, product_id}`. `product_id` stays `None` in live-market mode. |
| `constraints` | `dict` | `_replace` | `update_list`, `plan` | `day`, `max_stops` (clamped 1–4), `radius_miles`, `only_chains`, `avoid_chains`. `plan` pins `day` to an ISO date. |
| `plan` | `dict \| None` | default | `plan`, `finish_trip` | `Plan.model_dump(mode="json")` (`plan_to_dict`). |
| `plan_date` | `str \| None` | default | `plan` | ISO date of the current plan. |
| `plan_products` | `dict[str, str]` | default | `plan` | Product id → display name, for live-market plans. |
| `market` | `dict` | default | `plan` | `market_summary(view)`: `brands`, `stores`, `priced_at_brands`, `stale_used`, `errors`, `note`. |
| `unpriced` | `list[dict]` | default | `plan` | Items with no price data: `{name, store_id, store_name}` where to pick them up (`place_unpriced`). |
| `past_trips` | `list[dict]` | `_replace` | `finish_trip` | Completed trips: `date`, `items`, `stores`, `net_cost`, `actual_spend`. |
| `reply` | `str` | default | `resolve`, `plan`, `respond`, `complete` | Text shown to the user. Money in it comes only from solver output. |
| `note` | `str \| None` | default | `update_list` | A one-off note, e.g. an unknown store name in a filter. Cleared after use. |
| `force_replan` | `bool` | default | scheduler, `resolve`, `plan` | True only for a scheduled re-plan: skip understanding and confirmation. |

## What the LLM returns: `ShoppingTurn`

One structured-output call per message (`understand_turn`, model role `planner`). The prompt gets the running list, current constraints, the summary and recent turns.

| Field | Type | Notes |
|---|---|---|
| `intent` | `log_items`, `plan_trip`, `edit`, `show_list`, `clear_list`, `trip_done`, `question` | Drives routing. |
| `add_items` | `list[ItemMention]` | `name` as said ("A2 milk"), optional `quantity` (packages as sold). |
| `remove_items` | `list[str]` | "remove milk" also drops "A2 milk" (token subset match). |
| `trip` | `TripChanges` | `day`, `max_stops`, `radius_miles`, `only_chains`, `avoid_chains`, `clear_chain_filters`. Chain ids not in the catalog are ignored, with a note. |
| `reply` | `str \| None` | Only for `question`. |
| `preferences` | `list[PreferenceMention]` | `item` + `preference` in the user's words. Saved at once as **explicit** preferences (`memory/history.py` `remember_explicit`). |

The LLM decides what the user meant. Everything after that (list edits, constraint merging, routing) is code.

## Nodes

| Node | Inputs | Outputs | Side effects |
|---|---|---|---|
| `understand` | `message`, `shopping_list`, `constraints`, `summary`, `history` | `turn` | 1 LLM call (traced as `planner.understand`). |
| `update_list` | `turn`, `shopping_list`, `constraints` | `shopping_list`, `constraints`, maybe `note`, maybe `plan=None` | Writes explicit preferences to the LangGraph Store. Rules: a re-mentioned item changes quantity only if one was stated; the newest chain instruction wins ("only QFC" un-skips QFC). |
| `resolve` | `shopping_list` | `reply=CONFIRM_REPLY`, `force_replan=False`, and in catalog mode `product_id`s | Live-market mode does no matching here: items are priced by name at plan time. Catalog mode matches exact/alias → word overlap → LLM pick-or-abstain (`resolve_item`). |
| `confirm` | `shopping_list`, `constraints` | maybe a shorter `shopping_list` | Calls `interrupt(...)` first. See the contract below. |
| `plan` | list, constraints, profile | `plan`, `plan_date`, pinned `constraints`, `unpriced`, `reply`, and in live mode `plan_products`, `market` | Live mode calls `market(items, home, radius)`, which runs the whole [price pipeline](price-pipeline.md). Then `profile.personalise(ctx)` → `PlanRequest` → `solve`. |
| `respond` | `turn`, `shopping_list`, `note` | `reply`, `note=None` | No LLM call: answers `question`, `clear_list`, `show_list`, `log_items` from state. |
| `complete` | `plan`, `shopping_list`, `constraints` | `finish_trip(state)` + `reply` | Archives the trip and empties the list (see [trip lifecycle](#trip-lifecycle)). |

### Edge conditions

| From | Function | Rule |
|---|---|---|
| `START` | lambda | `force_replan` → `resolve`; else `understand`. |
| `understand` | `after_understand` | `trip_done` and (`plan` or `unpriced`) → `complete`; else `update_list`. |
| `update_list` | `after_update` | `plan_trip` → `resolve`. `edit` or `log_items` with a planned trip and a non-empty list → `resolve` (the trip updates itself without re-confirming). Else `respond`. |
| `resolve` | `after_resolve` | `plan_trip` → `confirm`; else `plan`. |

## Interrupt and resume contract

1. `confirm` calls `interrupt({"shopping_list": [...], "constraints": {...}})` before anything else. On resume LangGraph re-runs the node from the top, so nothing may come before the call.
2. The UI reads the payload with `pending_confirmation(graph, config)` and shows the list with tick boxes and a **Plan it** button.
3. **Plan it** calls `graph.invoke(Command(resume={"remove": [names]}), config)` (`ui/views/shop.py` `confirm_list`). `confirm` drops the unticked items that were matched (or every unticked item in live mode), then flows to `plan`.
4. **A new message while paused** replaces the pending confirmation: `planner_turn` calls `graph.update_state(cfg, {"reply": ""}, as_node="plan")` and then invokes the new turn.
5. While paused, the run is recorded with `outcome=awaiting_confirmation` and `stop_reason=interrupt:confirm_list` ([monitoring](monitoring.md)).

No web search runs before the user confirms. The confirm step is the cost gate as well as the quality gate.

## Fan-out from `plan`

`plan` doesn't fan out itself. It calls the `market` callable from `agents/market.py` `planner_market`. That callable runs a second, separate LangGraph (`build_market_graph`) whose `START` edge returns one `Send("price_agent", {"brand_key": k, "items": items})` per brand. The payload, reducer and per-agent steps are on the [price pipeline](price-pipeline.md#fan-out) page.

## Compaction hook

Compaction runs **outside** the graph, in `ui/views/shop.py` `planner_turn`, before each invoke:

1. Load the full transcript from `accounts.sqlite` `chat_messages` (thread `planner`, newest 500) and the graph's `summary` and `summarized_count`.
2. `unsummarized(transcript, total, summarized_count)` gives the turns not yet folded in.
3. If `needs_compaction(pending)` (their approximate tokens, `len(text) // 4`, pass `COMPACT_AT × TOKEN_BUDGET` = 0.6 × 4,000 = 2,400 tokens, and there are more than `KEEP_LAST` = 6 turns), call `memory/compaction.py` `compact(...)` with the `router` model:
   - **memory writer first:** one batched extraction (`Facts`) pulls lasting preferences out of the turns about to be summarised and writes them with `remember_explicit`;
   - **then the summary:** those turns become a short running summary; only the summary plus the last 6 turns go to the model from then on.
4. The invoke input carries `history` (the recent turns), `summary` and the new `summarized_count`. The full transcript stays in SQLite; only what the model sees shrinks.

The compaction itself is recorded as a `memory.compact` run (evals off).

## Trip lifecycle

| Event | Code | Effect on state |
|---|---|---|
| Plan | `plan` node | `plan`, `plan_date`, `constraints.day` pinned. |
| Edit ("skip Walmart") | `update_list` → `resolve` → `plan` | Re-plans at once; no confirmation. |
| Scheduled refresh | `scheduler.py` `refresh_trips` with `scheduled_replan_input()` | `force_replan=True`, `turn={"intent": "edit"}`: `START` → `resolve` → `plan` with fresh prices. A change note ("total $41.20 → $38.95") is posted to the chat. |
| Mark done | "Mark done" button, or intent `trip_done` → `complete` | `finish_trip(state)`: appends to `past_trips`, empties the list, clears `plan`, `plan_date`, `unpriced`, keeps limits but drops `day`. |
| Receipt closes the trip | `ui/views/shop.py` receipt upload | Saves the receipt to purchase history, re-infers preferences, then `finish_trip(state, actual_spend=total)`. |

## Change guide

| To… | Edit | Then update tests |
|---|---|---|
| Add an intent | `ShoppingTurn.intent`, `understand_prompt`, `after_understand` / `after_update`, `respond` | `tests/test_shopping_planner.py`, `tests/test_research_and_multiturn.py`; the golden set `evals/datasets/` and `make golden` |
| Add a state key | `PlannerState`; give it `_replace` if a node must be able to reset it to empty | `tests/test_shopping_planner.py` (thread persistence cases) |
| Add a trip constraint | `TripChanges`, `update_list` merge rules, `plan` (pass into `plan_request`) | `tests/test_shopping_planner.py`; the golden set's expected fields |
| Change compaction thresholds | `memory/compaction.py` `TOKEN_BUDGET`, `COMPACT_AT`, `KEEP_LAST` | `tests/test_compaction_e3.py`; ADR-018 records why the current values were adopted |
| Put something before `interrupt` in `confirm` | Don't: it re-runs on resume | — |
