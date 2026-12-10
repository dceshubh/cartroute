"""Web app pages, offline, through Streamlit's AppTest. No API keys: AI is off and prices are demo-only.

Planner state is seeded with the real planner graph and a scripted fake LLM (as in test_shopping_planner).
Demo world data is SYNTHETIC.
"""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest
import streamlit as st
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from streamlit.testing.v1 import AppTest

from cartroute.accounts.store import AccountStore
from cartroute.agents.shopping import ItemMention, ShoppingTurn, TripChanges, build_planner_graph
from cartroute.data.world import load_world
from conftest import DEMO_WORLD, REPO
from test_shopping_planner import Scripted

APP = str(REPO / "src" / "cartroute" / "ui" / "app.py")
WORLD = load_world(DEMO_WORLD)
PASSWORD = "long-password-1"


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    """A fresh state dir, no keys (an empty value also stops .env from filling it in)."""
    d = tmp_path / "state"
    for name in ("OPENAI_API_KEY", "LANGSMITH_API_KEY", "KROGER_CLIENT_ID", "KROGER_CLIENT_SECRET"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("CARTROUTE_LLM_PROVIDER", "fake")
    monkeypatch.setenv("CARTROUTE_STATE_DIR", str(d))
    st.cache_resource.clear()  # the app caches its stores per process; each test gets its own dir
    yield d
    st.cache_resource.clear()


def new_app() -> AppTest:
    return AppTest.from_file(APP, default_timeout=60)


def store(state_dir) -> AccountStore:
    return AccountStore(state_dir / "accounts.sqlite")


def signed_in(state_dir, username: str = "asha") -> tuple[AppTest, str]:
    profile = store(state_dir).register(username, PASSWORD, display_name="Asha Rao")
    at = new_app()
    at.session_state["user_id"] = profile.user_id
    return at.run(), profile.user_id


def button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


def markdown(at: AppTest) -> str:
    return "\n".join(m.value for m in at.markdown)


def ok(at: AppTest) -> AppTest:
    assert not at.exception, [e.value for e in at.exception]
    return at


def go(at: AppTest, label: str) -> AppTest:
    """Navigate with Home's buttons (st.switch_page); AppTest can't click the sidebar's st.page_link."""
    return ok(button(at, label).click().run())


# --- sign in ---------------------------------------------------------------------------------------------


def test_sign_in_page_renders(state_dir):
    at = ok(new_app().run())
    assert [t.label for t in at.tabs] == ["Sign in", "Create account"]
    assert "CartRoute" in markdown(at) and "user_id" not in at.session_state


def test_registration_creates_account_and_signs_in(state_dir):
    at = ok(new_app().run())
    at.text_input(key="reg_name").input("Asha Rao")
    at.text_input(key="reg_user").input("asha")
    at.text_input(key="reg_pw").input(PASSWORD)
    ok(button(at, "Create account").click().run())
    uid = at.session_state["user_id"]
    assert store(state_dir).get_profile(uid).display_name == "Asha Rao"
    assert "Hi Asha" in markdown(at)  # landed on Home


def test_registration_error_is_shown(state_dir):
    at = ok(new_app().run())
    at.text_input(key="reg_user").input("asha")
    at.text_input(key="reg_pw").input("short")
    ok(button(at, "Create account").click().run())
    assert at.error and "user_id" not in at.session_state


def test_sign_in_with_wrong_password_shows_error_and_right_one_signs_in(state_dir):
    store(state_dir).register("asha", PASSWORD, display_name="Asha")
    at = ok(new_app().run())
    at.text_input(key="signin_user").input("asha")
    at.text_input(key="signin_pw").input("wrong-password")
    ok(button(at, "Sign in").click().run())
    assert [e.value for e in at.error] == ["Username or password is incorrect."]
    assert "user_id" not in at.session_state
    at.text_input(key="signin_pw").input(PASSWORD)
    ok(button(at, "Sign in").click().run())
    assert at.session_state["user_id"] and not at.error


def test_sign_out_returns_to_sign_in(state_dir):
    at, _ = signed_in(state_dir)
    ok(button(at, "Sign out").click().run())
    assert "user_id" not in at.session_state and [t.label for t in at.tabs] == ["Sign in", "Create account"]


# --- every page renders --------------------------------------------------------------------------------


def test_home_renders_with_ai_off(state_dir):
    at, _ = signed_in(state_dir)
    ok(at)
    text = markdown(at)
    assert "Hi Asha" in text and "Get set up" in text
    assert any("AI off (no API key)" in c.value for c in at.sidebar.caption)


@pytest.mark.parametrize(
    ("nav", "marker"),
    [
        ("Talk to the Assistant", "Tell me about how you shop"),
        ("Shop and plan a trip", "What do you need?"),
        ("See cards and offers", "Everything CartRoute uses to plan your trips."),
    ],
)
def test_each_page_renders(state_dir, nav, marker):
    at, _ = signed_in(state_dir)
    go(at, nav)
    assert marker in markdown(at)


def test_profile_renders_every_tab(state_dir):
    at, _ = signed_in(state_dir)
    go(at, "See cards and offers")
    assert [t.label for t in at.tabs] == [
        "Cards & offers",
        "Memberships & discounts",
        "Home & trips",
        "Purchases & preferences",
        "Manage data",
    ]
    text = markdown(at)
    for section in ("Memberships", "Store discounts", "Home", "Trip preferences", "What I remember"):
        assert f'<div class="cr-section">{section}</div>' in text
    assert "Start over…" in [b.label for b in at.button]


# --- My profile edits persist ----------------------------------------------------------------------------


def test_profile_add_card_manually_persists(state_dir):
    at, uid = signed_in(state_dir)
    go(at, "See cards and offers")
    next(t for t in at.text_input if t.label == "Card name").input("Costco Anywhere Visa")
    next(s for s in at.selectbox if s.label == "Network").select("visa")
    ok(button(at, "Add card").click().run())
    cards = store(state_dir).get_profile(uid).cards
    assert [(c.name, c.network.value) for c in cards] == [("Costco Anywhere Visa", "visa")]
    assert "Costco Anywhere Visa" in markdown(at)  # the page shows it after the rerun


def test_profile_add_discount_persists(state_dir):
    at, uid = signed_in(state_dir)
    go(at, "See cards and offers")
    next(s for s in at.selectbox if s.label == "Store").select("whole_foods")
    next(n for n in at.number_input if n.label == "Percent off").set_value(20.0)
    next(t for t in at.text_input if t.label == "Reason").input("employee discount")
    ok(button(at, "Add discount").click().run())
    perks = store(state_dir).get_profile(uid).perks
    assert [(p.chain_id, p.percent_off) for p in perks] == [("whole_foods", 20.0)]
    assert "20% off at Whole Foods Market" in markdown(at)


def test_profile_set_memberships_persists(state_dir):
    at, uid = signed_in(state_dir)
    go(at, "See cards and offers")
    next(m for m in at.multiselect if m.label == "Memberships you hold").set_value(["prime", "costco"])
    ok(button(at, "Save memberships").click().run())
    assert store(state_dir).get_profile(uid).memberships == ("costco", "prime")


def test_profile_clear_section_through_the_dialog_persists(state_dir):
    acc = store(state_dir)
    at, uid = signed_in(state_dir)
    acc.save_profile(acc.get_profile(uid).model_copy(update={"memberships": ("costco", "prime")}))
    go(at, "See cards and offers")
    ok(button(at, "Clear memberships").click().run())  # opens the st.dialog
    assert "This removes your **memberships**" in markdown(at) and "Clear" in [b.label for b in at.button]
    # AppTest limitation: a click inside a dialog reruns the whole script (a real browser reruns only the
    # dialog's fragment), and "Clear memberships" is no longer pressed, so the dialog and its button vanish.
    # Drive the dialog helper directly: a tiny script that keeps it open on every run.
    assert acc.get_profile(uid).memberships == ("costco", "prime")
    dlg = AppTest.from_function(_clear_memberships_dialog, default_timeout=60)
    dlg.session_state["user_id"] = uid
    ok(dlg.run())
    ok(button(dlg, "Clear").click().run())
    after = acc.get_profile(uid)
    assert after.memberships == () and after.events[-1].action == "clear_memberships"


def _clear_memberships_dialog() -> None:
    from cartroute.ui.state import current_profile
    from cartroute.ui.views.profile import confirm_clear

    confirm_clear(current_profile(), "memberships")


# --- Shop ------------------------------------------------------------------------------------------------


def seed_trip(state_dir, uid: str) -> None:
    """Plan milk, eggs and bread for Saturday with the real planner graph and a scripted fake LLM."""
    llm = Scripted(
        [
            ShoppingTurn(
                intent="plan_trip",
                add_items=[ItemMention(name="milk"), ItemMention(name="eggs"), ItemMention(name="bread")],
                trip=TripChanges(day="Saturday", max_stops=2),
            )
        ]
    )
    profile = store(state_dir).get_profile(uid)
    profile = profile.model_copy(
        update={"home_lat": WORLD.profile.home_lat, "home_lon": WORLD.profile.home_lon}
    )
    store(state_dir).save_profile(profile)
    cfg = {"configurable": {"thread_id": f"{uid}:planner"}}
    state_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(state_dir / "planner.sqlite"), check_same_thread=False)
    try:
        g = build_planner_graph(WORLD, lambda: profile, llm, SqliteSaver(conn), today=date(2026, 11, 30))
        g.invoke({"message": "plan milk, eggs, bread for Saturday", "history": []}, cfg)
        out = g.invoke(Command(resume={"approved": True}), cfg)
        assert out["plan"]["status"] == "optimal"
    finally:
        conn.close()


def planner_values(state_dir, uid: str) -> dict:
    conn = sqlite3.connect(str(state_dir / "planner.sqlite"), check_same_thread=False)
    try:
        g = build_planner_graph(WORLD, lambda: None, Scripted([]), SqliteSaver(conn))
        return g.get_state({"configurable": {"thread_id": f"{uid}:planner"}}).values
    finally:
        conn.close()


def test_shop_empty_list_shows_demo_banner_and_disabled_chat(state_dir):
    at, _ = signed_in(state_dir)
    go(at, "Shop and plan a trip")
    text = markdown(at)
    assert "Demo mode: prices come from a small synthetic catalog." in text
    assert "Live prices:" not in text
    assert "Your list · 0 items" in text
    assert at.toggle[0].disabled and at.chat_input[0].disabled
    assert "The AI assistant is off" in text


def test_shop_renders_seeded_list_trip_and_source_column(state_dir):
    at, uid = signed_in(state_dir)
    seed_trip(state_dir, uid)
    go(at, "Shop and plan a trip")
    text = markdown(at)
    assert "Your list · 3 items" in text and "Planned trip" in text
    assert "Saturday, Dec 5" in text  # the trip's date as the section title
    tables = [df.value for df in at.dataframe]
    assert tables and all("Source" in t.columns for t in tables)
    planned = {item for t in tables for item in t["Item"]}
    assert planned == {"milk", "eggs", "bread"}
    assert all(src for t in tables for src in t["Source"])
    stats = [m.value for m in at.markdown if 'class="cr-stat"' in m.value]
    assert any("You pay" in s for s in stats)


def test_home_shows_seeded_trip_banner(state_dir):
    at, uid = signed_in(state_dir)
    seed_trip(state_dir, uid)
    at = new_app()
    at.session_state["user_id"] = uid
    ok(at.run())
    assert "Trip planned for 2026-12-05" in markdown(at)


def test_shop_mark_done_archives_the_trip(state_dir):
    at, uid = signed_in(state_dir)
    seed_trip(state_dir, uid)
    go(at, "Shop and plan a trip")
    ok(button(at, "Mark done").click().run())
    values = planner_values(state_dir, uid)
    assert values["plan"] is None and values["shopping_list"] == []
    (trip,) = values["past_trips"]
    assert trip["date"] == "2026-12-05" and set(trip["items"]) == {"milk", "eggs", "bread"}
    assert values["constraints"] == {"max_stops": 2}  # store limits kept, the day dropped
    msgs = store(state_dir).messages(uid, thread="planner")
    assert msgs[-1] == ("assistant", "Trip marked as done. Ready for a new list.")
    text = markdown(at)
    assert "Planned trip" not in text and "Your list · 0 items" in text
    assert any(e.label.startswith("Past trips (1)") for e in at.expander)


def _monitoring_app():
    from cartroute.ui.views import monitoring

    monitoring.page()


def test_monitoring_page_shows_metrics_alarms_and_runs(state_dir):
    from cartroute.monitoring import monitor_for

    mon = monitor_for(state_dir)
    for i in range(6):
        with pytest.raises(RuntimeError), mon.run("planner.turn", f"u{i}"):
            raise RuntimeError("search down")
    with mon.run("planner.turn", "asha") as run:
        run.observe({"reply": "Hi!"})
    profile = store(state_dir).register("mona", PASSWORD, display_name="Mona")
    at = AppTest.from_function(_monitoring_app, default_timeout=60)
    at.session_state["user_id"] = profile.user_id
    ok(at.run())
    text = markdown(at)
    assert "How the agent is doing" in text and "ALARM error_rate_high" in text
    assert "Runs" in text and "86%" in text  # 6 of 7 runs failed
    assert len(at.dataframe) >= 2  # online evals + recent runs
