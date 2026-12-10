"""Scheduler jobs, offline. Prices are SYNTHETIC test values; store names come from recorded OSM data."""

from __future__ import annotations

from datetime import date, timedelta

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from cartroute.accounts.store import AccountStore
from cartroute.agents.market import build_view, group_brands
from cartroute.agents.offers import ResearchResult, RuleProposal, research_from_json, research_to_json
from cartroute.agents.shopping import ItemMention, ShoppingTurn, build_planner_graph
from cartroute.data.world import DEFAULT_CHAINS, load_chains, load_world
from cartroute.domain.models import Card, CardBenefit, CardNetwork, RewardRule
from cartroute.scheduler import change_note, refresh_cards, refresh_trips
from conftest import DEMO_WORLD
from test_market import HOME, found_stores

CHAINS = load_chains(DEFAULT_CHAINS)
URL = "https://store.example/x"


def market_with(price: float):
    brands = group_brands(found_stores(), CHAINS, HOME, max_brands=6)
    scans = [
        {
            "brand_key": "safeway",
            "prices": [
                {
                    "item": "milk",
                    "product_name": "Milk",
                    "price": price,
                    "per": "each",
                    "source_kind": "store_website",
                    "source_url": URL,
                }
            ],
        }
    ]
    return lambda items, home, radius: build_view(brands, scans, items)


class Scripted:
    def __init__(self, turns):
        self.turns = list(turns)

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages):
        return self.turns.pop(0)


def test_trip_refresh_replans_with_fresh_prices_and_posts_what_changed(tmp_path):
    accounts = AccountStore(tmp_path / "a.sqlite", hash_iterations=1000)
    user = accounts.register("shopper", "long-password-1")
    accounts.save_profile(user.model_copy(update={"home_lat": HOME[0], "home_lon": HOME[1]}))
    profile = accounts.get_profile(user.user_id)
    saver, world, today = InMemorySaver(), load_world(DEMO_WORLD), date(2026, 12, 1)
    prices = {"now": 4.0}

    def graph_for(uid, turns=()):
        return build_planner_graph(
            world,
            lambda: profile,
            Scripted(turns),
            saver,
            today,
            market=lambda items, home, radius: market_with(prices["now"])(items, home, radius),
        )

    cfg = {"configurable": {"thread_id": f"{user.user_id}:planner"}}
    g = graph_for(user.user_id, [ShoppingTurn(intent="plan_trip", add_items=[ItemMention(name="milk")])])
    g.invoke({"message": "plan milk today", "history": []}, cfg)
    g.invoke(Command(resume={"remove": []}), cfg)
    assert g.get_state(cfg).values["plan"]["net_cost"] == 4.0

    prices["now"] = 3.5  # tomorrow morning the price dropped
    report = refresh_trips(accounts, graph_for, today)
    assert report.trips_refreshed == [user.user_id] and not report.errors
    after = g.get_state(cfg).values
    assert after["plan"]["net_cost"] == 3.5 and after["force_replan"] is False
    last = accounts.messages(user.user_id, thread="planner")[-1][1]
    assert "Total $4.00 → $3.50" in last
    assert refresh_trips(accounts, graph_for, today + timedelta(days=5)).trips_refreshed == []  # trip is past


def test_card_refresh_parks_results_for_review_and_round_trips(tmp_path):
    accounts = AccountStore(tmp_path / "a.sqlite", hash_iterations=1000)
    user = accounts.register("cardholder", "long-password-1")
    card = Card(card_id="prime-visa", name="Prime Visa", network=CardNetwork.VISA)
    accounts.save_profile(accounts.get_profile(user.user_id).model_copy(update={"cards": (card,)}))
    rule = RewardRule(
        rule_id="r", card_id="prime-visa", points_per_dollar=5, chain_id="whole_foods", source=URL
    )
    result = ResearchResult(
        card_id="prime-visa",
        proposals=[RuleProposal(rule, "5% at WFM")],
        benefits=[CardBenefit(card_id="prime-visa", title="WFM", rate="5%", source=URL)],
        network=CardNetwork.VISA,
        citations=[URL],
    )
    report = refresh_cards(accounts, lambda cards: {c.card_id: result for c in cards})
    assert report.cards_researched == 1
    [waiting] = accounts.take_pending_research(user.user_id)
    back = research_from_json(waiting)
    assert (
        back.proposals[0].rule == rule
        and back.benefits == result.benefits
        and back.network is CardNetwork.VISA
    )
    assert accounts.take_pending_research(user.user_id) == []  # taken once
    assert research_to_json(back) == waiting


def test_failures_are_isolated_per_user(tmp_path):
    accounts = AccountStore(tmp_path / "a.sqlite", hash_iterations=1000)
    accounts.register("one", "long-password-1")

    def boom(uid):
        raise RuntimeError("planner down")

    assert refresh_trips(accounts, boom).errors[0].startswith("trip ")
    note = change_note(
        {"plan": {"net_cost": 10, "stops": [{"store_name": "QFC"}]}},
        {"plan": {"net_cost": 10, "stops": [{"store_name": "Safeway"}]}},
    )
    assert "unchanged" in note and "QFC ⇒ Safeway" in note


def _planner_setup(tmp_path):
    accounts = AccountStore(tmp_path / "a.sqlite", hash_iterations=1000)
    user = accounts.register("shopper", "long-password-1")
    accounts.save_profile(user.model_copy(update={"home_lat": HOME[0], "home_lon": HOME[1]}))
    return accounts, user.user_id, accounts.get_profile(user.user_id)


def test_failed_scheduled_replan_does_not_leave_force_replan_stuck(tmp_path):
    accounts, uid, profile = _planner_setup(tmp_path)
    saver, world = InMemorySaver(), load_world(DEMO_WORLD)
    mode = {"fail": False}

    def market(items, home, radius):
        if mode["fail"]:
            raise RuntimeError("OSM down")
        return market_with(4.0)(items, home, radius)

    def graph_for(uid_, turns=(), today=date(2026, 12, 3)):
        return build_planner_graph(world, lambda: profile, Scripted(turns), saver, today, market=market)

    cfg = {"configurable": {"thread_id": f"{uid}:planner"}}
    g = graph_for(uid, [ShoppingTurn(intent="plan_trip", add_items=[ItemMention(name="milk")])])
    g.invoke({"message": "plan milk", "history": []}, cfg)
    g.invoke(Command(resume={"remove": []}), cfg)
    mode["fail"] = True
    report = refresh_trips(accounts, graph_for, date(2026, 12, 3))
    assert report.errors and not report.trips_refreshed
    assert not g.get_state(cfg).values.get("force_replan")
    mode["fail"] = False
    g2 = graph_for(uid, [ShoppingTurn(intent="log_items", add_items=[ItemMention(name="eggs")])])
    out = g2.invoke({"message": "add eggs", "history": []}, cfg)
    assert [e["name"] for e in out["shopping_list"]] == ["milk", "eggs"]  # the chat turn was understood


def test_early_return_in_plan_clears_force_replan(tmp_path):
    from cartroute.agents.shopping import scheduled_replan_input

    _, uid, profile = _planner_setup(tmp_path)
    saver, world = InMemorySaver(), load_world(DEMO_WORLD)
    g = build_planner_graph(
        world, lambda: profile, Scripted([]), saver, date(2026, 12, 3), market=market_with(4)
    )
    cfg = {"configurable": {"thread_id": "t"}}
    out = g.invoke(scheduled_replan_input(), cfg)  # empty list: plan() returns early
    assert out["force_replan"] is False


def test_relative_day_is_pinned_so_scheduled_replans_do_not_drift(tmp_path):
    from cartroute.agents.shopping import TripChanges, scheduled_replan_input

    _, uid, profile = _planner_setup(tmp_path)
    saver, world = InMemorySaver(), load_world(DEMO_WORLD)

    def g(turns=(), today=date(2026, 12, 3)):
        return build_planner_graph(
            world, lambda: profile, Scripted(turns), saver, today, market=market_with(4)
        )

    cfg = {"configurable": {"thread_id": "t"}}
    turn = ShoppingTurn(
        intent="plan_trip", add_items=[ItemMention(name="milk")], trip=TripChanges(day="tomorrow")
    )
    x = g([turn])
    x.invoke({"message": "plan milk tomorrow", "history": []}, cfg)
    x.invoke(Command(resume={"remove": []}), cfg)
    assert x.get_state(cfg).values["plan_date"] == "2026-12-04"
    assert x.get_state(cfg).values["constraints"]["day"] == "2026-12-04"
    y = g(today=date(2026, 12, 4))
    y.invoke(scheduled_replan_input(), cfg)
    assert y.get_state(cfg).values["plan_date"] == "2026-12-04"  # not Dec 5


def test_delivery_app_prices_are_flagged_in_the_reply_and_every_line_shows_its_source(tmp_path):
    from cartroute.agents.shopping import source_label
    from cartroute.domain.models import Plan

    _, uid, profile = _planner_setup(tmp_path)
    brands = group_brands(found_stores(), CHAINS, HOME, max_brands=6)
    row = {"item": "milk", "product_name": "Milk", "price": 4.0, "per": "each", "source_url": URL}
    scans = [{"brand_key": "safeway", "prices": [{**row, "source_kind": "delivery_app"}]}]
    market = lambda items, home, radius: build_view(brands, scans, items)  # noqa: E731
    turn = ShoppingTurn(intent="plan_trip", add_items=[ItemMention(name="milk")])
    g = build_planner_graph(
        load_world(DEMO_WORLD), lambda: profile, Scripted([turn]), InMemorySaver(), market=market
    )
    cfg = {"configurable": {"thread_id": "t"}}
    g.invoke({"message": "plan milk", "history": []}, cfg)
    out = g.invoke(Command(resume={"remove": []}), cfg)
    assert "delivery app" in out["reply"] and "may differ in store" in out["reply"]
    plan = Plan.model_validate(out["plan"])
    [line] = [ln for s in plan.stops for ln in s.lines]
    assert source_label(line, out["plan_products"]) == "delivery app"
    stale = {line.product_id: "Milk (each) · stale"}
    assert source_label(line, stale) == "stale"
    kroger = line.model_copy(update={"price_source": "kroger_api"})
    assert source_label(kroger, {}) == "Kroger API"


def test_build_market_service_wires_kroger_when_configured(tmp_path):
    from cartroute.agents.market import build_market_service
    from cartroute.config import Settings

    on = build_market_service(
        Settings(state_dir=tmp_path, kroger_client_id="id", kroger_client_secret="s"), CHAINS
    )
    off = build_market_service(Settings(state_dir=tmp_path), list(CHAINS.values()))
    assert on.kroger_factory is not None and off.kroger_factory is None
    assert off.cache is not None and set(off.chains) == set(CHAINS)


def test_scheduler_prices_like_the_ui_with_hints_and_receipt_prices(tmp_path, monkeypatch):
    import argparse

    from langgraph.store.memory import InMemoryStore

    from cartroute import cli_ops
    from cartroute.agents import market as mk
    from cartroute.agents import shopping
    from cartroute.config import Settings
    from cartroute.memory.history import remember_explicit

    accounts, uid, _ = _planner_setup(tmp_path)
    store = InMemoryStore()
    remember_explicit(store, uid, "paneer", "Amul paneer", "chat")
    seen = {}

    class FakeService:
        def view(self, home, radius, items, area, hints=None, receipt_prices=(), preferred=()):
            seen.update(items=items, hints=hints, receipts=receipt_prices, area=area)
            return "view"

    class FakeHistory:
        def receipts(self, user_id):
            return []

        def recent_prices(self, user_id, items):
            return [{"item": "paneer", "user": user_id}]

    graphs = {}

    def fake_build(world, profile_loader, llm, saver, today=None, market=None, store=None):
        graphs["market"] = market
        return object()

    monkeypatch.setattr(cli_ops, "load_settings", lambda: Settings(state_dir=tmp_path))
    monkeypatch.setattr(cli_ops, "_accounts", lambda: accounts)
    monkeypatch.setattr(cli_ops, "_store", lambda: store)
    monkeypatch.setattr(cli_ops, "_history", lambda: FakeHistory())
    monkeypatch.setattr(mk, "build_market_service", lambda settings, chains, **kw: FakeService())
    monkeypatch.setattr(shopping, "build_planner_graph", fake_build)
    monkeypatch.setattr(
        "cartroute.scheduler.run_once", lambda acc, graph_for, research, monitor=None: graph_for(uid)
    )
    assert cli_ops.cmd_scheduler(argparse.Namespace(once=True, hour=6)) == 0
    assert graphs["market"](["paneer"], HOME, 5) == "view"
    assert seen["hints"] == {"paneer": {"preference": "Amul paneer", "kind": "explicit"}}
    assert seen["receipts"] == [{"item": "paneer", "user": uid}]


def test_pending_research_stays_until_saved_or_dismissed(tmp_path):
    accounts, uid, _ = _planner_setup(tmp_path)
    accounts.put_pending_research(uid, "c1", '{"card_id": "c1"}')
    accounts.put_pending_research(uid, "c2", '{"card_id": "c2"}')
    assert accounts.peek_pending_research(uid) == {"c1": '{"card_id": "c1"}', "c2": '{"card_id": "c2"}'}
    assert len(accounts.peek_pending_research(uid)) == 2  # looking doesn't remove it
    accounts.drop_pending_research(uid, ["c1"])  # saved or dismissed
    assert list(accounts.peek_pending_research(uid)) == ["c2"]
