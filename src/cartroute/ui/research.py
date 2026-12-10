"""Card research in the UI: run the parallel research agents, then let the user review and Save all."""

from __future__ import annotations

from collections.abc import Sequence

import streamlit as st

from cartroute.accounts.explain import describe_rule
from cartroute.accounts.profile import UserProfile
from cartroute.agents.offers import ResearchResult, apply_rules, research_cards
from cartroute.config import load_settings
from cartroute.domain.models import Card
from cartroute.llm import chat_model, llm_available, search_model
from cartroute.ui import theme
from cartroute.ui.state import accounts, chains, monitor, save


def run_research(cards: Sequence[Card], feedback: dict[str, str] | None = None) -> None:
    """Research several cards concurrently and keep the results in the session for review."""
    settings = load_settings()
    if not cards or not llm_available(settings):
        return
    uid = str(st.session_state.get("user_id") or "")
    with (
        st.spinner(
            f"Checking {len(cards)} card(s) in parallel for rates and current offers… (about a minute)"
        ),
        monitor().run("cards.research", uid, evals=False) as run,
    ):
        results = research_cards(
            list(cards), chains(), search_model(settings), chat_model("extractor", settings), feedback
        )
        run.observe({"reply": f"{len(results)} card(s) researched"})
    st.session_state.setdefault("research", {}).update(results)


def pending_research(profile: UserProfile) -> dict[str, ResearchResult]:
    stored: dict[str, ResearchResult] = st.session_state.setdefault("research", {})
    return {k: v for k, v in stored.items() if k in {c.card_id for c in profile.cards}}


def review_research(profile: UserProfile, key: str) -> None:
    """Show research results waiting for review, with one Save all."""
    results = pending_research(profile)
    if not results:
        return
    cards = {c.card_id: c for c in profile.cards}
    by_chain = {c.chain_id: c for c in chains()}
    with theme.panel():
        theme.section("Review what I found")
        st.caption(
            "Every rate below was found on a cited page. Untick anything that looks wrong, then Save all."
        )
        with st.form(f"research_review_{key}", border=False):
            chosen: dict[str, tuple[list, list]] = {}
            for card_id, res in results.items():
                card = cards[card_id]
                st.markdown(f"**{card.name}**")
                if res.error:
                    st.error(f"Couldn't research this card: {res.error}")
                    continue
                if not res.benefits and not res.proposals:
                    st.info("No verifiable rates found. Tell me in chat what this card earns and I'll check.")
                keep_rules = []
                for i, prop in enumerate(res.proposals):
                    label = describe_rule(prop.rule, card, by_chain) + (" · offer" if prop.rule.offer else "")
                    if st.checkbox(label, value=True, key=f"rule_{key}_{card_id}_{i}", help=prop.evidence):
                        keep_rules.append(prop.rule)
                others = [b for b in res.benefits if b.applies_to != "groceries_or_merchandise"]
                if others:
                    st.caption(
                        "Also on this card (not used for grocery trips): "
                        + "; ".join(f"{b.title} {b.rate}" for b in others[:8])
                    )
                if res.dropped:
                    with st.expander(f"{len(res.dropped)} item(s) rejected by the checks"):
                        for d in res.dropped:
                            st.write(f"- {d}")
                chosen[card_id] = (keep_rules, res.benefits)
            c1, c2 = st.columns(2)
            save_all = c1.form_submit_button("Save all", type="primary", disabled=not chosen, width="stretch")
            discard = c2.form_submit_button("Discard", width="stretch")
    if discard:
        for card_id in results:
            st.session_state["research"].pop(card_id, None)
        accounts().drop_pending_research(profile.user_id, list(results))
        st.rerun()
    if save_all:
        updated = profile
        for card_id, (rules, benefits) in chosen.items():
            res = results[card_id]
            updated = apply_rules(
                updated,
                card_id,
                rules,
                "card research (user confirmed)",
                network=res.network,
                cents_per_point=res.cents_per_point,
                benefits=benefits,
            )
        save(updated)
        for card_id in chosen:
            st.session_state["research"].pop(card_id, None)
        accounts().drop_pending_research(profile.user_id, list(chosen))
        accounts().append_message(
            profile.user_id, "assistant", f"Saved reward details for {len(chosen)} card(s)."
        )
        st.toast("Saved")
        st.rerun()
