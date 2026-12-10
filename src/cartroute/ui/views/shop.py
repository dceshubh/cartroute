"""Shop page: build a list by chatting, confirm it, and get the cheapest trip (LangGraph planner)."""

from __future__ import annotations

from datetime import date

import streamlit as st
from langgraph.types import Command

from cartroute.accounts.explain import describe_rule
from cartroute.accounts.profile import UserProfile
from cartroute.agents.market import planner_market, split_offer
from cartroute.agents.offers import stale_cards
from cartroute.agents.receipts import extract_receipt, receipt_id
from cartroute.agents.shopping import build_planner_graph, finish_trip, pending_confirmation, source_label
from cartroute.config import load_settings
from cartroute.data.world import World
from cartroute.domain.models import Plan, PlanStatus
from cartroute.llm import chat_model
from cartroute.memory.compaction import compact, needs_compaction, unsummarized
from cartroute.memory.history import infer_preferences
from cartroute.observability import traced
from cartroute.ui import theme
from cartroute.ui.state import (
    accounts,
    ai_on,
    chain_name,
    chains,
    current_profile,
    demo_world,
    history,
    market_service,
    memory_store,
    monitor,
    planner_saver,
    planner_thread,
    require_profile,
    voice_input,
)


def live_prices() -> bool:
    return ai_on() and st.session_state.get("live_prices", True)


def planner(profile: UserProfile):
    area = profile.home_label or "Bellevue, WA"
    market = planner_market(
        market_service(), profile.user_id, area, memory_store(), history(), profile.memberships
    )

    return build_planner_graph(
        demo_world(),
        lambda: current_profile() or profile,
        chat_model("planner", load_settings()),
        planner_saver(),
        market=market if live_prices() else None,
        store=memory_store(),
    )


@traced("planner.turn")
def planner_turn(text: str, profile: UserProfile) -> None:
    cfg = planner_thread(profile.user_id)
    graph = planner(profile)
    # `summarized_count` counts from the first message; the transcript is only the newest 500.
    total = accounts().message_count(profile.user_id, thread="planner")
    transcript = accounts().messages(profile.user_id, thread="planner", limit=500)
    accounts().append_message(profile.user_id, "user", text, thread="planner")
    values = graph.get_state(cfg).values
    done = values.get("summarized_count", 0)
    summary = values.get("summary")
    pending = unsummarized(transcript, total, done)
    if needs_compaction(pending):
        with (
            st.spinner("Tidying up our conversation…"),
            monitor().run("memory.compact", profile.user_id, evals=False) as run,
        ):
            c = compact(
                pending, chat_model("router", load_settings()), memory_store(), profile.user_id, summary
            )
            run.observe({"reply": f"{c.compacted_turns} turn(s) compacted"})
        summary, done = c.summary, done + c.compacted_turns
    recent = unsummarized(transcript, total, done)
    if pending_confirmation(graph, cfg) is not None:  # a new message replaces an unanswered confirmation
        graph.update_state(cfg, {"reply": ""}, as_node="plan")
    with st.spinner("Thinking…"):
        try:
            with monitor().run("planner.turn", profile.user_id) as run:
                out = graph.invoke(
                    {
                        "message": text,
                        "history": recent,
                        "summary": summary,
                        "summarized_count": done,
                        "force_replan": False,  # a chat turn is always understood first
                    },
                    cfg,
                )
                waiting = pending_confirmation(graph, cfg) is not None
                run.observe(out, waiting)
            reply = out.get("reply") or ""
            if waiting:
                reply = "Here's the list I'll plan for. Check it on the right and press **Plan it**."
        except Exception as e:
            reply = f"Sorry, that failed: {type(e).__name__}: {e}"
    accounts().append_message(profile.user_id, "assistant", reply, thread="planner")


@traced("planner.confirm")
def confirm_list(graph, cfg: dict, drop: list[str], profile: UserProfile) -> str:
    """The user pressed Plan it: resume the paused graph (this is where live prices are scanned)."""
    with monitor().run("planner.confirm", profile.user_id) as run:
        out = graph.invoke(Command(resume={"remove": drop}), cfg)
        run.observe(out, pending_confirmation(graph, cfg) is not None)
    return out.get("reply", "")


def page() -> None:
    profile = require_profile()
    world = demo_world()
    theme.page_header(
        "Shop",
        "What do you need?",
        "Add groceries any time, then ask for a plan (“Saturday, at most 2 stores”). Change it in "
        "plain words: "
        "“skip Walmart”, “remove eggs”, “add paneer”.",
    )
    st.toggle(
        "Live prices at every grocery store near me",
        value=True,
        key="live_prices",
        disabled=not ai_on(),
        help="Off: plan on the small synthetic demo catalog (fast, offline)",
    )
    if live_prices():
        theme.banner(
            "Live prices: I find every grocery store within your radius and check current prices for "
            "your list "
            "in parallel (store sites, weekly ads, Kroger API, delivery apps), each with its source. "
            "A new list "
            "takes about a minute; repeats are cached for 3 days."
        )
    else:
        theme.banner("Demo mode: prices come from a small synthetic catalog.", "amber")
    if stale := stale_cards(profile):
        theme.banner(
            f"Card rates for {', '.join(c.name for c in stale)} may be out of date. Refresh them on My "
            "profile so current offers are counted.",
            "amber",
        )
    cfg = planner_thread(profile.user_id)
    graph = planner(profile)
    state = graph.get_state(cfg).values
    waiting = pending_confirmation(graph, cfg)
    if state.get("plan") or state.get("unpriced"):
        trip_section(state, graph, cfg, world, profile)
    chat_col, side_col = st.columns([1.6, 1], gap="large")

    with side_col:
        list_panel(state, world)
        receipt_panel(profile, graph, cfg, state)
        if waiting is not None:
            confirm_panel(graph, cfg, waiting, world, profile)

    with chat_col:
        history = accounts().messages(profile.user_id, thread="planner")
        if not history:
            with st.chat_message("assistant"):
                st.markdown(
                    "Tell me what you need, e.g. *“milk, eggs, bread and paneer”*. When you're ready, say "
                    "*“plan it for Saturday”*."
                )
        for role, content in history[-30:]:
            with st.chat_message(role):
                st.markdown(content)
        prompt = st.chat_input("Add items, ask for a plan, or change it…", disabled=not ai_on())
        spoken = voice_input("shop_voice")
        if prompt or spoken:
            planner_turn(prompt or spoken, profile)
            st.rerun()
        if not ai_on():
            theme.banner("The AI assistant is off: add OPENAI_API_KEY to .env and restart.", "amber")

    past = state.get("past_trips") or []
    if past:
        with st.expander(f"Past trips ({len(past)})"):
            for t in reversed(past[-20:]):
                cost = f"${t['net_cost']:.2f}" if t.get("net_cost") is not None else "no prices"
                st.write(
                    f"**{t.get('date') or 'undated'}** · {', '.join(t['stores']) or '—'} · {cost} · "
                    f"{', '.join(t['items'])}"
                )


def receipt_panel(profile: UserProfile, graph, cfg: dict, state: dict) -> None:
    """Upload a receipt: extract → check → save history, learn preferences, close the planned trip."""
    with st.expander("Upload a receipt", icon=":material/receipt_long:"):
        up = st.file_uploader(
            "Photo, screenshot or PDF", type=["jpg", "jpeg", "png", "webp", "pdf"], key="receipt"
        )
        if up is None or not ai_on():
            return
        rid = receipt_id(up.getvalue())  # content hash: the same receipt re-uploaded is recognised
        key = f"parsed_{rid}"
        if key not in st.session_state:
            with st.spinner("Reading the receipt…"):
                try:
                    with monitor().run("receipt.extract", profile.user_id, evals=False) as run:
                        st.session_state[key] = extract_receipt(
                            up.getvalue(), up.name, chat_model("extractor", load_settings()), chains()
                        )
                        run.observe({"reply": f"{len(st.session_state[key].lines)} line(s) read"})
                except Exception as e:
                    st.error(f"Couldn't read that receipt: {type(e).__name__}: {e}")
                    return
        r = st.session_state[key]
        when = f"{r.purchased_at:%b %-d}" if r.purchased_at else "date unknown"
        check = {True: "adds up ✓", False: "doesn't add up ⚠", None: "no subtotal printed"}[r.reconciled]
        st.markdown(f"**{r.store_name}** · {when} · {len(r.lines)} lines · ${r.total:.2f} ({check})")
        st.dataframe(
            [
                {"Line": ln.raw_text, "Item": ln.item or "—", "Paid": f"${ln.line_total:.2f}"}
                for ln in r.lines
            ],
            hide_index=True,
            width="stretch",
        )
        for n in r.notes:
            st.caption(n)
        if st.button("Save receipt", type="primary", key=f"save_{rid}"):
            added = history().add(profile.user_id, rid, r)
            if not added:
                st.info("You've already saved this receipt.")
                return
            learned = infer_preferences(memory_store(), history(), profile.user_id)
            msg = f"Saved {added} receipt lines from {r.store_name}."
            if learned:
                msg += " I now know your usual " + ", ".join(x["item"] for x in learned[:5]) + "."
            planned = state.get("plan_date")
            if (
                planned
                and r.purchased_at
                and abs((r.purchased_at.date() - date.fromisoformat(planned)).days) <= 3
            ):
                graph.update_state(cfg, finish_trip(state, actual_spend=r.total), as_node="complete")
                msg += f" Your trip for {planned} is marked done (you spent ${r.total:.2f})."
            accounts().append_message(profile.user_id, "assistant", msg, thread="planner")
            del st.session_state[key]
            st.rerun()


def list_panel(state: dict, world: World) -> None:
    rows = []
    for e in state.get("shopping_list", []):
        prod = world.products.get(e.get("product_id") or "")
        label = prod.name if prod else "priced when you plan" if e.get("product_id") is None else "unknown"
        qty = f" ×{e['quantity']}" if e["quantity"] > 1 else ""
        rows.append((e["name"] + qty, theme.chips([(label, "grey" if prod else "amber")])))
    cons = state.get("constraints", {})
    chips = [(_day_label(str(cons["day"])), "blue")] if cons.get("day") else []
    if cons.get("max_stops"):
        chips.append((f"≤ {cons['max_stops']} stores", "grey"))
    chips += [(f"only {chain_name(c)}", "") for c in cons.get("only_chains", [])]
    chips += [(f"no {chain_name(c)}", "amber") for c in cons.get("avoid_chains", [])]
    body = theme.kv(rows) if rows else '<div class="cr-muted">Empty. Tell me what you need.</div>'
    extra = f'<div style="margin-top:8px">{theme.chips(chips)}</div>' if chips else ""
    n = len(rows)
    theme.card(f'<div class="cr-eyebrow">Your list · {n} item{"s" if n != 1 else ""}</div>' + body + extra)


def _day_label(day: str) -> str:
    """A pinned ISO date reads as 'Fri, Dec 4'; a relative day ('Saturday') is shown as said."""
    try:
        return f"{date.fromisoformat(day):%a, %b %-d}"
    except ValueError:
        return day


def confirm_panel(graph, cfg: dict, waiting: dict, world: World, profile: UserProfile) -> None:
    with theme.panel():
        theme.section("Plan this list?")
        drop = []
        ckpt = (
            graph.get_state(cfg).config["configurable"].get("checkpoint_id", "")
        )  # fresh keys per confirmation
        for e in waiting["shopping_list"]:
            prod = world.products.get(e.get("product_id") or "")
            if live_prices():
                if not st.checkbox(e["name"], value=True, key=f"keep_{ckpt}_{e['name']}"):
                    drop.append(e["name"])
                continue
            if prod is None:
                st.caption(f"{e['name']}: not matched yet; it stays on your list but isn't planned")
                continue
            if not st.checkbox(f"{e['name']} → {prod.name}", value=True, key=f"keep_{ckpt}_{e['name']}"):
                drop.append(e["name"])
        if st.button("Plan it", type="primary", icon=":material/route:", width="stretch"):
            msg = (
                "Checking prices at every store near you…"
                if live_prices()
                else "Finding the cheapest stores…"
            )
            with st.spinner(msg):
                try:
                    reply = confirm_list(graph, cfg, drop, profile)
                except Exception as e:
                    reply = f"Sorry, planning failed: {type(e).__name__}: {e}"
            accounts().append_message(profile.user_id, "assistant", reply, thread="planner")
            st.rerun()


def trip_section(state: dict, graph, cfg: dict, world: World, profile: UserProfile) -> None:
    """The planned trip comes first: when, where, what it costs; mark it done or re-plan."""
    plan = Plan.model_validate(state["plan"]) if state.get("plan") else None
    when = date.fromisoformat(state["plan_date"]) if state.get("plan_date") else None
    unpriced = state.get("unpriced") or []
    with theme.panel():
        head, b1, b2 = st.columns([3, 1, 1])
        with head:
            theme.eyebrow("Planned trip")
            stores = [s.store_name for s in plan.stops] if plan else []
            stores += [u["store_name"] for u in unpriced if u["store_name"] not in stores]
            title = f"{when:%A, %b %-d}" if when else "Your trip"
            theme.html(f'<div class="cr-section" style="font-size:1.35rem">{theme.escape(title)}</div>')
            st.caption(" → ".join(stores) + " · add or remove items in the chat and the trip updates itself")
        if b1.button(
            "Re-plan",
            icon=":material/refresh:",
            width="stretch",
            disabled=not ai_on(),
            help="Plan again with your current cards, offers and discounts",
        ):
            planner_turn("Plan my current list again with the same constraints.", profile)
            st.rerun()
        if b2.button(
            "Mark done",
            icon=":material/task_alt:",
            type="primary",
            width="stretch",
            help="You've shopped: archive this trip and start a new list",
        ):
            graph.update_state(cfg, finish_trip(state), as_node="complete")
            accounts().append_message(
                profile.user_id, "assistant", "Trip marked as done. Ready for a new list.", thread="planner"
            )
            st.rerun()
        names = state.get("plan_products") or {}
        if plan is not None:
            render_plan(plan, world, profile, unpriced, names)
        m = state.get("market")
        if m:
            covered = sum(1 for n in m["priced_at_brands"].values() if n)
            with st.expander(
                f"Checked {len(m['brands'])} grocery brands ({m['stores']} stores) · "
                f"{covered}/{len(m['priced_at_brands'])} items priced somewhere"
            ):
                st.write(", ".join(m["brands"]))
                st.write(
                    "Prices found per item: "
                    + ", ".join(f"{k}: {v} brand(s)" for k, v in m["priced_at_brands"].items())
                )
                if m.get("errors"):
                    st.caption("Couldn't check: " + ", ".join(m["errors"]))
        else:
            for store, names in _by_store(unpriced).items():
                theme.stop_header(1, store, "no price data yet: " + ", ".join(names))


def _by_store(unpriced: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for u in unpriced:
        out.setdefault(u["store_name"], []).append(u["name"])
    return out


def render_plan(
    plan: Plan, world: World, profile: UserProfile, unpriced: list[dict], names: dict[str, str] | None = None
) -> None:
    names = names or {}
    if plan.status is PlanStatus.INFEASIBLE:
        st.error(
            "No plan fits these limits.\n\n"
            + "\n".join(f"- {n}" for n in plan.notes)
            + "\n\nTry allowing more stores or a bigger radius."
        )
        return
    theme.stats_row(
        [
            theme.stat("Items", f"${plan.item_cost:.2f}"),
            theme.stat("Discounts", f"−${plan.discounts:.2f}", good=plan.discounts > 0),
            theme.stat("Card rewards", f"−${plan.rewards:.2f}", good=plan.rewards > 0),
            theme.stat(
                "You pay",
                f"${plan.net_cost:.2f}",
                hint=f"{len(plan.stops)} stop(s) · ~{plan.travel_miles:.1f} mi",
            ),
        ]
    )
    if profile.cards and not profile.reward_rules:
        theme.banner(
            "None of your cards has reward rates saved yet, so rewards show as $0. Refresh rates on My "
            "profile.",
            "amber",
        )
    cards = {c.card_id: c for c in profile.cards}
    rules = {r.rule_id: r for r in profile.reward_rules}
    by_chain = {c.chain_id: c for c in chains()}
    for stop in plan.stops:
        with theme.panel():
            card = cards.get(stop.card_id or "")
            rule = rules.get(stop.reward_rule_id or "")
            why = describe_rule(rule, card, by_chain) if rule and card else f"{stop.reward_rate:.1%} back"
            sub = f"Pay with {card.name if card else 'any card'} · {why}"
            if stop.discount:
                perk = next(
                    (p.name for p in sorted(getattr(profile, "perks", ()), key=lambda p: -p.percent_off)
                     if p.chain_id == stop.chain_id), "store discount",
                )  # fmt: skip
                sub += f" · your {stop.discount_rate:.0%} {perk} applies"
            if stop.reward_capped:
                sub += " · offer cap reached"
            theme.stop_header(stop.order, stop.store_name, sub)
            extra = [u["name"] for u in unpriced if u["store_id"] == stop.store_id]
            if extra:
                theme.html(
                    '<div class="cr-muted">Also pick up (no price data yet, not in totals): '
                    + theme.chips([(n, "amber") for n in extra])
                    + "</div>"
                )
            st.dataframe(
                [
                    {
                        "Item": ln.label,
                        "Product": split_offer(
                            names.get(ln.product_id)
                            or (world.products[ln.product_id].name if ln.product_id in world.products else "")
                        )[0],
                        "Offer / coupon": split_offer(names.get(ln.product_id) or "")[1],
                        "Qty": f"{ln.packs} × {ln.pack_qty}-pack" if ln.pack_qty > 1 else str(ln.packs),
                        "Price": f"${ln.unit_price_paid:.2f}",
                        "Total": f"${ln.line_cost:.2f}",
                        "Source": source_label(ln, names),
                    }
                    for ln in stop.lines
                ],
                hide_index=True,
                width="stretch",
            )
            parts = [f"Subtotal ${stop.subtotal:.2f}"]
            if stop.discount:
                parts.append(f"discount −${stop.discount:.2f}")
            parts.append(f"rewards −${stop.rewards:.2f}")
            st.caption(" · ".join(parts))
    if plan.unavailable_item_ids:
        st.caption("Not sold nearby in a usable pack size: " + ", ".join(plan.unavailable_item_ids))
