"""Assistant page: set up and update the profile by chatting (or speaking)."""

from __future__ import annotations

import streamlit as st

from cartroute.accounts.profile import UserProfile
from cartroute.agents.onboarding import (
    KNOWN_MEMBERSHIPS,
    Proposal,
    apply_proposals,
    extract,
    find_missed,
    merge_extractions,
    merge_proposals,
    propose_changes,
)
from cartroute.config import load_settings
from cartroute.gateways.backends import geocoder
from cartroute.llm import chat_model
from cartroute.observability import traced
from cartroute.ui import theme
from cartroute.ui.research import review_research, run_research
from cartroute.ui.state import (
    NETWORKS,
    accounts,
    ai_on,
    chain_name,
    chains,
    current_profile,
    monitor,
    require_profile,
    save,
    voice_input,
)

EXAMPLES = [
    "I have a Costco Anywhere Visa and a Prime Visa. I'm a Costco and Prime member.",
    "I get a 20% employee discount at Whole Foods. Home ZIP 98004.",
    "My Chase app has 10% back at Safeway, up to $5, until Dec 31. It's activated.",
    "Keep trips within 8 miles and at most 2 stores.",
]


def profile_glance(profile: UserProfile) -> None:
    none = theme.chips([("none", "grey")])
    cards = theme.chips([(c.name, "" if c.rates_checked_on else "amber") for c in profile.cards]) or none
    mems = theme.chips([(KNOWN_MEMBERSHIPS.get(m, m), "blue") for m in profile.memberships]) or none
    perks = (
        theme.chips([(f"{p.percent_off:g}% at {chain_name(p.chain_id)}", "") for p in profile.perks]) or none
    )
    home = (
        theme.chips([(profile.home_label, "grey")])
        if profile.home_label
        else theme.chips([("not set", "amber")])
    )
    prefs = theme.chips([(f"{profile.radius_miles:g} mi", "grey"), (f"≤ {profile.max_stops} stores", "grey")])
    theme.card(
        '<div class="cr-eyebrow">What I know about you</div>'
        + theme.kv(
            [("Home", home), ("Cards", cards), ("Memberships", mems), ("Discounts", perks), ("Trips", prefs)]
        )
    )


def page() -> None:
    profile = require_profile()
    theme.page_header(
        "Assistant",
        "Tell me about how you shop",
        "Cards, memberships, store discounts, card offers, home. Type or speak; I show you what I understood "
        "before anything is saved.",
    )
    chat_col, side_col = st.columns([1.7, 1], gap="large")
    with side_col:
        profile_glance(profile)
        if ai_on():
            theme.eyebrow("Try saying")
            for i, ex in enumerate(EXAMPLES):
                if st.button(ex, key=f"ex_{i}", width="stretch"):
                    st.session_state["queued"] = ex
                    st.rerun()
        if st.button("New conversation", icon=":material/restart_alt:", width="stretch"):
            accounts().clear_messages(profile.user_id)
            st.session_state["pending"] = []
            st.rerun()

    with chat_col:
        if not ai_on():
            theme.banner(
                "The AI assistant is off: no OpenAI API key is configured. Add OPENAI_API_KEY to "
                ".env and restart. "
                "Until then, use “Add manually” on My profile.",
                "amber",
            )
        history = accounts().messages(profile.user_id)
        if not history:
            with st.chat_message("assistant"):
                st.markdown(
                    f"Hi {profile.display_name}! Tell me which cards you use, your memberships, any store "
                    "discounts, and where you live. Later you can update anything, e.g. *“I "
                    "cancelled my Costco "
                    "membership”*, or tell me about an offer in your card app."
                )
        for role, content in history:
            with st.chat_message(role):
                st.markdown(content)
        pending_review(profile)
        review_research(profile, "assistant")
        prompt = st.chat_input("Describe your cards, memberships, discounts or home…", disabled=not ai_on())
        spoken = voice_input("onboarding_voice")
        queued = st.session_state.pop("queued", None)
        if prompt or queued or spoken:
            handle_message(prompt or queued or spoken, profile)
            st.rerun()


@traced("onboarding.turn")
def handle_message(text: str, profile: UserProfile) -> None:
    """One chat turn: extract (with recent turns + pending changes), double-check, propose, maybe research."""
    settings = load_settings()
    history = accounts().messages(profile.user_id, limit=16)
    accounts().append_message(profile.user_id, "user", text)
    pending = [Proposal(**p) for p in st.session_state.get("pending", [])]
    with st.spinner("Reading that…"), monitor().run("onboarding.turn", profile.user_id, evals=False) as run:
        try:
            ext = extract(
                text,
                chains(),
                chat_model("extractor", settings),
                profile,
                history,
                [p.summary for p in pending],
            )
            ext = merge_extractions(ext, find_missed(text, ext, chains(), chat_model("router", settings)))
            proposals, questions, notes = propose_changes(ext, profile, chains(), geocoder(settings))
            run.observe({"reply": f"{len(proposals)} change(s) proposed"})
        except Exception as e:  # surface model/network errors instead of crashing the page
            ext, proposals, questions, notes = None, [], [], [f"Sorry, that failed: {type(e).__name__}: {e}"]
    merged = merge_proposals(pending, proposals)
    st.session_state["pending"] = [p.model_dump() for p in merged]
    parts: list[str] = []
    if questions:
        parts.append("**I need to know:**\n" + "\n".join(f"- {q}" for q in questions))
    lines = [f"- {p.summary}" + (f"  _(needs: {p.needs})_" if p.needs else "") for p in merged]
    if lines:
        parts.append("**Ready to save once you confirm:**\n" + "\n".join(lines))
    if not parts:
        parts.append("I didn't find anything to change from that.")
    reply = "\n\n".join(parts)
    feedback = {
        f.card_id: f.feedback
        for f in (ext.card_feedback if ext else [])
        if f.card_id in {c.card_id for c in profile.cards}
    }
    if feedback:
        names = ", ".join(c.name for c in profile.cards if c.card_id in feedback)
        reply += f"\n\nI'll re-check the rates for {names} with your note."
        run_research([c for c in profile.cards if c.card_id in feedback], feedback)
    if notes:
        reply += "\n\n_" + " ".join(notes) + "_"
    accounts().append_message(profile.user_id, "assistant", reply)


def pending_review(profile: UserProfile) -> None:
    pending = [Proposal(**p) for p in st.session_state.get("pending", [])]
    if not pending:
        return
    with theme.panel():
        theme.section("Confirm changes")
        with st.form("confirm", border=False):
            chosen: list[Proposal] = []
            for i, p in enumerate(pending):
                keep = st.checkbox(p.summary, value=True, key=f"keep_{i}")
                payload = dict(p.payload)
                if p.kind == "add_card" and p.needs:
                    payload["network"] = st.selectbox(
                        f"Network for {p.payload['name']}",
                        NETWORKS,
                        index=None,
                        placeholder="Choose…",
                        key=f"net_{i}",
                    )
                if p.kind == "add_perk" and p.needs:
                    payload["percent_off"] = st.number_input("Discount %", 1.0, 50.0, 10.0, key=f"pct_{i}")
                if keep:
                    missing = p.kind == "add_card" and not payload.get("network")
                    chosen.append(
                        p.model_copy(update={"payload": payload, "needs": p.needs if missing else None})
                    )
            c1, c2 = st.columns(2)
            save_clicked = c1.form_submit_button("Save selected", type="primary", width="stretch")
            discard = c2.form_submit_button("Discard", width="stretch")
    if discard:
        st.session_state["pending"] = []
        st.rerun()
    if save_clicked:
        try:
            save(apply_proposals(profile, chosen, "assistant chat"))
        except ValueError as e:
            st.error(str(e))
            return
        st.session_state["pending"] = []
        updated = current_profile()
        assert updated is not None
        unresearched = [
            c
            for c in updated.cards
            if c.rates_checked_on is None and not any(r.card_id == c.card_id for r in updated.reward_rules)
        ]
        msg = f"Saved {len(chosen)} change(s)."
        if unresearched and ai_on():
            msg += (
                f" Looked up rates and current offers for {len(unresearched)} new card(s); review them below."
            )
            run_research(unresearched)
        accounts().append_message(updated.user_id, "assistant", msg)
        st.rerun()
