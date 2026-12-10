"""Accounts, conversational onboarding and card-offer research. LLMs are replaced by scripted fakes; all
data here is synthetic."""

from __future__ import annotations

from datetime import date

import pytest
from langchain_core.messages import AIMessage

from cartroute.accounts.profile import UserProfile
from cartroute.accounts.security import hash_password, verify_password
from cartroute.accounts.store import AccountError, AccountStore
from cartroute.agents.offers import (
    CardResearch,
    RuleCandidate,
    apply_rules,
    citations_from,
    research_card,
    validate_candidates,
)
from cartroute.agents.onboarding import (
    CardMention,
    PerkMention,
    ProfileExtraction,
    apply_proposals,
    extract,
    propose_changes,
    slug,
)
from cartroute.data.world import DEFAULT_CHAINS, load_chains, load_world, resolve_list
from cartroute.domain.models import Card, CardNetwork
from cartroute.solver.solver import solve
from conftest import DEMO_WORLD

CHAINS = list(load_chains(DEFAULT_CHAINS).values())
FAST = 1_000  # PBKDF2 iterations for tests only


class StructuredFake:
    """Mimics `llm.with_structured_output(schema).invoke(...)` returning a preset object."""

    def __init__(self, result):
        self.result, self.calls = result, []

    def with_structured_output(self, schema):
        self.schema = schema
        return self

    def invoke(self, messages):
        self.calls.append(messages)
        return self.result


class SearchFake:
    def __init__(self, message: AIMessage):
        self.message = message

    def invoke(self, messages):
        return self.message


# --- accounts ----------------------------------------------------------------------------------------


def test_password_hashing_is_salted_and_verifiable():
    a, b = hash_password("correct horse", 1_000), hash_password("correct horse", 1_000)
    assert a != b and verify_password("correct horse", a) and not verify_password("wrong", a)
    assert not verify_password("x", "garbage")


def test_register_authenticate_and_profile_roundtrip(tmp_path):
    store = AccountStore(tmp_path / "a.sqlite", hash_iterations=FAST)
    p = store.register("Shopper_1", "longpassword", display_name="Shopper")
    assert store.authenticate("shopper_1", "longpassword").user_id == p.user_id  # usernames are lowercase
    assert store.authenticate("shopper_1", "nope") is None and store.authenticate("ghost", "x") is None
    store.save_profile(p.model_copy(update={"memberships": ("costco",)}))
    assert store.get_profile(p.user_id).memberships == ("costco",)


def test_register_rejects_bad_input_and_duplicates(tmp_path):
    store = AccountStore(tmp_path / "a.sqlite", hash_iterations=FAST)
    store.register("alice", "longpassword")
    for user, pw, msg in [
        ("alice", "longpassword", "taken"),
        ("a", "longpassword", "username"),
        ("bob", "short", "password"),
        ("bad name", "longpassword", "username"),
    ]:
        with pytest.raises(AccountError, match=msg):
            store.register(user, pw)


# --- onboarding --------------------------------------------------------------------------------------


def _extraction() -> ProfileExtraction:
    return ProfileExtraction(
        cards=[
            CardMention(name="Costco Anywhere Visa", network="visa"),
            CardMention(name="Mystery Card", network="unknown"),
        ],
        memberships=["costco", "prime", "sams_club"],
        perks=[
            PerkMention(store="Whole Foods", percent_off=20, reason="employee discount"),
            PerkMention(store="Corner Shop", percent_off=10, reason="friend"),
            PerkMention(store="QFC", reason="neighbour discount"),
        ],
        home="98004",
        max_stops=2,
        questions=["Which network is the Mystery Card?"],
    )


def test_extract_passes_chain_ids_and_rules_to_the_model():
    fake = StructuredFake(_extraction())
    out = extract("I have a Costco Visa…", CHAINS, fake)
    assert out.cards[0].name == "Costco Anywhere Visa" and fake.schema is ProfileExtraction
    system = fake.calls[0][0].content
    assert "whole_foods" in system and "Never invent numbers" in system and "not a membership" in system


def test_propose_changes_validates_and_flags_what_is_missing():
    profile = UserProfile(user_id="u", display_name="u")
    props, questions, notes = propose_changes(
        _extraction(), profile, CHAINS, geocode=lambda q: (47.61, -122.2, "98004, WA")
    )
    kinds = [(p.kind, p.needs is not None) for p in props]
    assert kinds == [
        ("add_card", False),
        ("add_card", True),
        ("add_membership", False),
        ("add_membership", False),
        ("add_perk", False),
        ("add_perk", True),
        ("set_home", False),
        ("set_preferences", False),
    ]
    perk = next(p for p in props if p.kind == "add_perk" and not p.needs)
    assert perk.payload == {"chain_id": "whole_foods", "percent_off": 20, "reason": "employee discount"}
    assert any("sams_club" in n for n in notes)
    assert questions == ["Which network is the Mystery Card?", "Which store is your friend discount for?"]


def test_implausible_discount_is_rejected_and_unlocatable_home_reported():
    ext = ProfileExtraction(
        perks=[PerkMention(store="Whole Foods", percent_off=80, reason="typo")], home="nowhere"
    )
    props, questions, notes = propose_changes(
        ext, UserProfile(user_id="u", display_name="u"), CHAINS, geocode=lambda q: None
    )
    assert (
        props == [] and any("looks wrong" in n for n in notes) and any("couldn't locate" in n for n in notes)
    )


def test_apply_proposals_updates_profile_with_audit_trail_and_refuses_incomplete():
    profile = UserProfile(user_id="u", display_name="u")
    props, questions, _ = propose_changes(
        _extraction(), profile, CHAINS, geocode=lambda q: (47.61, -122.2, "98004, WA")
    )
    with pytest.raises(ValueError, match="still needs input"):
        apply_proposals(profile, props, "chat")
    ready = [p for p in props if not p.needs]
    updated = apply_proposals(profile, ready, "onboarding chat")
    assert [c.card_id for c in updated.cards] == ["costco-anywhere-visa"]
    assert updated.memberships == ("costco", "prime")
    assert updated.perks[0].chain_id == "whole_foods" and updated.perks[0].percent_off == 20
    assert updated.has_home and updated.max_stops == 2
    assert len(updated.events) == len(ready) and all(e.source == "onboarding chat" for e in updated.events)
    again, questions, notes = propose_changes(_extraction(), updated, CHAINS, geocode=lambda q: None)
    assert any("already in your profile" in n for n in notes)  # no duplicate card proposal


def test_onboarded_discount_changes_the_plan():
    """End to end: an employee discount captured in onboarding moves basket items to Whole Foods."""
    world = load_world(DEMO_WORLD)
    profile = UserProfile(
        user_id="u",
        display_name="u",
        home_lat=world.profile.home_lat,
        home_lon=world.profile.home_lon,
        memberships=("costco", "prime"),
    )
    lst = next(x for x in world.lists if x.list_id == "weekly-basics")
    items = resolve_list(lst, world.products).items
    req = profile.plan_request(
        items, date(2026, 11, 29), max_stops=1, allowed_chain_ids=("whole_foods", "qfc")
    )
    before = solve(req, profile.personalise(world.context()))
    props, questions, _ = propose_changes(
        ProfileExtraction(
            perks=[PerkMention(store="Whole Foods", percent_off=20, reason="employee discount")]
        ),
        profile,
        CHAINS,
    )
    with_perk = apply_proposals(profile, props, "onboarding chat")
    milk = resolve_list(lst, world.products).items[:1]  # whole foods only sells milk in the demo world
    req_milk = with_perk.plan_request(milk, date(2026, 11, 29), max_stops=1)
    after = solve(req_milk, with_perk.personalise(world.context()))
    assert after.stops[0].chain_id == "whole_foods" and after.stops[0].discount_rate == pytest.approx(0.20)
    assert before.status.value == "optimal"


# --- card-offer research -------------------------------------------------------------------------------


ISSUER = "https://www.example-bank.com/cards/costco-visa"


def _search_message() -> AIMessage:
    return AIMessage(
        content=[
            {
                "type": "text",
                "text": "Earns 2% at Costco, 1% elsewhere.",
                "annotations": [{"type": "url_citation", "url": ISSUER + "?utm=x"}],
            }
        ]
    )


def test_citations_are_collected_from_content_blocks():
    assert citations_from(_search_message()) == [ISSUER + "?utm=x"]
    assert citations_from(AIMessage("no citations")) == []


def test_research_keeps_only_grounded_valid_rules():
    card = Card(card_id="costco-visa", name="Costco Anywhere Visa", network=CardNetwork.VISA)
    research = CardResearch(
        network="visa",
        rules=[
            RuleCandidate(
                applies_to="groceries_or_merchandise",
                scope="chain",
                chain_id="costco",
                points_per_dollar=2,
                source_url=ISSUER,
                evidence="2% Costco",
            ),
            RuleCandidate(
                applies_to="groceries_or_merchandise",
                scope="base",
                points_per_dollar=1,
                source_url=ISSUER + "/",
                evidence="1% everything",
            ),
            RuleCandidate(
                applies_to="groceries_or_merchandise",
                scope="chain",
                chain_id="costco",
                points_per_dollar=2,
                source_url="https://blog.example/x",
                evidence="uncited",
            ),
            RuleCandidate(
                applies_to="groceries_or_merchandise",
                scope="chain",
                chain_id="sams",
                points_per_dollar=3,
                source_url=ISSUER,
                evidence="unknown",
            ),
            RuleCandidate(
                applies_to="groceries_or_merchandise",
                scope="category",
                category="gas",
                points_per_dollar=4,
                source_url=ISSUER,
                evidence="gas",
            ),
            RuleCandidate(
                applies_to="groceries_or_merchandise",
                scope="base",
                points_per_dollar=80,
                source_url=ISSUER,
                evidence="typo",
            ),
        ],
    )
    res = research_card(card, CHAINS, SearchFake(_search_message()), StructuredFake(research))
    assert [(p.rule.chain_id, p.rule.is_base, p.rule.points_per_dollar) for p in res.proposals] == [
        ("costco", False, 2),
        (None, True, 1),
    ]
    assert all(p.rule.source == ISSUER + "?utm=x" for p in res.proposals)  # source is the cited URL
    reasons = " | ".join(res.dropped)
    assert "not among the cited pages" in reasons and "unknown chain" in reasons
    assert "category not used" in reasons and "implausible" in reasons


def test_research_without_citations_proposes_nothing():
    card = Card(card_id="c", name="C", network=CardNetwork.VISA)
    extractor = StructuredFake(CardResearch())
    res = research_card(card, CHAINS, SearchFake(AIMessage("I think it's 5%")), extractor)
    assert res.proposals == [] and "no cited sources" in res.dropped[0] and extractor.calls == []


def test_apply_rules_replaces_card_rules_and_fills_network():
    card = Card(card_id="c", name="C", network=CardNetwork.VISA)
    research = CardResearch(
        rules=[
            RuleCandidate(
                applies_to="groceries_or_merchandise",
                scope="base",
                points_per_dollar=1.5,
                source_url=ISSUER,
                evidence="1.5x",
            )
        ]
    )
    props, _ = validate_candidates(card, research, [ISSUER], CHAINS)
    profile = UserProfile(user_id="u", display_name="u", cards=(card,))
    updated = apply_rules(
        profile,
        "c",
        [p.rule for p in props],
        "card research",
        network=CardNetwork.MASTERCARD,
        cents_per_point=1.25,
    )
    assert len(updated.reward_rules) == 1 and updated.cards[0].network is CardNetwork.MASTERCARD
    assert updated.cards[0].cents_per_point == 1.25 and updated.events[-1].action == "set_reward_rules"
    with pytest.raises(ValueError, match="unknown card"):
        apply_rules(profile, "ghost", [], "x")


# --- updates and removals through chat ---------------------------------------------------------------


def _onboarded() -> UserProfile:
    profile = UserProfile(user_id="u", display_name="u")
    props, questions, _ = propose_changes(
        _extraction(), profile, CHAINS, geocode=lambda q: (47.61, -122.2, "98004, WA")
    )
    return apply_proposals(profile, [p for p in props if not p.needs], "onboarding chat")


def test_updates_and_removals_become_confirmable_proposals():
    profile = _onboarded()
    ext = ProfileExtraction(
        perks=[PerkMention(store="Whole Foods", percent_off=15, reason="employee discount")],
        remove_cards=["costco-anywhere-visa", "ghost-card"],
        remove_memberships=["costco", "walmart_plus"],
        remove_perks=["qfc"],
    )
    props, questions, notes = propose_changes(ext, profile, CHAINS)
    assert [p.summary for p in props] == [
        "Change discount at Whole Foods Market: 20% → 15% off (employee discount)",
        "Remove card: Costco Anywhere Visa",
        "Remove membership: Costco membership",
    ]
    assert any("ghost-card" in n for n in notes) and any("walmart_plus" in n for n in notes)
    assert any("QFC" in n or "qfc" in n for n in notes)
    updated = apply_proposals(profile, props, "onboarding chat")
    assert updated.cards == () and updated.memberships == ("prime",)
    assert [(p.chain_id, p.percent_off) for p in updated.perks] == [
        ("whole_foods", 15.0)
    ]  # replaced, not added
    assert [e.action for e in updated.events][-3:] == ["add_perk", "remove_card", "remove_membership"]


def test_unchanged_facts_are_not_re_proposed():
    profile = _onboarded()
    ext = ProfileExtraction(
        memberships=["prime"],
        perks=[PerkMention(store="Whole Foods", percent_off=20, reason="employee discount")],
    )
    props, questions, notes = propose_changes(ext, profile, CHAINS)
    assert props == [] and any("already have Amazon Prime" in n for n in notes)
    assert any("already have 20% off" in n for n in notes)


def test_extraction_prompt_includes_current_profile_for_updates():
    fake = StructuredFake(ProfileExtraction())
    extract("I cancelled Costco", CHAINS, fake, _onboarded())
    system = fake.calls[0][0].content
    assert "costco-anywhere-visa (Costco Anywhere Visa)" in system and "whole_foods 20%" in system
    assert "REMOVE" in system


def test_removing_a_card_also_removes_its_reward_rules():
    card = Card(card_id="c", name="C", network=CardNetwork.VISA)
    research = CardResearch(
        rules=[
            RuleCandidate(
                applies_to="groceries_or_merchandise",
                scope="base",
                points_per_dollar=1,
                source_url=ISSUER,
                evidence="1x",
            )
        ]
    )
    props, _ = validate_candidates(card, research, [ISSUER], CHAINS)
    profile = apply_rules(
        UserProfile(user_id="u", display_name="u", cards=(card,)), "c", [p.rule for p in props], "research"
    )
    removal, questions, _ = propose_changes(ProfileExtraction(remove_cards=["c"]), profile, CHAINS)
    assert apply_proposals(profile, removal, "chat").reward_rules == ()


def test_same_card_with_different_wording_is_not_added_twice():
    from cartroute.agents.onboarding import find_existing_card

    profile = _onboarded()  # has "Costco Anywhere Visa"
    prime = Card(card_id="amazon-prime-visa", name="Amazon Prime Visa", network=CardNetwork.VISA)
    profile = profile.model_copy(update={"cards": (*profile.cards, prime)})
    assert find_existing_card("Amazon Prime visa card", profile.cards) is prime
    assert find_existing_card("Prime Visa", profile.cards) is prime
    assert find_existing_card("Visa", profile.cards) is None  # too generic to match
    assert find_existing_card("Chase Sapphire Preferred", profile.cards) is None
    ext = ProfileExtraction(
        cards=[
            CardMention(name="Amazon Prime visa card", network="visa"),
            CardMention(name="Costco card", network="visa", existing_card_id="costco-anywhere-visa"),
            CardMention(name="Chase Sapphire Preferred", network="visa"),
            CardMention(name="chase sapphire preferred card", network="visa"),
        ]
    )
    props, questions, notes = propose_changes(ext, profile, CHAINS)
    assert [p.payload["name"] for p in props] == ["Chase Sapphire Preferred"]
    assert sum("already in your profile" in n for n in notes) == 2


def test_questions_about_saved_facts_are_dropped_and_store_question_is_asked():
    prime = Card(card_id="amazon-prime-visa", name="Amazon Prime Visa", network=CardNetwork.VISA)
    profile = UserProfile(user_id="u", display_name="u", cards=(prime,))
    ext = ProfileExtraction(
        perks=[PerkMention(store="Amazon", percent_off=20, reason="employee")],
        questions=["What network is your Amazon Prime Visa on?"],
    )
    props, questions, notes = propose_changes(ext, profile, CHAINS)
    assert props == [] and questions == ["Which store is your employee discount for?"]


@pytest.mark.parametrize(
    ("said", "saved", "same"),
    [
        ("Amazon Prime visa card", "Amazon Prime Visa", True),
        ("costco citi bank card", "Costco Anywhere Visa", True),
        ("Amazon Visa", "Amazon Prime Visa", False),
        ("Chase Freedom Flex", "Chase Freedom", False),
        ("Capital One Savor", "Capital One", False),
        ("Bank of America Customized Cash", "Bank of America Cash Rewards", False),
        ("Chase Sapphire Preferred", "Chase Sapphire Reserve", False),
    ],
)
def test_card_matching_does_not_hide_genuinely_new_cards(said, saved, same):
    from cartroute.agents.onboarding import find_existing_card

    card = Card(card_id=slug(saved), name=saved, network=CardNetwork.VISA)
    assert (find_existing_card(said, [card]) is card) is same


def test_question_about_a_new_longer_card_is_kept():
    saved = Card(card_id="chase-freedom", name="Chase Freedom", network=CardNetwork.VISA)
    profile = UserProfile(user_id="u", display_name="u", cards=(saved,))
    ext = ProfileExtraction(questions=["Is your Chase Freedom Flex a Mastercard?"])
    _, questions, _ = propose_changes(ext, profile, CHAINS)
    assert questions == ["Is your Chase Freedom Flex a Mastercard?"]


def test_merge_keeps_every_extraction_field_including_offers():
    """Regression (live test, Dec 5): offers stated in chat were dropped by merge_extractions."""
    from datetime import date

    from cartroute.agents.onboarding import OfferMention, merge_extractions

    offer = OfferMention(
        card="costco-anywhere-visa",
        store="Safeway",
        percent_back=10,
        max_reward_usd=5,
        valid_until=date(2099, 12, 31),
    )
    a = ProfileExtraction(offers=[offer])
    b = ProfileExtraction(offers=[offer, OfferMention(card="prime-visa", store="QFC", percent_back=5)])
    merged = merge_extractions(a, b)
    assert [(o.card, o.store) for o in merged.offers] == [
        ("costco-anywhere-visa", "Safeway"),
        ("prime-visa", "QFC"),
    ]
    # every field of the schema must be carried by the merge
    full = ProfileExtraction(
        cards=[CardMention(name="X Visa", network="visa")],
        memberships=["costco"],
        home="98004",
        radius_miles=5,
        max_stops=2,
        remove_cards=["a"],
        remove_memberships=["prime"],
        remove_perks=["qfc"],
        offers=[offer],
        questions=["?"],
    )
    out = merge_extractions(full, ProfileExtraction())
    for name in ProfileExtraction.model_fields:
        assert getattr(out, name) == getattr(full, name), name
