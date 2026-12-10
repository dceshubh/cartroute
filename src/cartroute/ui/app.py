"""CartRoute web app (Streamlit) shell: sign-in gate, sidebar, navigation.

Pages live in `cartroute/ui/pages/`. Run with `make app` (or `uv run cartroute app`).
"""

from __future__ import annotations

import streamlit as st

from cartroute.agents.offers import research_from_json, stale_cards
from cartroute.config import load_settings
from cartroute.gateways.identity import set_acting_user
from cartroute.observability import configure_tracing_from, tracing_destination, tracing_enabled
from cartroute.ui import theme
from cartroute.ui.state import accounts, ai_on, current_profile, flash, pages, show_flash
from cartroute.ui.views import assistant, auth, home, monitoring, profile, shop


def main() -> None:
    st.set_page_config(page_title="CartRoute", page_icon="🛒", layout="wide")
    settings = load_settings()
    configure_tracing_from(settings)
    theme.inject()
    me = current_profile()
    set_acting_user(me.user_id if me else None)  # gateways meter this run against the user (hashed)
    if me is None:
        auth.page()
        return
    # Card research the scheduler finished overnight waits for the user's review on My profile. It stays in
    # the database until the user saves or discards it, so signing out never loses it.
    waiting = accounts().peek_pending_research(me.user_id)
    session = st.session_state.setdefault("research", {})
    new = {cid: j for cid, j in waiting.items() if cid not in session}
    if new:
        session.update({cid: research_from_json(j) for cid, j in new.items()})
        flash(f"Updated rates for {len(new)} card(s) are ready to review on My profile.")
    PAGES = pages()
    PAGES.update(
        home=st.Page(home.page, title="Home", icon=":material/home:", url_path="home", default=True),
        assistant=st.Page(assistant.page, title="Assistant", icon=":material/forum:", url_path="assistant"),
        shop=st.Page(shop.page, title="Shop", icon=":material/shopping_cart:", url_path="shop"),
        profile=st.Page(profile.page, title="My profile", icon=":material/credit_card:", url_path="profile"),
        monitoring=st.Page(
            monitoring.page, title="Monitoring", icon=":material/monitoring:", url_path="monitoring"
        ),
    )
    nav = st.navigation(list(PAGES.values()), position="hidden")
    with st.sidebar:
        stale = stale_cards(me)
        pills = [f"{len(me.cards)} cards", f"{len(me.perks)} discounts"]
        if stale:
            pills.append(f"{len(stale)} to refresh")
        theme.sidebar_me(me.display_name, pills)
        for page in PAGES.values():
            st.page_link(page)
        st.divider()
        st.caption(
            ("AI on" if ai_on() else "AI off (no API key)")
            + " · tracing "
            + (f"on → LangSmith {tracing_destination()}" if tracing_enabled() else "off")
        )
        if st.button("Sign out", icon=":material/logout:", width="stretch"):
            st.session_state.clear()
            st.rerun()
    show_flash()
    nav.run()


main()
