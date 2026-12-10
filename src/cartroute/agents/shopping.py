"""Chat planner: log groceries, ask for a trip, edit it, all in conversation (LangGraph, human-in-the-loop).

    message ─▶ understand (1 structured LLM call: intent + items + trip constraints, with recent turns)
            ─▶ update list (code)
            ─▶ resolve items to catalog products (exact/alias → word overlap → LLM pick-or-abstain)
            ─▶ confirm (LangGraph interrupt: the user approves the resolved list before planning)
            ─▶ solve (exact optimiser with the user's cards, discounts, memberships)
            ─▶ respond (numbers come only from the plan)

State lives in a per-user LangGraph thread (SQLite checkpointer), so "skip Walmart" or "you forgot paneer"
re-plans from where the conversation left off, even after a restart.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, timedelta
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.base import BaseStore
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from cartroute.accounts.profile import UserProfile
from cartroute.agents.market import MarketView
from cartroute.data.world import World, normalize
from cartroute.domain.models import ItemRequest, LineChoice, Plan, PlanStatus, PriceSource, Product
from cartroute.memory.history import remember_explicit
from cartroute.observability import traced
from cartroute.solver.solver import solve
from cartroute.solver.travel import haversine_miles

# --- what the LLM returns ----------------------------------------------------------------------------


class ItemMention(BaseModel):
    name: str = Field(description="The grocery item as the user said it, e.g. 'A2 milk', 'paneer'")
    quantity: int | None = Field(
        default=None,
        ge=1,
        le=20,
        description="How many packages, ONLY if stated, else null. 'a dozen eggs' = 1 (one carton), "
        "'2 gallons of milk' = 2, '3 avocados' = 3",
    )


class TripChanges(BaseModel):
    day: str | None = Field(default=None, description="Shopping day if stated, e.g. 'Saturday', 'tomorrow'")
    max_stops: int | None = Field(default=None, description="Most stores the user wants to visit")
    radius_miles: float | None = None
    only_chains: list[str] = Field(
        default=[], description="Chain ids to restrict to ('only Costco and Walmart')"
    )
    avoid_chains: list[str] = Field(default=[], description="Chain ids to avoid ('skip Walmart')")
    clear_chain_filters: bool = Field(default=False, description="True if the user lifts store restrictions")


class PreferenceMention(BaseModel):
    item: str = Field(description="The grocery item, e.g. 'milk'")
    preference: str = Field(description="What they prefer, in their words, e.g. 'organic A2, Kirkland'")


class ShoppingTurn(BaseModel):
    intent: Literal["log_items", "plan_trip", "edit", "show_list", "clear_list", "trip_done", "question"]
    add_items: list[ItemMention] = []
    remove_items: list[str] = Field(default=[], description="Items to drop from the list, as named")
    trip: TripChanges = TripChanges()
    reply: str | None = Field(default=None, description="Short answer, only for intent 'question'")
    preferences: list[PreferenceMention] = Field(
        default=[], description="Lasting product preferences the user states ('I only buy organic milk')"
    )


def understand_prompt(world: World, running: Sequence[str], constraints: dict[str, Any]) -> str:
    chains = ", ".join(f"{c.chain_id} ({c.name})" for c in world.chains.values())
    return (
        "You are the planner of a grocery app. Classify the newest message and extract its details.\n"
        "intent: log_items (adds groceries), plan_trip (asks for a plan / where to shop), edit (changes list "
        "or trip constraints, e.g. 'skip Walmart', 'remove eggs', 'max 2 stores', 'you forgot paneer'), "
        "show_list, clear_list, trip_done (the user finished the planned shopping trip: 'done', 'bought "
        "everything', 'that trip is done'), question (anything else).\n"
        "A plan request may also add items ('plan milk and eggs for Saturday').\n"
        f"Chain ids: {chains}.\n"
        "quantity counts packages as sold: 'a dozen eggs' or 'a loaf of bread' is 1, not 12.\n"
        "If the user states a lasting product preference ('I only buy organic milk', 'we like Amul paneer'), "
        "put it in preferences as well.\n"
        "Never invent items, quantities or stores the user did not mention."
    )


def context_prompt(
    running: Sequence[str],
    constraints: dict[str, Any],
    summary: str | None,
    history: Sequence[tuple[str, str]],
) -> str:
    """The changing part of the prompt, after the fixed instructions so the provider can cache the prefix."""
    parts = [
        f"Current list: {', '.join(running) or 'empty'}. Current trip constraints: {constraints or 'none'}."
    ]
    if summary:
        parts.append(f"Summary of the earlier conversation:\n{summary}")
    if history:
        parts.append("Recent conversation:\n" + "\n".join(f"{r}: {t[:400]}" for r, t in history[-8:]))
    return "\n".join(parts)


def understand_turn(
    llm: BaseChatModel,
    world: World,
    message: str,
    running: Sequence[str] = (),
    constraints: dict[str, Any] | None = None,
    summary: str | None = None,
    history: Sequence[tuple[str, str]] = (),
) -> ShoppingTurn:
    """The planner's first step: one user message → intent, items and trip changes (also used by evals)."""
    constraints = constraints or {}
    fixed = understand_prompt(world, running, constraints)
    context = context_prompt(running, constraints, summary, history)
    raw = llm.with_structured_output(ShoppingTurn).invoke(
        [SystemMessage(fixed), SystemMessage(context), HumanMessage(message)]
    )
    return raw if isinstance(raw, ShoppingTurn) else ShoppingTurn.model_validate(raw)


# --- item resolution ----------------------------------------------------------------------------------


class ProductChoice(BaseModel):
    product_id: str | None = Field(
        description="Best matching product id from the candidates, or null if none fits"
    )


def _tokens(text: str) -> set[str]:
    stop = {"of", "the", "a", "an", "some", "organic", "fresh", "pack", "lb", "oz", "gal", "ct"}
    return {t for t in normalize(text).split() if t not in stop}


def candidate_products(name: str, products: dict[str, Product], k: int = 5) -> list[Product]:
    """Rank catalog products by word overlap with the item name (name, brand, aliases)."""
    want = _tokens(name)
    scored = []
    for p in products.values():
        words = _tokens(" ".join([p.name, p.brand or "", p.category, *p.aliases]))
        overlap = len(want & words)
        if overlap:
            scored.append((overlap / max(len(want), 1), p.product_id, p))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [p for _, _, p in scored[:k]]


@traced("planner.resolve_item", process_inputs=lambda d: {"name": d.get("name")})  # not the catalog
def resolve_item(name: str, products: dict[str, Product], llm: BaseChatModel | None) -> str | None:
    """Exact name/alias first; then one strong word-overlap match; otherwise the LLM picks or abstains."""
    key = normalize(name)
    for p in products.values():
        if key in {normalize(p.name), normalize(p.product_id), *(normalize(a) for a in p.aliases)}:
            return p.product_id
    cands = candidate_products(name, products)
    if not cands:
        return None
    top = cands[0]
    if len(cands) == 1 and _tokens(name) <= _tokens(top.name + " " + " ".join(top.aliases)):
        return top.product_id  # every word the shopper used is in this one product: unambiguous
    if llm is None:
        return None
    listing = "\n".join(f"- {p.product_id}: {p.name}" + (f" ({p.brand})" if p.brand else "") for p in cands)
    choice = llm.with_structured_output(ProductChoice).invoke(
        [
            SystemMessage(
                "Pick the product the shopper means. If none clearly matches, return null. Never guess."
            ),
            HumanMessage(f"Shopper wrote: {name!r}\nCandidates:\n{listing}"),
        ]
    )
    pid = (
        choice.product_id
        if isinstance(choice, ProductChoice)
        else ProductChoice.model_validate(choice).product_id
    )
    return pid if pid in products else None


# --- graph state --------------------------------------------------------------------------------------


def _replace(_old: Any, new: Any) -> Any:
    return new


class ListEntry(TypedDict):
    name: str
    quantity: int
    product_id: str | None


class PlannerState(TypedDict, total=False):
    message: str
    history: list[tuple[str, str]]
    summary: str | None  # compacted summary of older turns (memory/compaction.py)
    summarized_count: int  # transcript messages already folded into `summary`
    turn: dict[str, Any]
    shopping_list: Annotated[list[ListEntry], _replace]
    constraints: Annotated[dict[str, Any], _replace]
    plan: dict[str, Any] | None
    plan_date: str | None  # ISO date the current plan is for
    plan_products: dict[str, str]  # product id → name, for live-market plans
    market: dict[str, Any]  # summary of the last market scan (brands, stores, coverage)
    unpriced: list[dict[str, Any]]  # items with no price data yet: {"name", "store_id", "store_name"}
    past_trips: Annotated[list[dict[str, Any]], _replace]  # completed trips, newest last
    reply: str
    note: str | None
    force_replan: bool  # scheduler: re-plan the current list with fresh prices, no chat turn, no confirmation


CONFIRM_REPLY = "Here's the list I'll plan for. Confirm to plan it."


def next_weekday(day: str | None, today: date) -> date:
    """'today', 'tomorrow', a weekday name, or an ISO date (pinned by an earlier plan) → a date."""
    if not day:
        return today
    d = day.strip().lower()
    try:
        return date.fromisoformat(d)
    except ValueError:
        pass
    if d == "today":
        return today
    if d == "tomorrow":
        return today + timedelta(days=1)
    names = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    for i, n in enumerate(names):
        if n.startswith(d[:3]):
            return today + timedelta(days=(i - today.weekday()) % 7)
    return today


SOURCE_LABELS = {
    PriceSource.KROGER_API: "Kroger API",
    PriceSource.WEBSITE: "store site",
    PriceSource.WEEKLY_AD: "weekly ad",
    PriceSource.DELIVERY_APP: "delivery app",
    PriceSource.RECEIPT: "receipt",
    PriceSource.MANUAL: "manual",
    PriceSource.SYNTHETIC: "demo data",
}
DELIVERY_NOTE = (
    "Some prices come from a delivery app (Instacart, DoorDash…) and may differ in store; "
    "check the Source column."
)


def source_label(line: LineChoice, product_names: dict[str, str] | None = None) -> str:
    """Where a plan line's price came from, for the plan table; a stale fallback says so."""
    if "· stale" in (product_names or {}).get(line.product_id, ""):
        return "stale"
    return SOURCE_LABELS.get(PriceSource(line.price_source), str(line.price_source))


def uses_delivery_app(plan: Plan) -> bool:
    return any(ln.price_source == PriceSource.DELIVERY_APP for s in plan.stops for ln in s.lines)


def plan_to_dict(plan: Plan) -> dict[str, Any]:
    return plan.model_dump(mode="json")


def summarize_plan(plan: Plan, world: World, profile: UserProfile, labels: dict[str, str]) -> str:
    if plan.status is PlanStatus.INFEASIBLE:
        reasons = "; ".join(plan.notes) or "no combination of stores covers the list"
        return f"I couldn't find a plan within those limits ({reasons}). Try allowing more stores."
    cards = {c.card_id: c.name for c in profile.cards}
    lines = [f"Here's the cheapest plan: **{len(plan.stops)} stop(s)**, you pay **${plan.net_cost:.2f}**."]
    for s in plan.stops:
        items = ", ".join(sorted({labels.get(ln.item_id, ln.label) for ln in s.lines}))
        card = cards.get(s.card_id or "", "any card")
        perk = next(
            (p.name for p in sorted(profile.perks, key=lambda p: -p.percent_off) if p.chain_id == s.chain_id),
            "discount",
        )
        extra = f", your {s.discount_rate:.0%} {perk}" if s.discount else ""
        lines.append(
            f"{s.order}. **{s.store_name}**: {items} (pay with {card}, {s.reward_rate:.1%} back{extra})"
        )
    if plan.unavailable_item_ids:
        lines.append(
            "\nNot available nearby: " + ", ".join(labels.get(i, i) for i in plan.unavailable_item_ids)
        )
    tip = "Say things like “skip Walmart”, “max 2 stores” or “add bananas” to change it."
    return lines[0] + "\n\n" + "\n".join(lines[1:]) + "\n\n" + tip


# --- the graph ----------------------------------------------------------------------------------------


def build_planner_graph(
    world: World,
    profile_loader: Any,
    llm: BaseChatModel,
    checkpointer: BaseCheckpointSaver | None = None,
    today: date | None = None,
    market: Callable[[list[str], tuple[float, float], float], MarketView] | None = None,
    store: BaseStore | None = None,
) -> CompiledStateGraph:
    """`profile_loader()` returns the current UserProfile (cards and discounts can change between turns).

    With `market` (items, home, radius → MarketView) the planner prices the list live at every grocery store
    in range instead of using `world`'s fixed catalog; `world` then only supplies chain names for the prompt.
    """

    @traced("planner.understand")
    def understand(state: PlannerState) -> dict[str, Any]:
        running = [e["name"] for e in state.get("shopping_list", [])]
        turn = understand_turn(
            llm, world, state["message"], running, state.get("constraints", {}), state.get("summary"),
            state.get("history", []),
        )  # fmt: skip
        return {"turn": turn.model_dump()}

    def update_list(state: PlannerState) -> dict[str, Any]:
        turn = ShoppingTurn.model_validate(state["turn"])
        if turn.preferences and store is not None:  # explicit statements are remembered immediately
            uid = profile_loader().user_id
            for pm in turn.preferences:
                remember_explicit(store, uid, pm.item, pm.preference, "planner chat")
        items = list(state.get("shopping_list", []))
        update: dict[str, Any] = {}
        if turn.intent == "clear_list":
            items = []
            update["plan"] = None
        for r in turn.remove_items:  # "remove milk" also drops "A2 milk"
            want = _tokens(r)
            items = [
                e
                for e in items
                if not (normalize(e["name"]) == normalize(r) or (want and want <= _tokens(e["name"])))
            ]
        have = {normalize(e["name"]): i for i, e in enumerate(items)}
        for m in turn.add_items:
            k = normalize(m.name)
            if k in have:  # re-mentioned: change the quantity only if one was stated
                if m.quantity:
                    items[have[k]] = {**items[have[k]], "quantity": m.quantity}
            else:
                items.append({"name": m.name, "quantity": m.quantity or 1, "product_id": None})
                have[k] = len(items) - 1
        cons = dict(state.get("constraints", {}))
        t = turn.trip
        if t.clear_chain_filters:
            cons.pop("only_chains", None)
            cons.pop("avoid_chains", None)
        if t.day:
            cons["day"] = t.day
        if t.max_stops:
            cons["max_stops"] = max(1, min(4, t.max_stops))
        if t.radius_miles:
            cons["radius_miles"] = t.radius_miles
        valid = set(world.chains)
        unknown = [c for c in (*t.only_chains, *t.avoid_chains) if c not in valid]
        only = [c for c in t.only_chains if c in valid]
        avoid = [c for c in t.avoid_chains if c in valid]
        if only:  # the newest instruction wins: "only QFC" un-skips QFC
            cons["only_chains"] = only
            cons["avoid_chains"] = [c for c in cons.get("avoid_chains", []) if c not in only]
        if avoid:
            cons["avoid_chains"] = sorted({*cons.get("avoid_chains", []), *avoid})
            if cons.get("only_chains"):
                cons["only_chains"] = [c for c in cons["only_chains"] if c not in avoid]
        for k in ("only_chains", "avoid_chains"):
            if k in cons and not cons[k]:
                del cons[k]
        if unknown:
            update["note"] = f"I don't know the store(s) {', '.join(unknown)}, so I ignored that filter."
        return {**update, "shopping_list": items, "constraints": cons}

    def resolve(state: PlannerState) -> dict[str, Any]:
        # A reply while the graph waits for confirmation; plan() overwrites it once the list is planned.
        out: dict[str, Any] = {"force_replan": False, "reply": CONFIRM_REPLY}
        if market is not None:
            return out  # live market: items are priced by name at plan time, no catalog matching needed
        items = []
        for e in state.get("shopping_list", []):
            pid = e.get("product_id") or resolve_item(e["name"], world.products, llm)
            items.append({**e, "product_id": pid})
        return {**out, "shopping_list": items}

    def confirm(state: PlannerState) -> dict[str, Any]:
        # interrupt() must come first: on resume LangGraph re-runs this node from the top.
        decision = interrupt(
            {"shopping_list": state.get("shopping_list", []), "constraints": state.get("constraints")}
        )
        if isinstance(decision, dict) and decision.get("remove"):
            # Only matched items can be unticked away; unmatched ones stay on the list and are reported.
            drop = set(decision["remove"])
            keep = [
                e
                for e in state["shopping_list"]
                if not (e["name"] in drop and (market is not None or e.get("product_id")))
            ]
            return {"shopping_list": keep}
        return {}

    def plan(state: PlannerState) -> dict[str, Any]:
        profile = profile_loader()
        listed = state.get("shopping_list", [])
        if not listed:
            return {
                "plan": None,
                "unpriced": [],
                "force_replan": False,
                "reply": "Your list is empty. Tell me what you need first.",
            }
        cons = state.get("constraints", {})
        home = (
            (profile.home_lat, profile.home_lon)
            if profile.has_home
            else (world.profile.home_lat, world.profile.home_lon)
        )
        radius = cons.get("radius_miles", profile.radius_miles)
        extra: dict[str, Any] = {}
        if market is not None:
            # Live market: discover every grocery store in range and scan current prices for this list.
            view = market([e["name"] for e in listed], home, radius)
            base_ctx = view.context
            options = {e["name"]: tuple(view.item_products.get(e["name"], ())) for e in listed}
            extra = {"plan_products": view.product_names, "market": market_summary(view)}
        else:
            base_ctx = world.context()
            options = {e["name"]: (e["product_id"],) if e.get("product_id") else () for e in listed}
        entries = [e for e in listed if options[e["name"]]]
        unmatched = [e["name"] for e in listed if not options[e["name"]]]
        items = tuple(
            ItemRequest(
                item_id=f"i{n}",
                label=e["name"],
                acceptable_product_ids=options[e["name"]],
                quantity=e["quantity"],
                bulk_ok=True,
            )
            for n, e in enumerate(entries)
        )
        only = cons.get("only_chains") or None
        avoid = set(cons.get("avoid_chains", []))
        allowed = tuple(c for c in (only or base_ctx.chains) if c not in avoid) if (only or avoid) else None
        if allowed == ():
            return {
                "plan": None,
                "force_replan": False,
                "reply": "No stores are left after your filters. Say “any store” to reset them.",
            }
        now = today or date.today()
        day = max(next_weekday(cons.get("day"), now), now)  # a date pinned by an old plan never goes back
        # Pin the resolved date: "tomorrow" must not drift to the day after when the scheduler re-plans.
        pinned = {**cons, "day": day.isoformat()}
        ctx = profile.personalise(base_ctx)
        result = None
        if items:
            req = profile.model_copy(update={"home_lat": home[0], "home_lon": home[1]}).plan_request(
                items,
                day,
                max_stops=cons.get("max_stops", profile.max_stops),
                radius_miles=radius,
                allowed_chain_ids=allowed or None,
            )
            result = solve(req, ctx)
        labels = {i.item_id: i.label for i in items}
        unpriced = place_unpriced(unmatched, result, ctx, home, radius, allowed or None)
        if result is not None:
            reply = summarize_plan(result, world, profile, labels)
            if market is not None:
                m = extra["market"]
                reply = (
                    f"I checked live prices at {len(m['brands'])} grocery brands near you "
                    f"({m['stores']} stores)."
                    f"\n\n{reply}"
                )
                if m.get("note"):
                    reply = f"{m['note']}\n\n{reply}"
            if uses_delivery_app(result):
                reply += f"\n\n{DELIVERY_NOTE}"
        else:
            reply = "I don't have prices for anything on your list yet."
        if unpriced:
            by_store: dict[str, list[str]] = {}
            for u in unpriced:
                by_store.setdefault(u["store_name"], []).append(u["name"])
            reply += (
                "\n\nNo price data yet, so not in the totals; "
                + "; ".join(f"pick up {', '.join(names)} at {store}" for store, names in by_store.items())
                + "."
            )
        elif unmatched:
            reply += f"\n\nI couldn't find a store for {', '.join(unmatched)} within your limits."
        if state.get("note"):
            reply = f"{state['note']}\n\n{reply}"
        return {
            **extra,
            "plan": plan_to_dict(result) if result is not None else None,
            "plan_date": day.isoformat(),
            "constraints": pinned,
            "force_replan": False,
            "unpriced": unpriced,
            "reply": reply,
            "note": None,
        }

    def complete(state: PlannerState) -> dict[str, Any]:
        return finish_trip(state) | {
            "reply": "Marked that trip as done. Your list is empty and ready for next time."
        }

    def respond(state: PlannerState) -> dict[str, Any]:
        turn = ShoppingTurn.model_validate(state["turn"])
        items = state.get("shopping_list", [])
        listing = ", ".join(
            f"{e['name']}" + (f" ×{e['quantity']}" if e["quantity"] > 1 else "") for e in items
        )
        note = f"{state['note']} " if state.get("note") else ""
        if turn.intent == "question":
            reply = turn.reply or "I can help you build a list and plan the cheapest trip."
        elif turn.intent == "clear_list":
            reply = "Cleared your list."
        elif turn.intent == "trip_done":
            reply = "There's no planned trip to mark as done yet."
        else:
            added = ", ".join(m.name for m in turn.add_items)
            head = f"Added {added}. " if added else ""
            reply = f"{head}Your list: {listing or 'empty'}. Say “plan it for Saturday” when you're ready."
        return {"reply": note + reply, "note": None}

    def after_understand(state: PlannerState) -> str:
        intent = state["turn"]["intent"]
        if intent == "trip_done" and (state.get("plan") or state.get("unpriced")):
            return "complete"
        return "update"

    def after_update(state: PlannerState) -> str:
        intent = state["turn"]["intent"]
        if intent == "plan_trip":
            return "resolve"
        has_plan = state.get("plan") is not None or bool(state.get("unpriced"))
        if intent in ("edit", "log_items") and has_plan and state.get("shopping_list"):
            return "resolve"  # a planned trip updates itself when the list or limits change, no re-confirming
        return "respond"

    def after_resolve(state: PlannerState) -> str:
        return "confirm" if state["turn"]["intent"] == "plan_trip" else "plan"

    g = StateGraph(PlannerState)
    for name, fn in [
        ("understand", understand),
        ("update_list", update_list),
        ("resolve", resolve),
        ("confirm", confirm),
        ("plan", plan),
        ("respond", respond),
        ("complete", complete),
    ]:
        g.add_node(name, fn)
    g.add_conditional_edges(
        START, lambda s: "resolve" if s.get("force_replan") else "understand", ["resolve", "understand"]
    )
    g.add_conditional_edges("understand", after_understand, {"update": "update_list", "complete": "complete"})
    g.add_conditional_edges("update_list", after_update, {"resolve": "resolve", "respond": "respond"})
    g.add_conditional_edges("resolve", after_resolve, {"confirm": "confirm", "plan": "plan"})
    g.add_edge("confirm", "plan")
    g.add_edge("plan", END)
    g.add_edge("respond", END)
    g.add_edge("complete", END)
    return g.compile(checkpointer=checkpointer, store=store)


def place_unpriced(
    names: Sequence[str],
    plan: Plan | None,
    ctx: Any,
    origin: tuple[float, float],
    radius_miles: float,
    allowed_chain_ids: Sequence[str] | None,
) -> list[dict[str, Any]]:
    """Items we can't price still go on the trip: at a planned grocery stop, or the nearest eligible store.

    Never invents a price; these items are listed separately and left out of the totals.
    """
    if not names:
        return []
    stops = list(plan.stops) if plan is not None and plan.status is PlanStatus.OPTIMAL else []
    grocery = [s for s in stops if ctx.chains[s.chain_id].category == "grocery"]
    if grocery or stops:
        target = (grocery or stops)[0]
        sid, sname = target.store_id, target.store_name
    else:
        eligible = [
            s
            for s in ctx.stores.values()
            if (allowed_chain_ids is None or s.chain_id in allowed_chain_ids)
            and haversine_miles(origin, (s.lat, s.lon)) <= radius_miles
            and ctx.chains[s.chain_id].membership_required in (None, *ctx.memberships)
        ]
        if not eligible:
            return []
        near = min(eligible, key=lambda s: haversine_miles(origin, (s.lat, s.lon)))
        sid, sname = near.store_id, near.name
    return [{"name": n, "store_id": sid, "store_name": sname} for n in names]


def market_summary(view: MarketView) -> dict[str, Any]:
    def fresh(pid: str) -> bool:  # a last-seen (stale) price is a fallback, not coverage
        return " · stale" not in view.product_names.get(pid, "")

    priced = {item: sum(fresh(p) for p in pids) for item, pids in view.item_products.items()}
    return {
        "stale_used": sum(not fresh(p) for pids in view.item_products.values() for p in pids),
        "note": view.note,
        "brands": [b.name for b in view.brands],
        "stores": sum(len(b.stores) for b in view.brands),
        "priced_at_brands": priced,
        "errors": [s["brand_key"] for s in view.scans if s.get("error")],
    }


def scheduled_replan_input() -> dict[str, Any]:
    """Graph input for a scheduled refresh: skips understanding and confirmation; re-plans the list."""
    return {
        "force_replan": True,
        "turn": ShoppingTurn(intent="edit").model_dump(),
        "message": "",
        "history": [],
    }


def finish_trip(state: dict[str, Any], actual_spend: float | None = None) -> dict[str, Any]:
    """State update: archive the planned trip, start a fresh list (keep store limits, drop the day)."""
    plan = state.get("plan") or {}
    trip = {
        "date": state.get("plan_date"),
        "items": [e["name"] for e in state.get("shopping_list", [])],
        "stores": [s["store_name"] for s in plan.get("stops", [])],
        "net_cost": plan.get("net_cost"),
        "actual_spend": actual_spend,  # from the receipt that closed the trip, when there is one
    }
    cons = {k: v for k, v in (state.get("constraints") or {}).items() if k != "day"}
    return {
        "past_trips": [*(state.get("past_trips") or []), trip],
        "shopping_list": [],
        "plan": None,
        "plan_date": None,
        "unpriced": [],
        "constraints": cons,
    }


def pending_confirmation(graph: CompiledStateGraph, config: dict[str, Any]) -> dict[str, Any] | None:
    """The interrupt payload if the thread is waiting for the user to confirm the list, else None."""
    snap = graph.get_state(config)
    for task in snap.tasks:
        for intr in getattr(task, "interrupts", ()):
            return intr.value
    return None
