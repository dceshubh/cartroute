from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from cartroute.domain.models import Card, CardNetwork, CardType, Chain, RewardRule
from cartroute.solver.rules import best_card, can_shop_at, card_accepted, effective_pack_price, reward_rate
from cartroute.solver.travel import best_round_trip, haversine_miles
from conftest import CLUB, GROCERY, flat_distance, price

D = date(2026, 11, 29)


def rule(rid, card, ppd, **kw):
    return RewardRule(rule_id=rid, card_id=card, points_per_dollar=ppd, source="test", **kw)


# --- acceptance & membership -------------------------------------------------------------


def test_club_accepts_only_visa_credit(visa, amex):
    assert card_accepted(visa, CLUB)
    assert not card_accepted(amex, CLUB)


def test_debit_accepted_when_chain_accepts_debit():
    debit_mc = Card(card_id="d", name="Debit", network=CardNetwork.MASTERCARD, card_type=CardType.DEBIT)
    assert card_accepted(debit_mc, CLUB)
    no_debit = Chain(chain_id="x", name="X", accepts_debit=False)
    assert not card_accepted(debit_mc, no_debit)


def test_membership_gate():
    assert not can_shop_at(CLUB, frozenset())
    assert can_shop_at(CLUB, frozenset({"club"}))
    assert can_shop_at(GROCERY, frozenset())


# --- rewards --------------------------------------------------------------------------------


def test_category_rule_beats_base(amex):
    rules = [rule("base", "amex1", 1, is_base=True), rule("groc", "amex1", 4, merchant_category="grocery")]
    assert reward_rate(amex, GROCERY, rules, D) == pytest.approx(0.04)
    assert reward_rate(amex, CLUB, rules, D) == pytest.approx(0.01)  # club is not "grocery"


def test_excluded_chain_falls_back_to_base(amex):
    rules = [
        rule("base", "amex1", 1, is_base=True),
        rule("groc", "amex1", 4, merchant_category="grocery", exclude_chains=("g",)),
    ]
    assert reward_rate(amex, GROCERY, rules, D) == pytest.approx(0.01)


def test_points_valued_with_cents_per_point():
    card = Card(card_id="pts", name="Points", network=CardNetwork.AMEX, cents_per_point=1.5)
    assert reward_rate(card, GROCERY, [rule("r", "pts", 4, merchant_category="grocery")], D) == pytest.approx(
        0.06
    )


def test_expired_rule_ignored(visa):
    rules = [
        rule("promo", "visa1", 5, chain_id="g", valid_until=D - timedelta(days=1)),
        rule("base", "visa1", 1, is_base=True),
    ]
    assert reward_rate(visa, GROCERY, rules, D) == pytest.approx(0.01)
    rules2 = [rule("future", "visa1", 5, chain_id="g", valid_from=D + timedelta(days=1))]
    assert reward_rate(visa, GROCERY, rules2, D) == 0.0


def test_best_card_respects_acceptance(visa, amex):
    rules = [rule("a", "amex1", 6, chain_id="club"), rule("v", "visa1", 2, chain_id="club")]
    assert best_card(CLUB, [visa, amex], rules, D) == ("visa1", pytest.approx(0.02))
    assert best_card(CLUB, [amex], rules, D) == (None, 0.0)


def test_reward_rule_requires_exactly_one_scope():
    with pytest.raises(ValidationError):
        RewardRule(rule_id="bad", card_id="c", points_per_dollar=1, source="t")
    with pytest.raises(ValidationError):
        RewardRule(rule_id="bad", card_id="c", points_per_dollar=1, source="t", is_base=True, chain_id="g")


# --- effective price ----------------------------------------------------------------------


def test_effective_price_uses_promo_and_member_price_only_with_membership():
    obs = price("p", "s", 10.0, promo_price=9.0, member_price=8.0, member_program="prime")
    assert effective_pack_price(obs, frozenset()) == 9.0
    assert effective_pack_price(obs, frozenset({"prime"})) == 8.0


def test_member_fields_must_come_together():
    with pytest.raises(ValidationError):
        price("p", "s", 10.0, member_price=8.0)


def test_price_must_be_positive():
    with pytest.raises(ValidationError):
        price("p", "s", 0.0)


# --- travel -----------------------------------------------------------------------------------


def test_haversine_one_degree_latitude():
    # One degree of latitude on a sphere of radius 3958.76 mi = 2πR/360 ≈ 69.09 mi.
    assert haversine_miles((47.0, -122.0), (48.0, -122.0)) == pytest.approx(69.093, abs=0.01)
    assert haversine_miles((47.6, -122.2), (47.6, -122.2)) == 0.0


def test_round_trip_picks_shortest_order():
    # Square: visiting corners in perimeter order costs 20; the crossing order costs 30.
    home = (0.0, 0.0)
    stops = [("n", (0.0, 5.0)), ("e", (5.0, 0.0)), ("ne", (5.0, 5.0))]
    miles, order = best_round_trip(home, stops, flat_distance)
    assert miles == pytest.approx(20.0)
    assert order == ("e", "ne", "n")  # deterministic tie-break: lexicographically smallest


def test_round_trip_empty():
    assert best_round_trip((0, 0), [], flat_distance) == (0.0, ())


def test_rule_validity_dates_are_inclusive(visa):
    rules = [rule("r", "visa1", 3, chain_id="g", valid_from=D, valid_until=D)]
    assert reward_rate(visa, GROCERY, rules, D) == pytest.approx(0.03)


def test_best_card_tie_breaks_on_card_id():
    a = Card(card_id="a-card", name="A", network=CardNetwork.VISA)
    b = Card(card_id="b-card", name="B", network=CardNetwork.VISA)
    rules = [rule("ra", "a-card", 2, is_base=True), rule("rb", "b-card", 2, is_base=True)]
    assert best_card(GROCERY, [b, a], rules, D)[0] == "a-card"


def test_implausible_reward_rate_rejected():
    from cartroute.solver.rules import ImplausibleRewardRate

    card = Card(card_id="x", name="X", network=CardNetwork.VISA, cents_per_point=1.5)
    with pytest.raises(ImplausibleRewardRate):
        reward_rate(card, GROCERY, [rule("typo", "x", 80, is_base=True)], D)


def test_road_estimate_applies_factor():
    from cartroute.solver.travel import road_estimate

    a, b = (47.0, -122.0), (48.0, -122.0)
    assert road_estimate(1.3)(a, b) == pytest.approx(1.3 * haversine_miles(a, b))


def test_promo_validity_window():
    obs = price("p", "s", 10.0, promo_price=7.0, promo_valid_until=D)
    assert effective_pack_price(obs, frozenset(), D) == 7.0
    assert effective_pack_price(obs, frozenset(), D + timedelta(days=1)) == 10.0
