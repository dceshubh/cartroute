"""Card offers over time (limited-time, activation, caps, freshness), the used/ignored explanation, and
profile data management (clear, start over, merge duplicates). Demo world data is synthetic."""

from __future__ import annotations

from datetime import date

from cartroute.accounts.explain import explain_card
from cartroute.accounts.maintenance import clear_section, merge_duplicate_cards, start_over
from cartroute.accounts.profile import UserProfile
from cartroute.agents.offers import (
    USER_OFFER_PREFIX,
    CardResearch,
    RuleCandidate,
    apply_rules,
    stale_cards,
    validate_candidates,
)
from cartroute.agents.onboarding import OfferMention, ProfileExtraction, apply_proposals, propose_changes
from cartroute.data.world import DEFAULT_CHAINS, load_chains, load_world
from cartroute.domain.models import Card, CardBenefit, CardNetwork, ItemRequest, Perk, RewardRule
from cartroute.solver.rules import capped_payout, reward_detail
from cartroute.solver.solver import solve
from conftest import DEMO_WORLD

CHAINS = list(load_chains(DEFAULT_CHAINS).values())
BY_ID = {c.chain_id: c for c in CHAINS}
TODAY = date(2026, 11, 29)
SRC = "https://issuer.example/card"
PRIME = Card(card_id="prime-visa", name="Amazon Prime Visa", network=CardNetwork.VISA, rates_checked_on=TODAY)
COSTCO = Card(card_id="costco-visa", name="Costco Anywhere Visa", network=CardNetwork.VISA)


def rule(rule_id: str, card: str, pct: float, **kw) -> RewardRule:
    return RewardRule(rule_id=rule_id, card_id=card, points_per_dollar=pct, source=SRC, **kw)


# --- solver: activation, dates, caps, explanation of the chosen rule -------------------------------------


def test_offers_need_activation_and_valid_dates():
    wf = BY_ID["whole_foods"]
    rules = [
        rule("base", "prime-visa", 1, is_base=True),
        rule(
            "wf-offer",
            "prime-visa",
            10,
            chain_id="whole_foods",
            offer=True,
            needs_activation=True,
            valid_until=date(2026, 12, 31),
        ),
    ]
    assert reward_detail(PRIME, wf, rules, TODAY)[1].rule_id == "base"  # not activated yet
    rules[1] = rules[1].model_copy(update={"activated": True})
    rate, used = reward_detail(PRIME, wf, rules, TODAY)
    assert used.rule_id == "wf-offer" and abs(rate - 0.10) < 1e-9
    assert reward_detail(PRIME, wf, rules, date(2027, 1, 1))[1].rule_id == "base"  # expired


def test_plan_reports_the_rule_used_and_applies_an_offer_cap():
    world = load_world(DEMO_WORLD)
    ctx = world.context()
    capped = rule("wf-offer", "prime-visa", 10, chain_id="whole_foods", offer=True, max_reward_usd=0.5)
    profile = UserProfile(
        user_id="u",
        display_name="u",
        cards=(PRIME,),
        reward_rules=(capped,),
        home_lat=world.profile.home_lat,
        home_lon=world.profile.home_lon,
    )
    items = (ItemRequest(item_id="p", label="paneer", acceptable_product_ids=("paneer-14oz",), quantity=2),)
    req = profile.plan_request(items, TODAY, allowed_chain_ids=("whole_foods",), max_stops=1)
    plan = solve(req, profile.personalise(ctx))
    stop = plan.stops[0]
    assert stop.reward_rule_id == "wf-offer" and stop.reward_capped and stop.rewards == 0.5
    assert abs(plan.net_cost - (plan.item_cost - plan.discounts - plan.rewards)) < 0.005
    assert any("capped" in n for n in plan.notes)


# --- research: limited-time offers, expiry, freshness, user offers survive a refresh ----------------------


def test_research_keeps_live_offers_and_drops_ended_ones():
    research = CardResearch(
        rules=[
            RuleCandidate(
                scope="chain",
                applies_to="groceries_or_merchandise",
                chain_id="safeway",
                points_per_dollar=5,
                limited_time=True,
                needs_activation=True,
                max_reward_usd=25,
                valid_until=date(2026, 12, 31),
                source_url=SRC,
                evidence="5% at Safeway through Dec 31",
            ),
            RuleCandidate(
                scope="chain",
                applies_to="groceries_or_merchandise",
                chain_id="target",
                points_per_dollar=5,
                limited_time=True,
                valid_until=date(2026, 9, 30),
                source_url=SRC,
                evidence="Q3 only",
            ),
        ]
    )
    props, dropped = validate_candidates(PRIME, research, [SRC], CHAINS, TODAY)
    [p] = props
    assert p.rule.offer and p.rule.needs_activation and not p.rule.activated and p.rule.max_reward_usd == 25
    assert p.rule.rule_id.endswith("-until-2026-12-31-offer")
    assert any("ended 2026-09-30" in d for d in dropped)


def test_refresh_records_date_and_keeps_offers_the_user_reported():
    mine = rule(f"{USER_OFFER_PREFIX}prime-visa-safeway", "prime-visa", 10, chain_id="safeway", offer=True)
    old = rule("prime-visa-base", "prime-visa", 1, is_base=True)
    profile = UserProfile(user_id="u", display_name="u", cards=(PRIME, COSTCO), reward_rules=(mine, old))
    assert stale_cards(profile, TODAY) == [COSTCO]  # never checked
    assert stale_cards(profile, date(2026, 12, 15)) == [PRIME, COSTCO]  # older than a week
    new = rule("prime-visa-chain-whole-foods", "prime-visa", 5, chain_id="whole_foods")
    updated = apply_rules(profile, "prime-visa", [new], "research", today=TODAY)
    assert {r.rule_id for r in updated.reward_rules} == {mine.rule_id, new.rule_id}
    assert updated.cards[0].rates_checked_on == TODAY


def test_chat_reported_offer_becomes_an_activated_capped_rule():
    profile = UserProfile(user_id="u", display_name="u", cards=(PRIME,))
    ext = ProfileExtraction(
        offers=[
            OfferMention(
                card="Prime Visa",
                store="Safeway",
                percent_back=10,
                max_reward_usd=5,
                valid_until=date(2099, 12, 31),
            ),
            OfferMention(card="Apple Card", store="Safeway", percent_back=3),  # unknown card → question
            OfferMention(card="Prime Visa", store="Target", percent_back=40),  # implausible
        ]
    )
    props, questions, notes = propose_changes(ext, profile, CHAINS)
    assert [p.kind for p in props] == ["add_offer"]
    assert questions == ["Which of your cards is the Safeway offer on?"]
    assert any("40% back looks wrong" in n for n in notes)
    updated = apply_proposals(profile, props, "assistant chat")
    [r] = updated.reward_rules
    assert r.rule_id.startswith(USER_OFFER_PREFIX) and r.activated and r.max_reward_usd == 5 and r.offer


# --- explanation ---------------------------------------------------------------------------------------


def test_explain_sorts_offers_into_used_on_hold_and_ignored():
    rules = (
        rule("wf-prime", "prime-visa", 5, chain_id="whole_foods", requires_membership="prime"),
        rule("base", "prime-visa", 1, is_base=True),
        rule("offer", "prime-visa", 10, chain_id="safeway", offer=True, needs_activation=True),
    )
    benefits = (
        CardBenefit(card_id="prime-visa", title="Gas at Costco", rate="2%", applies_to="gas", source=SRC),
        CardBenefit(
            card_id="prime-visa", title="All other purchases", rate="1%", applies_to="other", source=SRC
        ),
        CardBenefit(card_id="prime-visa", title="Old research", rate="3%", source=SRC),
    )
    profile = UserProfile(
        user_id="u", display_name="u", cards=(PRIME,), reward_rules=rules, card_benefits=benefits
    )
    ex = explain_card(profile, PRIME, CHAINS, TODAY)
    assert [o.title for o in ex.used] == ["1% back at everything else"]
    assert {o.detail for o in ex.on_hold} == {
        "needs Prime, which isn't in your profile",
        "needs activation in your card app; tell me in chat once it's activated",
    }
    reasons = {o.title.split(":")[0]: o.detail for o in ex.ignored}
    assert reasons == {
        "Gas at Costco": "fuel isn't part of a grocery trip (yet)",
        "Old research": "researched before categories were tracked; refresh rates",
    }  # "All other purchases" is the base rule, shown as used, not ignored
    with_prime = profile.model_copy(update={"memberships": ("prime",)})
    assert len(explain_card(with_prime, PRIME, CHAINS, TODAY).used) == 2


# --- data management -------------------------------------------------------------------------------------


def test_clear_sections_start_over_and_merge_duplicates():
    dup = Card(card_id="amazon-prime-visa-card", name="amazon prime visa card", network=CardNetwork.VISA)
    profile = UserProfile(
        user_id="u",
        display_name="Alex",
        cards=(PRIME, dup, COSTCO),
        memberships=("prime",),
        reward_rules=(
            rule("a", "prime-visa", 1, is_base=True),
            rule("b", dup.card_id, 1, is_base=True),
            rule("c", dup.card_id, 5, chain_id="whole_foods"),
        ),
        perks=(Perk(perk_id="wf", name="employee", chain_id="whole_foods", percent_off=20, source="chat"),),
        home_lat=47.6,
        home_lon=-122.2,
        home_label="98004",
        max_stops=2,
    )
    merged, changes = merge_duplicate_cards(profile, "test")
    assert [c.card_id for c in merged.cards] == [
        "amazon-prime-visa-card",
        "costco-visa",
    ]  # kept the richer one
    assert merged.cards[0].name == "Amazon Prime Visa Card"  # lower-case name tidied
    assert {r.rule_id for r in merged.reward_rules} == {"b", "c"}
    assert changes[0] == "Amazon Prime Visa → amazon prime visa card"
    assert merge_duplicate_cards(merged, "test")[1] == []

    no_cards = clear_section(profile, "cards", "test")
    assert no_cards.cards == () and no_cards.reward_rules == () and no_cards.perks == profile.perks
    assert clear_section(profile, "preferences", "test").max_stops == 3
    assert not clear_section(profile, "home", "test").has_home
    fresh = start_over(profile, "test")
    assert fresh.cards == () and fresh.perks == () and fresh.memberships == () and not fresh.has_home
    assert fresh.display_name == "Alex" and fresh.events[-1].action == "start_over"


# --- regressions from the independent review ----------------------------------------------------------


def test_cap_aware_card_choice_and_one_cap_per_offer_across_stops():
    wf, safeway = BY_ID["whole_foods"], BY_ID["safeway"]
    other = Card(card_id="zz-card", name="Other Visa", network=CardNetwork.VISA)
    rules = [
        rule("tiny-cap", "prime-visa", 10, merchant_category="grocery", max_reward_usd=0.5),
        rule("plain-5", "zz-card", 5, merchant_category="grocery"),
    ]
    used: dict = {}
    # $20 spend: 10% capped at $0.50 loses to an uncapped 5% ($1.00).
    assert capped_payout(wf, [PRIME, other], rules, TODAY, frozenset(), 20.0, used)[0] == "zz-card"
    # $4 spend: the capped offer pays $0.40, then only $0.10 of its cap is left for the next stop.
    assert capped_payout(wf, [PRIME], rules, TODAY, frozenset(), 4.0, used)[3] == 0.4
    assert capped_payout(safeway, [PRIME], rules, TODAY, frozenset(), 4.0, used)[3] == 0.1
    assert used == {"tiny-cap": 0.5}


def test_reported_offer_keeps_its_cash_value_when_point_value_changes():
    points = Card(
        card_id="sapphire", name="Chase Sapphire Preferred", network=CardNetwork.VISA, cents_per_point=1.0
    )
    offer = rule(f"{USER_OFFER_PREFIX}sapphire-safeway", "sapphire", 10, chain_id="safeway", offer=True)
    profile = UserProfile(user_id="u", display_name="u", cards=(points,), reward_rules=(offer,))
    updated = apply_rules(profile, "sapphire", [], "research", cents_per_point=1.25, today=TODAY)
    [kept] = updated.reward_rules
    rate, _ = reward_detail(updated.cards[0], BY_ID["safeway"], [kept], TODAY)
    assert abs(rate - 0.10) < 1e-9


def test_merging_duplicates_moves_reported_offers_to_the_kept_card():
    dup = Card(card_id="prime-visa-card", name="Prime Visa card", network=CardNetwork.VISA)
    profile = UserProfile(
        user_id="u",
        display_name="u",
        cards=(PRIME, dup),
        reward_rules=(
            rule("a", "prime-visa", 1, is_base=True),
            rule("b", "prime-visa", 5, chain_id="whole_foods"),
            rule(f"{USER_OFFER_PREFIX}dup-safeway", "prime-visa-card", 10, chain_id="safeway"),
        ),
    )
    merged, _ = merge_duplicate_cards(profile, "test")
    assert [c.card_id for c in merged.cards] == ["prime-visa"]
    moved = next(r for r in merged.reward_rules if r.rule_id.startswith(USER_OFFER_PREFIX))
    assert moved.card_id == "prime-visa"


def test_dated_rate_never_replaces_the_standing_rate():
    base = dict(
        scope="chain",
        applies_to="groceries_or_merchandise",
        chain_id="whole_foods",
        source_url=SRC,
        evidence="x",
    )
    research = CardResearch(
        rules=[
            RuleCandidate(points_per_dollar=5, **base),
            RuleCandidate(points_per_dollar=10, valid_until=date(2026, 12, 31), **base),
        ]
    )
    props, dropped = validate_candidates(PRIME, research, [SRC], CHAINS, TODAY)
    assert len(props) == 2 and not dropped


def test_online_only_and_new_account_rates_never_become_in_store_rules():
    base = dict(applies_to="groceries_or_merchandise", source_url=SRC, evidence="x")
    research = CardResearch(
        rules=[
            RuleCandidate(
                scope="category", category="grocery", points_per_dollar=3, channel="online_only", **base
            ),
            RuleCandidate(scope="base", points_per_dollar=4, eligibility="new_accounts_only", **base),
            RuleCandidate(
                scope="chain", chain_id="safeway", points_per_dollar=5, eligibility="targeted", **base
            ),
            RuleCandidate(scope="base", points_per_dollar=1, **base),
        ]
    )
    props, dropped = validate_candidates(PRIME, research, [SRC], CHAINS, TODAY)
    assert [(p.rule.points_per_dollar, p.rule.needs_activation) for p in props] == [(5, True), (1, False)]
    assert any("online orders only" in d for d in dropped) and any("newly opened" in d for d in dropped)


def test_card_eval_scores_effective_in_store_rates():
    from cartroute.evals.card_research import cases, load_gold, score

    gold = load_gold()
    assert gold["synthetic"] is False and len(cases(gold)) == 33
    cards = [
        Card(card_id=c["card_id"], name=c["name"], network=CardNetwork(c["network"])) for c in gold["cards"]
    ]
    perfect = [
        rule("pv-wf", "amazon-prime-visa", 5, chain_id="whole_foods", requires_membership="prime"),
        rule("pv-wf3", "amazon-prime-visa", 3, chain_id="whole_foods"),
        rule("pv-base", "amazon-prime-visa", 1, is_base=True),
        rule("cv-costco", "costco-anywhere-visa", 2, chain_id="costco"),
        rule("cv-base", "costco-anywhere-visa", 1, is_base=True),
        rule("ac-ap", "apple-card", 2, is_base=True, payment_method="apple_pay"),
        rule("ac-base", "apple-card", 1, is_base=True),
        rule("csp-base", "chase-sapphire-preferred", 1, is_base=True),
    ]
    rows = score(gold, cards, perfect, BY_ID, TODAY)
    assert all(r["correct"] for r in rows), [r for r in rows if not r["correct"]]
    wrong = [*perfect, rule("csp-grocery", "chase-sapphire-preferred", 3, merchant_category="grocery")]
    bad = [r for r in score(gold, cards, wrong, BY_ID, TODAY) if not r["correct"]]
    assert {r["chain_id"] for r in bad} == {"whole_foods", "safeway", "qfc", "fred_meyer", "trader_joes"}
