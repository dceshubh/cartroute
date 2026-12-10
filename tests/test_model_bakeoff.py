"""Scoring logic of the model bake-off, with scripted fake models (no API calls)."""

from __future__ import annotations

import json

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from cartroute.agents.onboarding import CardMention, PerkMention, ProfileExtraction
from cartroute.data.world import DEFAULT_CHAINS, load_chains
from cartroute.evals.harness import check_runs
from cartroute.evals.model_bakeoff import _extraction_checks, run_bakeoff, score_router

CHAINS = list(load_chains(DEFAULT_CHAINS).values())


def test_router_scoring_counts_correct_intents():
    cases = [{"text": "milk", "intent": "log_items"}, {"text": "plan saturday", "intent": "plan_trip"}]
    fake = FakeListChatModel(responses=['{"intent": "log_items"}', '{"intent": "question"}'])
    score, rows = score_router(fake, cases)
    assert (score.correct, score.total) == (1, 2) and rows[1]["got"] == "question"


def test_extraction_checks_catch_invented_networks_and_percentages():
    exp = {
        "cards": {"chase freedom flex": "unknown"},
        "memberships": [],
        "perks": {"whole_foods": None},
        "home": None,
        "asks_question": True,
    }
    honest = ProfileExtraction(
        cards=[CardMention(name="Chase Freedom Flex", network="unknown")],
        perks=[PerkMention(store="Whole Foods", chain_id="whole_foods", reason="employee")],
        questions=["What network?"],
    )
    assert all(_extraction_checks(honest, exp).values())
    invented = honest.model_copy(
        update={
            "cards": [CardMention(name="Chase Freedom Flex", network="mastercard")],
            "perks": [
                PerkMention(store="Whole Foods", chain_id="whole_foods", percent_off=10, reason="employee")
            ],
            "questions": [],
        }
    )
    checks = _extraction_checks(invented, exp)
    assert not checks["networks_not_invented"] and not checks["perks"] and not checks["asks_question"]


def test_bakeoff_writes_a_synthetic_run_folder(tmp_path):
    class Fake(FakeListChatModel):
        def with_structured_output(self, schema):

            class Runner:
                def invoke(self, messages):
                    return ProfileExtraction()

            return Runner()

    out = run_bakeoff({"fake-model": Fake(responses=['{"intent": "question"}'] * 50)}, CHAINS, tmp_path)
    meta = json.loads((out / "meta.json").read_text())
    assert meta["any_synthetic"] is True and "SYNTHETIC" in (out / "summary.md").read_text()
    assert check_runs(tmp_path)  # fake model + synthetic data: never reportable
