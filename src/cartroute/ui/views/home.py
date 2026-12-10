"""Home: where you are in setup, what's on your list, and quick ways to continue."""

from __future__ import annotations

import streamlit as st

from cartroute.accounts.explain import explain_card
from cartroute.agents.offers import stale_cards
from cartroute.ui import theme
from cartroute.ui.state import chains, pages, planner_saver, planner_thread, require_profile


def page() -> None:
    profile = require_profile()
    first = profile.display_name.split()[0] if profile.display_name else "there"
    theme.hero(
        f"Hi {first}",
        "Tell me what you need. I'll find the cheapest stores, the best card for each, and "
        "the order to visit them.",
    )
    state = planner_saver().get_tuple(planner_thread(profile.user_id))
    values = state.checkpoint.get("channel_values", {}) if state else {}
    items = values.get("shopping_list", []) or []
    used = sum(len(explain_card(profile, c, chains()).used) for c in profile.cards)
    stale = stale_cards(profile)
    theme.stats_row(
        [
            theme.stat("Cards", str(len(profile.cards)), hint=f"{used} rate(s) in use"),
            theme.stat(
                "Discounts", str(len(profile.perks)), hint=", ".join(profile.memberships) or "no memberships"
            ),
            theme.stat("On your list", str(len(items)), hint="items"),
            theme.stat(
                "Rates",
                "fresh" if profile.cards and not stale else "check",
                good=bool(profile.cards and not stale),
                hint=f"{len(stale)} card(s) need a refresh" if stale else "all checked this week",
            ),
        ]
    )
    plan = values.get("plan") or {}
    if plan.get("stops") or values.get("unpriced"):
        when = values.get("plan_date") or "soon"
        stops = " → ".join(x["store_name"] for x in plan.get("stops", []))
        cost = f" · you pay ${plan['net_cost']:.2f}" if plan.get("net_cost") is not None else ""
        theme.banner(
            f"Trip planned for {when}: {stops or 'see Shop'}{cost}. Open Shop to change it or mark it done."
        )
    left, right = st.columns([1.2, 1], gap="large")
    with left, theme.panel():
        theme.section("Get set up")
        theme.html(
            theme.checklist(
                [
                    ("Add your cards", bool(profile.cards)),
                    ("Check card rates and current offers", bool(profile.cards) and not stale),
                    ("Add memberships and store discounts", bool(profile.memberships or profile.perks)),
                    ("Set your home location", profile.has_home),
                    ("Add groceries and plan a trip", bool(values.get("plan"))),
                ]
            )
        )
    with right, theme.panel():
        theme.section("Continue")
        if st.button("Talk to the Assistant", icon=":material/forum:", width="stretch"):
            st.switch_page(pages()["assistant"])
        if st.button(
            "Shop and plan a trip", icon=":material/shopping_cart:", type="primary", width="stretch"
        ):
            st.switch_page(pages()["shop"])
        if st.button("See cards and offers", icon=":material/credit_card:", width="stretch"):
            st.switch_page(pages()["profile"])
        if items:
            st.caption("On your list: " + ", ".join(e["name"] for e in items[:12]))
