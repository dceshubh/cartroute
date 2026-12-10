"""Chat planner graph (LangGraph + interrupt) with scripted fake LLM outputs. Demo world data is synthetic."""

from __future__ import annotations

from datetime import date

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from cartroute.accounts.profile import UserProfile
from cartroute.agents.shopping import (
    ItemMention,
    ProductChoice,
    ShoppingTurn,
    TripChanges,
    build_planner_graph,
    next_weekday,
    pending_confirmation,
    resolve_item,
)
from cartroute.data.world import load_world
from cartroute.graph.chat_graph import sqlite_checkpointer
from conftest import DEMO_WORLD

WORLD = load_world(DEMO_WORLD)
PROFILE = UserProfile(
    user_id="u",
    display_name="u",
    home_lat=WORLD.profile.home_lat,
    home_lon=WORLD.profile.home_lon,
    memberships=("costco", "prime"),
)


class Scripted:
    """Returns the next scripted object for whichever schema is requested."""

    def __init__(self, script):
        self.script = list(script)

    def with_structured_output(self, schema):
        outer = self

        class Runner:
            def invoke(self, messages):
                for i, item in enumerate(outer.script):
                    if isinstance(item, schema):
                        return outer.script.pop(i)
                raise AssertionError(f"no scripted {schema.__name__} left")

        return Runner()


def test_resolve_item_exact_alias_llm_pick_and_abstain():
    assert resolve_item("Milk", WORLD.products, None) == "milk-a2-whole-half-gal"
    picker = Scripted([ProductChoice(product_id="yogurt-greek-32oz")])
    assert resolve_item("plain yogurt tub", WORLD.products, picker) == "yogurt-greek-32oz"
    abstain = Scripted([ProductChoice(product_id=None)])
    assert resolve_item("whole bananas bunch large", WORLD.products, abstain) in (None, "bananas-lb")
    assert resolve_item("motor oil", WORLD.products, Scripted([])) is None
    bogus = Scripted([ProductChoice(product_id="not-a-product")])
    assert resolve_item("greek style yogurt drink", WORLD.products, bogus) is None


def test_next_weekday():
    sat = next_weekday("Saturday", date(2026, 11, 30))  # a Monday
    assert sat == date(2026, 12, 5) and next_weekday("tomorrow", date(2026, 11, 30)) == date(2026, 12, 1)


def test_full_conversation_log_plan_confirm_edit(tmp_path):
    llm = Scripted(
        [
            ShoppingTurn(
                intent="log_items",
                add_items=[
                    ItemMention(name="milk", quantity=2),
                    ItemMention(name="eggs"),
                    ItemMention(name="bread"),
                ],
            ),
            ShoppingTurn(intent="plan_trip", trip=TripChanges(day="Saturday", max_stops=2)),
            ShoppingTurn(intent="edit", trip=TripChanges(avoid_chains=["walmart", "not_a_chain"])),
            ShoppingTurn(intent="edit", remove_items=["eggs"]),
        ]
    )
    cfg = {"configurable": {"thread_id": "u:planner"}}
    with sqlite_checkpointer(tmp_path / "p.sqlite") as saver:
        g = build_planner_graph(WORLD, lambda: PROFILE, llm, saver, today=date(2026, 11, 30))

        out = g.invoke({"message": "milk x2, eggs and bread", "history": []}, cfg)
        assert [e["name"] for e in out["shopping_list"]] == ["milk", "eggs", "bread"]
        assert "Your list: milk ×2, eggs, bread" in out["reply"] and out.get("plan") is None

        g.invoke({"message": "plan it for Saturday, max 2 stores", "history": []}, cfg)
        waiting = pending_confirmation(g, cfg)
        assert waiting is not None
        assert [e["product_id"] for e in waiting["shopping_list"]] == [
            "milk-a2-whole-half-gal",
            "eggs-large-dozen",
            "bread-dkb-21grain",
        ]
        assert waiting["constraints"] == {"day": "Saturday", "max_stops": 2}

        out = g.invoke(Command(resume={"approved": True}), cfg)
        assert pending_confirmation(g, cfg) is None
        assert out["plan"]["status"] == "optimal" and "cheapest plan" in out["reply"]
        assert len(out["plan"]["stops"]) <= 2

        out = g.invoke({"message": "skip Walmart", "history": []}, cfg)  # edit re-plans without asking again
        assert pending_confirmation(g, cfg) is None
        assert out["constraints"]["avoid_chains"] == ["walmart"]  # unknown chain ids are ignored
        assert all(s["chain_id"] != "walmart" for s in out["plan"]["stops"])

        out = g.invoke({"message": "remove eggs", "history": []}, cfg)
        assert [e["name"] for e in out["shopping_list"]] == ["milk", "bread"]
        planned = {ln["label"] for s in out["plan"]["stops"] for ln in s["lines"]}
        assert planned == {"milk", "bread"}

    # The thread survives a restart: a new graph on the same database sees the list and plan.
    with sqlite_checkpointer(tmp_path / "p.sqlite") as saver:
        g2 = build_planner_graph(WORLD, lambda: PROFILE, Scripted([]), saver)
        snap = g2.get_state(cfg).values
        assert [e["name"] for e in snap["shopping_list"]] == ["milk", "bread"] and snap["plan"]


def test_confirmation_can_drop_items_and_unmatched_items_are_reported(tmp_path):
    llm = Scripted(
        [
            ShoppingTurn(
                intent="plan_trip",
                add_items=[
                    ItemMention(name="milk"),
                    ItemMention(name="motor oil"),
                    ItemMention(name="paneer"),
                ],
            ),
        ]
    )
    cfg = {"configurable": {"thread_id": "t"}}
    with sqlite_checkpointer(tmp_path / "p.sqlite") as saver:
        g = build_planner_graph(WORLD, lambda: PROFILE, llm, saver)
        g.invoke({"message": "plan milk, motor oil and paneer", "history": []}, cfg)
        out = g.invoke(Command(resume={"remove": ["paneer"]}), cfg)
    assert [e["name"] for e in out["shopping_list"]] == ["milk", "motor oil"]
    assert "pick up motor oil at" in out["reply"] and out["unpriced"][0]["name"] == "motor oil"
    assert {ln["label"] for s in out["plan"]["stops"] for ln in s["lines"]} == {"milk"}


def test_questions_and_empty_plans_are_answered_without_planning(tmp_path):
    llm = Scripted(
        [
            ShoppingTurn(intent="question", reply="Costco only takes Visa credit cards."),
            ShoppingTurn(intent="edit", trip=TripChanges(max_stops=9)),
        ]
    )
    cfg = {"configurable": {"thread_id": "q"}}
    with sqlite_checkpointer(tmp_path / "p.sqlite") as saver:
        g = build_planner_graph(WORLD, lambda: PROFILE, llm, saver)
        assert g.invoke({"message": "does costco take mastercard?", "history": []}, cfg)["reply"].startswith(
            "Costco"
        )
        out = g.invoke({"message": "max 9 stores", "history": []}, cfg)
    assert out["constraints"]["max_stops"] == 4  # clamped to what the planner supports
    assert out.get("plan") is None


@pytest.mark.parametrize("intent", ["show_list", "clear_list"])
def test_list_commands(tmp_path, intent):
    llm = Scripted(
        [ShoppingTurn(intent="log_items", add_items=[ItemMention(name="milk")]), ShoppingTurn(intent=intent)]
    )
    cfg = {"configurable": {"thread_id": intent}}
    with sqlite_checkpointer(tmp_path / "p.sqlite") as saver:
        g = build_planner_graph(WORLD, lambda: PROFILE, llm, saver)
        g.invoke({"message": "milk", "history": []}, cfg)
        out = g.invoke({"message": intent, "history": []}, cfg)
    assert (out["shopping_list"] == []) == (intent == "clear_list")


def _graph(tmp_path, script, thread="r"):
    from langgraph.checkpoint.memory import InMemorySaver

    graph = build_planner_graph(WORLD, lambda: PROFILE, Scripted(script), InMemorySaver())
    return graph, {"configurable": {"thread_id": thread}}


def test_conflicting_store_filters_resolve_to_newest_and_unknown_chains_flagged(tmp_path):
    g, cfg = _graph(
        tmp_path,
        [
            ShoppingTurn(
                intent="plan_trip",
                add_items=[ItemMention(name="milk")],
                trip=TripChanges(only_chains=["qfc"]),
            ),
            ShoppingTurn(intent="edit", trip=TripChanges(avoid_chains=["qfc"])),
            ShoppingTurn(intent="edit", trip=TripChanges(only_chains=["qfc", "trader_bobs"])),
        ],
    )
    g.invoke({"message": "plan milk, only QFC", "history": []}, cfg)
    out = g.invoke(Command(resume={"remove": []}), cfg)
    assert {s["chain_id"] for s in out["plan"]["stops"]} == {"qfc"}
    out = g.invoke({"message": "skip QFC", "history": []}, cfg)
    # Newest instruction wins: "skip QFC" after "only QFC" means any store except QFC, never an empty set.
    assert out["constraints"] == {"avoid_chains": ["qfc"], "day": out["plan_date"]}  # the plan pins its date
    assert out["plan"]["stops"] and all(s["chain_id"] != "qfc" for s in out["plan"]["stops"])
    out = g.invoke({"message": "only QFC and Trader Bob's", "history": []}, cfg)
    assert out["constraints"] == {
        "only_chains": ["qfc"],
        "day": out["plan_date"],
    }  # newest instruction un-skips QFC
    assert "trader_bobs" in out["reply"] and {s["chain_id"] for s in out["plan"]["stops"]} == {"qfc"}


def test_unmatched_items_survive_confirmation_and_requantities_are_kept(tmp_path):
    g, cfg = _graph(
        tmp_path,
        [
            ShoppingTurn(
                intent="log_items",
                add_items=[ItemMention(name="A2 milk", quantity=3), ItemMention(name="zzqx")],
            ),
            ShoppingTurn(intent="log_items", add_items=[ItemMention(name="a2 milk")]),  # "you forgot milk"
            ShoppingTurn(intent="plan_trip"),
            ShoppingTurn(intent="edit", remove_items=["milk"]),
            ShoppingTurn(intent="clear_list"),
        ],
        thread="u2",
    )
    g.invoke({"message": "3 A2 milk and zzqx", "history": []}, cfg)
    out = g.invoke({"message": "you forgot milk", "history": []}, cfg)
    assert [(e["name"], e["quantity"]) for e in out["shopping_list"]] == [("A2 milk", 3), ("zzqx", 1)]
    g.invoke({"message": "plan it", "history": []}, cfg)
    out = g.invoke(Command(resume={"remove": ["zzqx"]}), cfg)  # unmatched: cannot be dropped by the UI
    assert [e["name"] for e in out["shopping_list"]] == ["A2 milk", "zzqx"]
    assert "pick up zzqx at" in out["reply"]
    out = g.invoke({"message": "remove milk", "history": []}, cfg)  # fuzzy removal drops "A2 milk"
    assert [e["name"] for e in out["shopping_list"]] == ["zzqx"]
    out = g.invoke({"message": "clear", "history": []}, cfg)
    assert out["shopping_list"] == [] and out["plan"] is None


def test_unpriced_items_stay_on_the_trip_and_the_trip_lifecycle(tmp_path):
    g, cfg = _graph(
        tmp_path,
        [
            ShoppingTurn(intent="plan_trip", add_items=[ItemMention(name="tomato")]),  # nothing priceable
            ShoppingTurn(
                intent="log_items", add_items=[ItemMention(name="milk")]
            ),  # planned trip updates itself
            ShoppingTurn(intent="trip_done"),
            ShoppingTurn(intent="trip_done"),  # nothing left to complete
        ],
        thread="life",
    )
    g.invoke({"message": "plan tomato", "history": []}, cfg)
    out = g.invoke(Command(resume={"remove": []}), cfg)
    assert out["plan"] is None and out["unpriced"][0]["name"] == "tomato"
    assert "pick up tomato at" in out["reply"] and out["plan_date"]
    out = g.invoke({"message": "add milk", "history": []}, cfg)
    assert pending_confirmation(g, cfg) is None and out["plan"]["status"] == "optimal"
    stop = out["plan"]["stops"][0]["store_name"]
    assert out["unpriced"] == [
        {"name": "tomato", "store_id": out["plan"]["stops"][0]["store_id"], "store_name": stop}
    ]
    out = g.invoke({"message": "done shopping", "history": []}, cfg)
    assert out["shopping_list"] == [] and out["plan"] is None and out["unpriced"] == []
    [trip] = out["past_trips"]
    assert trip["items"] == ["tomato", "milk"] and trip["stores"] == [stop] and trip["net_cost"] > 0
    out = g.invoke({"message": "done", "history": []}, cfg)
    assert "no planned trip" in out["reply"] and len(out["past_trips"]) == 1


def test_next_weekday_accepts_iso_dates():
    assert next_weekday("2026-12-04", date(2026, 12, 10)) == date(2026, 12, 4)


def test_waiting_for_confirmation_has_a_reply(tmp_path):
    llm = Scripted([ShoppingTurn(intent="plan_trip", add_items=[ItemMention(name="milk")])])
    g = build_planner_graph(WORLD, lambda: PROFILE, llm, InMemorySaver(), today=date(2026, 11, 30))
    cfg = {"configurable": {"thread_id": "t"}}
    out = g.invoke({"message": "plan milk", "history": []}, cfg)
    assert pending_confirmation(g, cfg) is not None
    assert "Confirm to plan it" in out["reply"]


def test_unsummarized_window_accounts_for_the_transcript_limit():
    from cartroute.memory.compaction import unsummarized

    full = [("user", f"m{i}") for i in range(600)]
    window = full[-500:]  # what messages(limit=500) returns
    # 550 messages were already summarised (absolute count); only the last 50 are new
    assert unsummarized(window, total=600, summarized_count=550) == full[550:]
    assert unsummarized(window, total=600, summarized_count=50) == window  # older than the window
    assert unsummarized(full[:10], total=10, summarized_count=4) == full[4:10]


def test_account_store_counts_messages(tmp_path):
    from cartroute.accounts.store import AccountStore

    acc = AccountStore(tmp_path / "a.sqlite", hash_iterations=1000)
    u = acc.register("counter", "long-password-1")
    for i in range(3):
        acc.append_message(u.user_id, "user", f"m{i}", thread="planner")
    assert acc.message_count(u.user_id, thread="planner") == 3
    assert acc.message_count(u.user_id, thread="onboarding") == 0
