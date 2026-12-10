"""My profile: cards and their offers (used / on hold / ignored), memberships, discounts, trips, data

controls."""

from __future__ import annotations

from datetime import date

import streamlit as st

from cartroute.accounts.explain import explain_card
from cartroute.accounts.maintenance import (
    SECTION_LABELS,
    Section,
    clear_section,
    merge_duplicate_cards,
    start_over,
)
from cartroute.accounts.profile import UserProfile
from cartroute.agents.offers import STALE_AFTER_DAYS, stale_cards
from cartroute.agents.onboarding import KNOWN_MEMBERSHIPS, Proposal, apply_proposals, slug
from cartroute.config import load_settings
from cartroute.gateways.backends import geocoder
from cartroute.memory.history import preferences
from cartroute.ui import theme
from cartroute.ui.research import review_research, run_research
from cartroute.ui.state import (
    NETWORKS,
    accounts,
    ai_on,
    chain_name,
    chains,
    flash,
    history,
    memory_store,
    planner_saver,
    planner_thread,
    require_profile,
    save,
)


def checked_label(day: date | None) -> tuple[str, bool]:
    if day is None:
        return "rates not checked yet", True
    age = (date.today() - day).days
    text = "checked today" if age == 0 else f"checked {age} day{'s' if age != 1 else ''} ago"
    return text, age > STALE_AFTER_DAYS


def page() -> None:
    profile = require_profile()
    theme.page_header("My profile", profile.display_name, "Everything CartRoute uses to plan your trips.")
    cards_tab, mem_tab, trips_tab, buys_tab, data_tab = st.tabs(
        [
            "Cards & offers",
            "Memberships & discounts",
            "Home & trips",
            "Purchases & preferences",
            "Manage data",
        ]
    )
    with cards_tab:
        cards_section(profile)
    with mem_tab:
        memberships_section(profile)
    with trips_tab:
        trips_section(profile)
    with buys_tab:
        purchases_section(profile)
    with data_tab:
        manage_data(profile)


# --- cards ---------------------------------------------------------------------------------------------


def cards_section(profile: UserProfile) -> None:
    stale = stale_cards(profile)
    top, btn = st.columns([3, 1])
    with top:
        if not profile.cards:
            theme.banner("No cards yet. Tell the Assistant which cards you use, or add one below.", "amber")
        elif stale:
            theme.banner(
                f"Rates for {', '.join(c.name for c in stale)} were last checked over "
                f"{STALE_AFTER_DAYS} days ago "
                "or never. Card offers rotate, so refresh them before you plan.",
                "amber",
            )
        else:
            theme.banner(f"All card rates were checked in the last {STALE_AFTER_DAYS} days.")
    if btn.button(
        "Refresh all rates",
        icon=":material/refresh:",
        disabled=not (ai_on() and profile.cards),
        width="stretch",
        help="Re-checks every card's rates and current offers on the issuers' sites",
    ):
        run_research(list(profile.cards))
        st.rerun()
    review_research(profile, "profile")
    theme.html(
        '<div class="cr-muted" style="margin:2px 0 10px">'
        '<span class="cr-chip">● used when planning</span><span class="cr-chip amber">● on hold for '
        "you</span>"
        '<span class="cr-chip grey">● ignored for grocery trips</span></div>'
    )
    cols = st.columns(2, gap="medium")
    for i, card in enumerate(profile.cards):
        ex = explain_card(profile, card, chains())
        with cols[i % 2], theme.panel():
            text, is_stale = checked_label(card.rates_checked_on)
            theme.html(
                theme.credit_card(
                    card.name,
                    card.network.value,
                    [
                        ("used", str(len(ex.used))),
                        ("on hold", str(len(ex.on_hold))),
                        ("ignored", str(len(ex.ignored))),
                    ],
                    text,
                    is_stale,
                )
            )
            rows = [(o.title, o.detail, "used", o.source, o.offer) for o in ex.used]
            rows += [(o.title, o.detail, "hold", o.source, o.offer) for o in ex.on_hold]
            if rows:
                theme.html(theme.offer_list(rows))
            else:
                st.caption(
                    "No grocery rates saved yet. Refresh rates, or tell the Assistant what this card earns."
                )
            if ex.ignored:
                with st.expander(f"{len(ex.ignored)} other feature(s) not used for grocery trips"):
                    theme.html(
                        theme.offer_list(
                            [(o.title, o.detail, "ignored", o.source, o.offer) for o in ex.ignored]
                        )
                    )
            a, b = st.columns(2)
            if a.button(
                "Refresh",
                key=f"refresh_{card.card_id}",
                icon=":material/refresh:",
                disabled=not ai_on(),
                width="stretch",
            ):
                run_research([card])
                st.rerun()
            if b.button("Remove", key=f"rm_card_{card.card_id}", icon=":material/delete:", width="stretch"):
                confirm_remove_card(profile, card.card_id, card.name)
    with st.expander("Add a card manually"), st.form("add_card", border=False):
        c1, c2 = st.columns(2)
        name = c1.text_input("Card name")
        network = c2.selectbox("Network", NETWORKS)
        if st.form_submit_button("Add card", type="primary") and name.strip():
            prop = Proposal(
                kind="add_card",
                summary=f"Add card: {name.strip()}",
                payload={
                    "card_id": slug(name),
                    "name": name.strip(),
                    "network": network,
                    "card_type": "credit",
                },
            )
            save(apply_proposals(profile, [prop], "profile page"))
            st.rerun()


@st.dialog("Remove card?")
def confirm_remove_card(profile: UserProfile, card_id: str, name: str) -> None:
    st.write(f"Remove **{name}** and all its saved rates and offers?")
    if st.button("Remove", type="primary"):
        save(
            profile.with_event(
                "remove_card",
                f"Removed {name}",
                "profile page",
                cards=tuple(c for c in profile.cards if c.card_id != card_id),
                reward_rules=tuple(r for r in profile.reward_rules if r.card_id != card_id),
                card_benefits=tuple(b for b in profile.card_benefits if b.card_id != card_id),
            )
        )
        st.rerun()


# --- memberships & discounts -----------------------------------------------------------------------------


def memberships_section(profile: UserProfile) -> None:
    left, right = st.columns(2, gap="large")
    with left, theme.panel():
        theme.section("Memberships")
        with st.form("mems", border=False):
            mems = st.multiselect(
                "Memberships you hold",
                list(KNOWN_MEMBERSHIPS),
                default=list(profile.memberships),
                format_func=KNOWN_MEMBERSHIPS.get,
            )
            if st.form_submit_button("Save memberships", type="primary"):
                save(
                    profile.with_event(
                        "set_memberships",
                        "Updated memberships",
                        "profile page",
                        memberships=tuple(sorted(mems)),
                    )
                )
                st.rerun()
    with right, theme.panel():
        theme.section("Store discounts")
        if not profile.perks:
            st.caption("None yet, e.g. an employee discount.")
        for p in profile.perks:
            c1, c2 = st.columns([4, 1])
            c1.markdown(f"**{p.percent_off:g}% off at {chain_name(p.chain_id)}** · {p.name}")
            if c2.button("Remove", key=f"rm_perk_{p.perk_id}", width="stretch"):
                save(
                    profile.with_event(
                        "remove_perk",
                        f"Removed {p.name}",
                        "profile page",
                        perks=tuple(x for x in profile.perks if x.perk_id != p.perk_id),
                    )
                )
                st.rerun()
        with st.form("add_perk", border=False):
            names = {c.chain_id: c.name for c in chains()}
            d1, d2 = st.columns(2)
            chain_id = d1.selectbox("Store", list(names), format_func=names.get)
            pct = d2.number_input("Percent off", 1.0, 50.0, 10.0)
            reason = st.text_input("Reason", placeholder="e.g. employee discount")
            if st.form_submit_button("Add discount"):
                prop = Proposal(
                    kind="add_perk",
                    summary=f"{pct:g}% off at {names[chain_id]}",
                    payload={
                        "chain_id": chain_id,
                        "percent_off": pct,
                        "reason": reason.strip() or "discount",
                    },
                )
                save(apply_proposals(profile, [prop], "profile page"))
                st.rerun()


# --- home & trips --------------------------------------------------------------------------------------


def trips_section(profile: UserProfile) -> None:
    left, right = st.columns(2, gap="large")
    with left, theme.panel():
        theme.section("Home")
        st.caption(f"Currently: {profile.home_label or 'not set'}")
        with st.form("home", border=False):
            home = st.text_input("ZIP code or address")
            if st.form_submit_button("Set home", type="primary") and home.strip():
                located = geocoder(load_settings())(home)
                if located is None:
                    st.error(f"Couldn't find '{home}'. Try a ZIP code.")
                else:
                    save(
                        profile.with_event(
                            "set_home",
                            f"Set home: {located[2]}",
                            "profile page",
                            home_lat=located[0],
                            home_lon=located[1],
                            home_label=located[2],
                        )
                    )
                    st.rerun()
    with right, theme.panel():
        theme.section("Trip preferences")
        with st.form("prefs", border=False):
            radius = st.slider("Radius (miles, straight line)", 1.0, 30.0, float(profile.radius_miles))
            stops = st.slider("Max stores per trip", 1, 4, int(profile.max_stops))
            penalty = st.slider(
                "What an extra stop 'costs' you ($)", 0.0, 20.0, float(profile.stop_penalty_usd)
            )
            if st.form_submit_button("Save preferences", type="primary"):
                save(
                    profile.with_event(
                        "set_preferences",
                        "Updated trip preferences",
                        "profile page",
                        radius_miles=radius,
                        max_stops=stops,
                        stop_penalty_usd=penalty,
                    )
                )
                st.rerun()


# --- purchases & preferences ---


def purchases_section(profile: UserProfile) -> None:
    prefs = preferences(memory_store(), profile.user_id)
    receipts = history().receipts(profile.user_id)
    left, right = st.columns([1, 1.2], gap="large")
    with left, theme.panel():
        theme.section("What I remember")
        st.caption(
            "Stated in chat (explicit) or learned from 3+ purchases (inferred). Price agents use these."
        )
        if not prefs:
            st.caption(
                "Nothing yet. Upload receipts on the Shop page, or tell me, e.g. “I only buy A2 milk”."
            )
        for key, v in sorted(prefs.items()):
            tone = "" if v.get("kind") == "explicit" else "grey"
            theme.html(
                f'<div class="cr-kv"><span class="k">{theme.escape(v["item"])}</span><span>'
                + theme.chips([(v["preference"], tone), (v.get("kind", ""), "blue")])
                + "</span></div>"
            )
            if st.button("Forget", key=f"forget_{key}"):
                memory_store().delete(("user", profile.user_id, "prefs"), key)
                st.rerun()
    with right, theme.panel():
        theme.section(f"Receipts ({len(receipts)})")
        if receipts:
            st.dataframe(
                [
                    {
                        "Date": r["purchased_at"][:10],
                        "Store": r["store_name"],
                        "Total": f"${r['total']:.2f}",
                        "Checked": {1: "adds up", 0: "mismatch"}.get(r["reconciled"], "—"),
                    }
                    for r in receipts
                ],
                hide_index=True,
                width="stretch",
            )
        else:
            st.caption("Upload a receipt on the Shop page.")


# --- manage data ----------------------------------------------------------------------------------------


def manage_data(profile: UserProfile) -> None:
    left, right = st.columns(2, gap="large")
    with left, theme.panel():
        theme.section("Tidy up")
        st.caption("Merge cards that were saved twice under different names, and tidy lower-case names.")
        if st.button("Merge duplicate cards", icon=":material/merge:"):
            cleaned, changes = merge_duplicate_cards(profile, "profile page")
            if changes:
                save(cleaned)
                flash("Merged: " + "; ".join(changes))
                st.rerun()
            else:
                st.info("No duplicates found.")
        theme.section("Clear one part")
        for section, label in SECTION_LABELS.items():
            if st.button(f"Clear {label}", key=f"clear_{section}", width="stretch"):
                confirm_clear(profile, section)
        if st.button("Clear chat history", key="clear_chats", width="stretch"):
            confirm_clear_chats(profile)
    with right, theme.panel():
        theme.section("Start over")
        st.caption(
            "Removes all cards, offers, memberships, discounts, home and preferences, both chat "
            "histories and "
            "your shopping list. Your account and the change history stay."
        )
        if st.button("Start over…", type="primary", icon=":material/delete_forever:"):
            confirm_start_over(profile)
        with st.expander("History of changes"):
            for e in reversed(profile.events):
                st.write(f"{e.at:%Y-%m-%d %H:%M} · {e.summary} · _{e.source}_")


def _clear_shopping(profile: UserProfile) -> None:
    planner_saver().delete_thread(planner_thread(profile.user_id)["configurable"]["thread_id"])


@st.dialog("Clear this part of your profile?")
def confirm_clear(profile: UserProfile, section: Section) -> None:
    st.write(f"This removes your **{SECTION_LABELS[section]}**. It can't be undone.")
    if st.button("Clear", type="primary"):
        save(clear_section(profile, section, "profile page"))
        st.rerun()


@st.dialog("Clear chat history?")
def confirm_clear_chats(profile: UserProfile) -> None:
    st.write("This clears both conversations (Assistant and Shop) and your current shopping list.")
    if st.button("Clear", type="primary"):
        for thread in ("onboarding", "planner"):
            accounts().clear_messages(profile.user_id, thread)
        _clear_shopping(profile)
        st.session_state["pending"] = []
        st.rerun()


@st.dialog("Start over?")
def confirm_start_over(profile: UserProfile) -> None:
    st.write("Everything except your account will be removed. Type **start over** to confirm.")
    typed = st.text_input("Confirmation", label_visibility="collapsed")
    if st.button("Start over", type="primary", disabled=typed.strip().lower() != "start over"):
        save(start_over(profile, "profile page"))
        for thread in ("onboarding", "planner"):
            accounts().clear_messages(profile.user_id, thread)
        _clear_shopping(profile)
        st.session_state["pending"] = []
        st.session_state["research"] = {}
        accounts().drop_pending_research(profile.user_id)
        st.rerun()
