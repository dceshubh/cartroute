"""Sign in / create account."""

from __future__ import annotations

import streamlit as st

from cartroute.accounts.store import AccountError
from cartroute.ui import theme
from cartroute.ui.state import accounts


def page() -> None:
    theme.hero(
        "CartRoute",
        "Tell it what you need and when. It tells you where to buy each item, which card to pay "
        "with, and the "
        "order to visit the stores.",
    )
    left, right = st.columns([1.15, 1], gap="large")
    with left:
        theme.eyebrow("How it works")
        theme.html(
            theme.feature(
                1, "Describe yourself once", "Cards, memberships, discounts and home: type or just say it."
            )
            + theme.feature(
                2, "It researches your cards", "Rates and current offers, with the source for every number."
            )
            + theme.feature(3, "Ask for a trip", "“Saturday, at most 3 stores, within 10 miles.”")
            + theme.feature(
                4, "Get the cheapest itinerary", "Where to buy each item, which card, which order."
            )
            + theme.feature(5, "Change it in plain words", "“Skip Walmart”, “you forgot paneer”.")
        )
    with right, theme.panel():
        sign_in, register = st.tabs(["Sign in", "Create account"])
        with sign_in, st.form("signin", border=False):
            username = st.text_input("Username", key="signin_user")
            password = st.text_input("Password", type="password", key="signin_pw")
            if st.form_submit_button("Sign in", type="primary", width="stretch"):
                profile = accounts().authenticate(username, password)
                if profile is None:
                    st.error("Username or password is incorrect.")
                else:
                    st.session_state["user_id"] = profile.user_id
                    st.rerun()
        with register, st.form("register", border=False):
            name = st.text_input("Your name", key="reg_name")
            username = st.text_input("Username", key="reg_user", help="3-32 lowercase letters, digits, . _ -")
            password = st.text_input("Password", type="password", key="reg_pw", help="At least 8 characters")
            if st.form_submit_button("Create account", type="primary", width="stretch"):
                try:
                    profile = accounts().register(username, password, display_name=name)
                except AccountError as e:
                    st.error(str(e))
                else:
                    st.session_state["user_id"] = profile.user_id
                    st.rerun()
