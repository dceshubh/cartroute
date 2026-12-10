"""Parallel card research, full benefit capture, conditional rules, and multi-turn onboarding (fakes only)."""

from __future__ import annotations

import threading
import time
from datetime import date

import pytest
from langchain_core.messages import AIMessage

from cartroute.accounts.store import AccountStore
from cartroute.agents.offers import (
    BenefitCandidate,
    CardResearch,
    RuleCandidate,
    research_cards,
    validate_benefits,
    validate_candidates,
)
from cartroute.agents.onboarding import (
    CardFeedback,
    CardMention,
    PerkMention,
    ProfileExtraction,
    Proposal,
    extract,
    find_missed,
    merge_extractions,
    merge_proposals,
)
from cartroute.data.world import DEFAULT_CHAINS, load_chains
from cartroute.domain.models import Card, CardNetwork, RewardRule
from cartroute.solver.rules import reward_rate

CHAINS = {c.chain_id: c for c in load_chains(DEFAULT_CHAINS).values()}
URL = "https://issuer.example/card"
D = date(2026, 11, 29)


def _rule(**kw) -> RuleCandidate:
    kw.setdefault("applies_to", "groceries_or_merchandise")
    kw.setdefault("source_url", URL)
    kw.setdefault("evidence", "e")
    return RuleCandidate(**kw)


class SlowSearch:
    """Each call takes 0.3 s; records peak concurrency so we can prove cards run in parallel."""

    def __init__(self):
        self.active = self.peak = 0
        self.lock = threading.Lock()

    def invoke(self, messages):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.3)
        with self.lock:
            self.active -= 1
        if "Broken Card" in messages[0].content:
            raise RuntimeError("provider timeout")
        return AIMessage(
            content=[
                {
                    "type": "text",
                    "text": "2% at Costco",
                    "annotations": [{"type": "url_citation", "url": URL}],
                }
            ]
        )


class Extract:
    def with_structured_output(self, schema):
        return self

    def invoke(self, messages):
        return CardResearch(
            rules=[_rule(scope="base", points_per_dollar=1)],
            benefits=[BenefitCandidate(title="Everything", rate="1% cash back", source_url=URL)],
        )


def test_cards_are_researched_in_parallel_and_one_failure_is_isolated():
    cards = [
        Card(card_id=f"c{i}", name=n, network=CardNetwork.VISA)
        for i, n in enumerate(["Card A", "Card B", "Broken Card", "Card D"])
    ]
    search = SlowSearch()
    t = time.perf_counter()
    results = research_cards(cards, list(CHAINS.values()), search, Extract())
    elapsed = time.perf_counter() - t
    assert search.peak == 4 and elapsed < 0.9  # sequential would take ≥ 1.2 s
    assert results["c2"].error and "provider timeout" in results["c2"].error
    assert all(results[c].benefits and results[c].proposals for c in ("c0", "c1", "c3"))


def test_benefits_keep_every_category_but_only_grounded_ones():
    card = Card(card_id="costco", name="Costco Visa", network=CardNetwork.VISA)
    research = CardResearch(
        benefits=[
            BenefitCandidate(
                title="Gas at Costco", rate="5% cash back", condition="$7,000/yr cap", source_url=URL
            ),
            BenefitCandidate(title="Restaurants", rate="3% cash back", source_url=URL + "/"),
            BenefitCandidate(title="Made up", rate="10%", source_url="https://blog.example/x"),
            BenefitCandidate(title="gas at costco", rate="5% CASH BACK", source_url=URL),  # duplicate
        ]
    )
    benefits, dropped = validate_benefits(card, research, [URL])
    assert [(b.title, b.rate, b.condition) for b in benefits] == [
        ("Gas at Costco", "5% cash back", "$7,000/yr cap"),
        ("Restaurants", "3% cash back", None),
    ]
    assert len(dropped) == 1 and "Made up" in dropped[0]


def test_gas_at_a_store_never_becomes_a_store_rule_and_conditional_rules_coexist():
    card = Card(card_id="prime", name="Prime Visa", network=CardNetwork.VISA)
    research = CardResearch(
        rules=[
            _rule(scope="chain", chain_id="costco", points_per_dollar=2, applies_to="gas"),
            _rule(scope="chain", chain_id="whole_foods", points_per_dollar=5, requires_membership="prime"),
            _rule(scope="chain", chain_id="whole_foods", points_per_dollar=3),
            _rule(scope="base", points_per_dollar=2, requires_apple_pay=True),
            _rule(scope="base", points_per_dollar=1),
        ]
    )
    props, dropped = validate_candidates(card, research, [URL], list(CHAINS.values()))
    ids = [p.rule.rule_id for p in props]
    assert ids == [
        "prime-chain-whole-foods-with-prime",
        "prime-chain-whole-foods",
        "prime-base-base-applepay",
        "prime-base-base",
    ]
    assert any("applies to gas" in d for d in dropped)


def test_planner_honours_membership_and_apple_pay_conditions():
    card = Card(card_id="x", name="X", network=CardNetwork.VISA)
    rules = [
        RewardRule(
            rule_id="wf5",
            card_id="x",
            chain_id="whole_foods",
            points_per_dollar=5,
            requires_membership="prime",
            source="t",
        ),
        RewardRule(rule_id="wf3", card_id="x", chain_id="whole_foods", points_per_dollar=3, source="t"),
        RewardRule(
            rule_id="ap",
            card_id="x",
            is_base=True,
            points_per_dollar=2,
            payment_method="apple_pay",
            source="t",
        ),
        RewardRule(rule_id="b", card_id="x", is_base=True, points_per_dollar=1, source="t"),
    ]
    wf, walmart = CHAINS["whole_foods"], CHAINS["walmart"]
    assert reward_rate(card, wf, rules, D) == pytest.approx(0.03)
    assert reward_rate(card, wf, rules, D, frozenset({"prime"})) == pytest.approx(0.05)
    assert walmart.accepts_apple_pay is False and reward_rate(card, walmart, rules, D) == pytest.approx(0.01)
    apple_ok = wf.model_copy(update={"accepts_apple_pay": True, "chain_id": "somewhere"})
    assert reward_rate(card, apple_ok, rules, D) == pytest.approx(0.02)


# --- multi-turn onboarding -----------------------------------------------------------------------------


def test_new_message_keeps_earlier_unconfirmed_proposals():
    perk = Proposal(kind="add_perk", summary="20% at Whole Foods", payload={"chain_id": "whole_foods"})
    card = Proposal(kind="add_card", summary="Add Prime Visa", payload={"card_id": "prime-visa"})
    prefs = Proposal(kind="set_preferences", summary="radius 10", payload={"radius_miles": 10})
    newer = Proposal(kind="set_preferences", summary="radius 20", payload={"radius_miles": 20})
    merged = merge_proposals([perk, card, prefs], [newer])
    assert [p.summary for p in merged] == ["20% at Whole Foods", "Add Prime Visa", "radius 20"]


def test_completeness_check_adds_only_what_was_missed():
    first = ProfileExtraction(cards=[CardMention(name="Prime Visa", network="visa")], memberships=["prime"])
    missed = ProfileExtraction(
        perks=[
            PerkMention(
                store="Whole Foods", chain_id="whole_foods", percent_off=20, reason="employee discount"
            )
        ],
        cards=[CardMention(name="prime visa", network="visa")],
        memberships=["prime"],
    )
    merged = merge_extractions(first, missed)
    assert len(merged.cards) == 1 and merged.memberships == ["prime"]
    assert [(p.chain_id, p.percent_off) for p in merged.perks] == [("whole_foods", 20)]


class Structured:
    def __init__(self, result):
        self.result, self.calls = result, []

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages):
        self.calls.append(messages)
        return self.result


def test_extraction_sees_recent_turns_and_pending_changes():
    fake = Structured(ProfileExtraction())
    history = [
        ("user", "I have a Prime Visa and get 20% off at Whole Foods"),
        ("assistant", "Here's what I…"),
    ]
    extract(
        "you forgot the discount",
        list(CHAINS.values()),
        fake,
        history=history,
        pending=["Add card: Prime Visa"],
    )
    system = fake.calls[0][0].content
    assert "20% off at Whole Foods" in system and "Add card: Prime Visa" in system
    assert "missed something earlier" in system


def test_find_missed_asks_for_missing_facts_only():
    fake = Structured(ProfileExtraction(perks=[PerkMention(store="Whole Foods", percent_off=20, reason="x")]))
    out = find_missed("... 20% off at Whole Foods", ProfileExtraction(), list(CHAINS.values()), fake)
    assert out.perks and "MISSING" in fake.calls[0][0].content


def test_card_feedback_is_part_of_the_extraction_schema():
    ext = ProfileExtraction(card_feedback=[CardFeedback(card_id="costco", feedback="5% on gas at Costco")])
    assert merge_extractions(ext, ProfileExtraction()).card_feedback[0].feedback == "5% on gas at Costco"


def test_chat_transcripts_persist_per_user_and_thread(tmp_path):
    store = AccountStore(tmp_path / "a.sqlite", hash_iterations=1_000)
    a, b = store.register("alice", "longpassword"), store.register("bob", "longpassword")
    for i in range(5):
        store.append_message(a.user_id, "user" if i % 2 == 0 else "assistant", f"m{i}")
    store.append_message(b.user_id, "user", "bob's")
    assert store.messages(a.user_id, limit=3) == [("user", "m2"), ("assistant", "m3"), ("user", "m4")]
    assert store.messages(b.user_id) == [("user", "bob's")]
    store.clear_messages(a.user_id)
    assert store.messages(a.user_id) == [] and store.messages(b.user_id)
