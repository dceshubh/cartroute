import random
from datetime import timedelta

import pytest

from cartroute.domain.models import Card, CardNetwork, Perk, PlanStatus, RewardRule
from cartroute.solver.context import select_observations
from cartroute.solver.solver import solve
from cartroute.solver.verify import brute_force_objective, milp_objective
from conftest import CLUB, D0, GROCERY, GROCERY2, T0, context, item, price, product, request, store

S1 = store("s1", "g", 0.0, 1.0)
S2 = store("s2", "h", 1.0, 0.0)
CL = store("club1", "club", 0.0, 2.0)


def home_req(items, **kw):
    kw.setdefault("home_lat", 0.0)
    kw.setdefault("home_lon", 0.0)
    return request(items, **kw)


# --- hand-computed cases -----------------------------------------------------------------------


def test_split_across_two_stores_when_free_to_travel():
    ctx = context(
        [S1, S2], [price("a", "s1", 1.0), price("a", "s2", 2.0), price("b", "s1", 5.0), price("b", "s2", 3.0)]
    )
    plan = solve(home_req([item("a"), item("b")]), ctx)
    assert plan.status is PlanStatus.OPTIMAL
    assert {s.store_id for s in plan.stops} == {"s1", "s2"}
    assert plan.item_cost == pytest.approx(4.0)


def test_stop_penalty_consolidates_to_one_store():
    ctx = context(
        [S1, S2], [price("a", "s1", 1.0), price("a", "s2", 2.0), price("b", "s1", 5.0), price("b", "s2", 3.0)]
    )
    plan = solve(home_req([item("a"), item("b")], stop_penalty_usd=10.0), ctx)
    assert [s.store_id for s in plan.stops] == ["s2"]  # 2+3=5 beats 1+5=6
    assert plan.objective == pytest.approx(15.0)


def test_max_stops_limits_split():
    ctx = context(
        [S1, S2], [price("a", "s1", 1.0), price("a", "s2", 2.0), price("b", "s1", 5.0), price("b", "s2", 3.0)]
    )
    plan = solve(home_req([item("a"), item("b")], max_stops=1), ctx)
    assert len(plan.stops) == 1


def test_travel_cost_uses_round_trip_miles():
    ctx = context([S1], [price("a", "s1", 1.0)])
    plan = solve(home_req([item("a")], mile_cost_usd=1.0), ctx)
    assert plan.travel_miles == pytest.approx(2.0)  # 0→(0,1)→0 manhattan
    assert plan.objective == pytest.approx(3.0)


def test_card_rewards_change_store_choice(visa):
    rules = [RewardRule(rule_id="r", card_id="visa1", chain_id="h", points_per_dollar=10, source="t")]
    ctx = context([S1, S2], [price("a", "s1", 10.0), price("a", "s2", 10.5)], cards=[visa], rules=rules)
    plan = solve(home_req([item("a")], max_stops=1), ctx)
    assert plan.stops[0].store_id == "s2"  # 10.5 × 0.90 = 9.45 < 10
    assert plan.stops[0].card_id == "visa1"
    assert plan.net_cost == pytest.approx(9.45)


def test_membership_required_store_excluded_without_membership():
    ctx = context([S1, CL], [price("a", "s1", 5.0), price("a", "club1", 1.0)])
    plan = solve(home_req([item("a")]), ctx)
    assert [s.store_id for s in plan.stops] == ["s1"]
    assert any("membership" in n for n in plan.notes)
    ctx2 = context([S1, CL], [price("a", "s1", 5.0), price("a", "club1", 1.0)], memberships={"club"})
    assert [s.store_id for s in solve(home_req([item("a")]), ctx2).stops] == ["club1"]


def test_club_with_amex_only_gets_no_reward(amex):
    rules = [RewardRule(rule_id="r", card_id="amex1", is_base=True, points_per_dollar=5, source="t")]
    ctx = context([CL], [price("a", "club1", 10.0)], cards=[amex], rules=rules, memberships={"club"})
    stop = solve(home_req([item("a")]), ctx).stops[0]
    assert stop.card_id is None and stop.rewards == 0.0


def test_pack_size_requires_bulk_ok():
    ctx = context([S1, S2], [price("milk", "s1", 9.0, pack=3), price("milk", "s2", 4.0)])
    plan = solve(home_req([item("milk", qty=1)]), ctx)
    assert plan.stops[0].store_id == "s2"  # 3-pack not allowed for qty 1
    plan_bulk = solve(home_req([item("milk", qty=1, bulk_ok=True)]), ctx)
    assert plan_bulk.item_cost == pytest.approx(4.0)  # still cheaper single
    plan3 = solve(home_req([item("milk", qty=3)]), ctx)
    assert plan3.stops[0].store_id == "s1" and plan3.item_cost == pytest.approx(9.0)  # 9 < 12


def test_packs_rounded_up_with_bulk_ok():
    ctx = context([S1], [price("eggs", "s1", 7.0, pack=2)])
    plan = solve(home_req([item("eggs", qty=3, bulk_ok=True)]), ctx)
    line = plan.stops[0].lines[0]
    assert line.packs == 2 and plan.item_cost == pytest.approx(14.0)


def test_acceptable_products_pick_cheapest_variant():
    ctx = context([S1], [price("brandA", "s1", 5.0), price("brandB", "s1", 4.0)])
    plan = solve(home_req([item("milk", "brandA", "brandB")]), ctx)
    assert plan.stops[0].lines[0].product_id == "brandB"


def test_unavailable_items_reported_and_rest_planned():
    ctx = context([S1], [price("a", "s1", 1.0)], products=None)
    plan = solve(home_req([item("a"), item("ghost")]), ctx)
    assert plan.status is PlanStatus.OPTIMAL
    assert plan.unavailable_item_ids == ("ghost",)


def test_all_unavailable_is_infeasible():
    ctx = context([S1], [price("a", "s1", 1.0)])
    assert solve(home_req([item("ghost")]), ctx).status is PlanStatus.INFEASIBLE


def test_radius_excludes_far_store():
    far = store("far", "h", 50.0, 50.0)
    ctx = context([S1, far], [price("a", "s1", 5.0), price("a", "far", 1.0)])
    assert solve(home_req([item("a")], radius_miles=10), ctx).stops[0].store_id == "s1"


def test_banned_and_allowed_chains():
    ctx = context([S1, S2], [price("a", "s1", 1.0), price("a", "s2", 2.0)])
    assert solve(home_req([item("a")], banned_store_ids=("s1",)), ctx).stops[0].store_id == "s2"
    assert solve(home_req([item("a")], allowed_chain_ids=("h",)), ctx).stops[0].store_id == "s2"


def test_required_store_is_visited_even_if_unused():
    ctx = context([S1, S2], [price("a", "s1", 1.0)])
    plan = solve(home_req([item("a")], required_store_ids=("s2",), max_stops=2), ctx)
    assert {s.store_id for s in plan.stops} == {"s1", "s2"}


def test_required_store_not_eligible_is_infeasible():
    ctx = context([S1, CL], [price("a", "s1", 1.0)])
    plan = solve(home_req([item("a")], required_store_ids=("club1",)), ctx)
    assert plan.status is PlanStatus.INFEASIBLE


def test_items_split_across_more_stores_than_allowed_is_infeasible():
    ctx = context([S1, S2], [price("a", "s1", 1.0), price("b", "s2", 1.0)])
    plan = solve(home_req([item("a"), item("b")], max_stops=1), ctx)
    assert plan.status is PlanStatus.INFEASIBLE


def test_skip_penalty_allows_skipping_expensive_item():
    ctx = context([S1, S2], [price("a", "s1", 1.0), price("b", "s2", 50.0)])
    plan = solve(home_req([item("a"), item("b")], max_stops=1, skip_penalty_usd=10.0), ctx)
    assert plan.status is PlanStatus.OPTIMAL and plan.skipped_item_ids == ("b",)
    assert plan.objective == pytest.approx(11.0)


def test_online_only_price_loses_to_in_store_price():
    rows = (
        price("a", "s1", 3.0, online_only=True, captured_at=T0 + timedelta(days=1)),
        price("a", "s1", 5.0, captured_at=T0),
    )
    sel = select_observations(rows)
    assert [o.price for o in sel[("a", "s1")]] == [5.0]


def test_latest_observation_wins_per_pack_size():
    rows = (
        price("a", "s1", 3.0, captured_at=T0),
        price("a", "s1", 4.0, captured_at=T0 + timedelta(days=2)),
        price("a", "s1", 7.0, pack=2, captured_at=T0),
    )
    sel = select_observations(rows)
    assert sorted((o.pack_qty, o.price) for o in sel[("a", "s1")]) == [(1, 4.0), (2, 7.0)]


def test_plan_totals_are_consistent():
    ctx = context([S1, S2], [price("a", "s1", 1.25), price("b", "s2", 2.5)])
    plan = solve(home_req([item("a"), item("b")]), ctx)
    assert plan.item_cost == pytest.approx(sum(s.subtotal for s in plan.stops))
    assert plan.net_cost == pytest.approx(plan.item_cost - plan.rewards)


# --- randomized agreement with independent checks ---------------------------------------------


def _random_instance(seed: int):
    rng = random.Random(seed)
    chains = [GROCERY, GROCERY2, CLUB]
    n_stores, n_items = rng.randint(2, 5), rng.randint(1, 4)
    stores = [
        store(f"s{i}", rng.choice(["g", "h", "club"]), rng.uniform(-3, 3), rng.uniform(-3, 3))
        for i in range(n_stores)
    ]
    products = [f"p{j}" for j in range(n_items + 2)]
    rows = []
    for s in stores:
        for p in products:
            if rng.random() < 0.6:
                kw = {}
                if rng.random() < 0.3:
                    kw["promo_price"] = round(rng.uniform(1, 9), 2)
                if rng.random() < 0.2:
                    kw["member_price"], kw["member_program"] = round(rng.uniform(1, 9), 2), "prime"
                if rng.random() < 0.15:
                    kw["online_only"] = True
                rows.append(
                    price(p, s.store_id, round(rng.uniform(1, 12), 2), pack=rng.choice([1, 1, 2, 3]), **kw)
                )
    items = []
    for j in range(n_items):
        acc = tuple(rng.sample(products, rng.randint(1, 2)))
        items.append(item(f"i{j}", *acc, qty=rng.randint(1, 3), bulk_ok=rng.random() < 0.5))
    cards = [
        Card(card_id="v", name="v", network=CardNetwork.VISA),
        Card(card_id="a", name="a", network=CardNetwork.AMEX, cents_per_point=rng.choice([1.0, 1.5])),
    ]
    rules = [
        RewardRule(rule_id="vb", card_id="v", is_base=True, points_per_dollar=1, source="t"),
        RewardRule(rule_id="vc", card_id="v", chain_id="club", points_per_dollar=2, source="t"),
        RewardRule(
            rule_id="ag",
            card_id="a",
            merchant_category="grocery",
            points_per_dollar=rng.randint(2, 6),
            source="t",
        ),
    ]
    ctx = context(
        stores,
        rows,
        products={p: product(p) for p in products},
        chains=chains,
        cards=cards,
        rules=rules,
        memberships=rng.choice([set(), {"club"}, {"club", "prime"}]),
        perks=[
            Perk(
                perk_id="emp",
                name="employee",
                chain_id=rng.choice(["g", "h"]),
                percent_off=rng.choice([10, 20]),
                source="t",
            ),
            Perk(
                perk_id="mem",
                name="member",
                chain_id="club",
                percent_off=5,
                requires_membership="prime",
                source="t",
            ),
        ][: rng.choice([0, 1, 2])],
    )
    req = home_req(
        items,
        max_stops=rng.randint(1, 3),
        radius_miles=rng.choice([3.0, 100.0]),
        stop_penalty_usd=rng.choice([0.0, 2.0, 5.0]),
        mile_cost_usd=rng.choice([0.0, 0.5, 1.0]),
        skip_penalty_usd=rng.choice([None, None, 6.0]),
        required_store_ids=(stores[0].store_id,) if rng.random() < 0.15 else (),
    )
    return req, ctx


@pytest.mark.parametrize("seed", range(300))
def test_solver_matches_brute_force(seed):
    req, ctx = _random_instance(seed)
    plan = solve(req, ctx)
    bf = brute_force_objective(req, ctx)
    if bf is None:
        assert plan.status is PlanStatus.INFEASIBLE
    else:
        assert plan.status is PlanStatus.OPTIMAL
        assert plan.objective == pytest.approx(bf, abs=1e-5)


@pytest.mark.parametrize("seed", range(0, 300, 3))
def test_solver_matches_milp_without_travel(seed):
    req, ctx = _random_instance(seed)
    req = req.model_copy(update={"mile_cost_usd": 0.0})
    plan, m = solve(req, ctx), milp_objective(req, ctx)
    if m is None:
        assert plan.status is PlanStatus.INFEASIBLE
    else:
        assert plan.objective == pytest.approx(m, abs=1e-5)


def test_random_instances_cover_interesting_cases():
    """Guard against a generator that only produces trivial instances."""
    multi_stop = infeasible = skipped = rewarded = 0
    for seed in range(300):
        req, ctx = _random_instance(seed)
        p = solve(req, ctx)
        multi_stop += len(p.stops) >= 2
        infeasible += p.status is PlanStatus.INFEASIBLE
        skipped += bool(p.skipped_item_ids)
        rewarded += p.rewards > 0
    assert multi_stop >= 30 and infeasible >= 5 and skipped >= 5 and rewarded >= 100, (
        multi_stop,
        infeasible,
        skipped,
        rewarded,
    )


# --- regressions from the adversarial review ---------------------------------------------------


def test_duplicate_required_stores_are_deduplicated():
    ctx = context([S1, S2], [price("x", "s1", 10.0), price("y", "s1", 9.0), price("y", "s2", 1.0)])
    req = home_req([item("x"), item("y")], required_store_ids=("s1", "s1", "s1"), max_stops=2)
    assert req.required_store_ids == ("s1",)
    plan = solve(req, ctx)
    assert plan.objective == pytest.approx(11.0) == pytest.approx(brute_force_objective(req, ctx))


def test_banned_and_required_conflict_rejected():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="both banned and required"):
        home_req([item("a")], banned_store_ids=("s1",), required_store_ids=("s1",))


def test_empty_chain_filter_rejected():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="at least one chain"):
        home_req([item("a")], allowed_chain_ids=())


def test_mixed_naive_and_aware_timestamps_do_not_crash():
    from datetime import datetime

    naive = price("a", "s1", 3.0, captured_at=datetime(2026, 11, 29, 12, 0))
    aware = price("a", "s1", 2.0, captured_at=T0 + timedelta(hours=1))
    assert naive.captured_at.tzinfo is not None
    assert [o.price for o in select_observations((naive, aware))[("a", "s1")]] == [2.0]


def test_mixes_pack_sizes_for_one_item():
    ctx = context([S1], [price("a", "s1", 3.0, pack=2), price("a", "s1", 2.0, pack=1)])
    plan = solve(home_req([item("a", qty=3)]), ctx)
    assert plan.item_cost == pytest.approx(5.0)  # 2-pack + single, not 3 singles ($6)
    assert sorted((ln.pack_qty, ln.packs) for ln in plan.stops[0].lines) == [(1, 1), (2, 1)]


def test_mixes_interchangeable_products():
    ctx = context([S1], [price("A", "s1", 2.0, pack=2), price("B", "s1", 1.5)])
    plan = solve(home_req([item("milk", "A", "B", qty=3)]), ctx)
    assert plan.item_cost == pytest.approx(3.5)


def test_bulk_ok_buys_more_only_when_cheaper():
    ctx = context([S1], [price("a", "s1", 4.0, pack=3), price("a", "s1", 1.5)])
    assert solve(home_req([item("a", qty=2, bulk_ok=True)]), ctx).item_cost == pytest.approx(3.0)
    assert solve(home_req([item("a", qty=2)]), ctx).item_cost == pytest.approx(3.0)
    ctx2 = context([S1], [price("a", "s1", 2.5, pack=3), price("a", "s1", 1.5)])
    assert solve(home_req([item("a", qty=2, bulk_ok=True)]), ctx2).item_cost == pytest.approx(2.5)


def test_acceptable_products_must_share_size():
    from cartroute.domain.models import Product, Unit

    prods = {
        "half": product("half"),
        "gal": Product(product_id="gal", name="gal", category="m", size=2, unit=Unit.EACH),
    }
    ctx = context([S1], [price("half", "s1", 3.0), price("gal", "s1", 4.0)], products=prods)
    with pytest.raises(ValueError, match="different sizes"):
        solve(home_req([item("milk", "half", "gal")]), ctx)


def test_online_only_rule_applies_per_pack_size_and_ties_are_deterministic():
    rows = (
        price("a", "s1", 3.0, captured_at=T0),
        price("a", "s1", 20.0, pack=24, online_only=True, captured_at=T0),
    )
    assert sorted(o.pack_qty for o in select_observations(rows)[("a", "s1")]) == [1, 24]
    x, y = price("b", "s1", 3.0, source_ref="x"), price("b", "s1", 2.0, source_ref="y")
    assert select_observations((x, y))[("b", "s1")] == select_observations((y, x))[("b", "s1")]


def test_radius_is_straight_line_inclusive_and_travel_uses_road_estimate():
    from cartroute.domain.models import Chain
    from cartroute.solver.context import ShoppingContext
    from cartroute.solver.travel import haversine_miles

    st = store("s", "g", 47.0 + 8.5 / 69.093, -122.0)  # 8.5 mi north; road estimate ≈ 11 mi
    ctx = ShoppingContext(
        products={"a": product("a")},
        stores={"s": st},
        chains={"g": Chain(chain_id="g", name="G")},
        prices=(price("a", "s", 1.0),),
    )
    d = haversine_miles((47.0, -122.0), (st.lat, st.lon))
    base = dict(home_lat=47.0, home_lon=-122.0, mile_cost_usd=1.0)
    plan = solve(request([item("a")], radius_miles=10, **base), ctx)
    assert plan.status is PlanStatus.OPTIMAL
    assert plan.travel_miles == pytest.approx(2 * d * 1.3, abs=0.01)  # round trip, road factor applied
    assert solve(request([item("a")], radius_miles=d, **base), ctx).status is PlanStatus.OPTIMAL  # inclusive


def test_skip_ties():
    ctx = context([S1], [price("a", "s1", 6.0)])
    # At a store we visit anyway, a price equal to the skip penalty buys the item.
    plan = solve(home_req([item("a")], skip_penalty_usd=6.0, required_store_ids=("s1",)), ctx)
    assert plan.skipped_item_ids == ()
    # Overall, "buy for $6 with one stop" ties "skip for $6 with no stop": fewer stops wins (ADR-008).
    plan = solve(home_req([item("a")], skip_penalty_usd=6.0), ctx)
    assert plan.skipped_item_ids == ("a",) and plan.stops == ()


def test_displayed_totals_reconcile_to_the_cent(visa):
    rules = [RewardRule(rule_id="b", card_id="visa1", is_base=True, points_per_dollar=1.5, source="t")]
    stores3 = [store(f"t{i}", "g", 0.0, float(i)) for i in range(1, 4)]
    rows = [price(f"p{i}", f"t{i}", 1.01) for i in range(1, 4)] + [price("q", "t1", 1.005)]
    ctx = context(stores3, rows, cards=[visa], rules=rules)
    plan = solve(home_req([item(f"p{i}") for i in range(1, 4)] + [item("q", qty=2)]), ctx)
    for st in plan.stops:
        assert st.subtotal == pytest.approx(round(sum(ln.line_cost for ln in st.lines), 2))
    assert plan.item_cost == pytest.approx(round(sum(s.subtotal for s in plan.stops), 2))
    assert plan.rewards == pytest.approx(round(sum(s.rewards for s in plan.stops), 2))
    assert plan.net_cost == pytest.approx(round(plan.item_cost - plan.rewards, 2))


def test_expired_promo_is_ignored():
    obs = price("a", "s1", 5.0, promo_price=3.0, promo_valid_until=D0 - timedelta(days=1))
    ctx = context([S1], [obs])
    assert solve(home_req([item("a")]), ctx).item_cost == pytest.approx(5.0)
    assert solve(home_req([item("a")], plan_date=D0 - timedelta(days=1)), ctx).item_cost == pytest.approx(3.0)


# --- store perks (e.g. employee discount) ---------------------------------------------------------


def test_perk_discount_applies_before_card_rewards(visa):
    rules = [RewardRule(rule_id="r", card_id="visa1", is_base=True, points_per_dollar=2, source="t")]
    perk = Perk(perk_id="emp", name="Employee", chain_id="h", percent_off=20, source="user said so")
    ctx = context(
        [S1, S2], [price("a", "s1", 9.0), price("a", "s2", 10.0)], cards=[visa], rules=rules, perks=[perk]
    )
    plan = solve(home_req([item("a")], max_stops=1), ctx)
    stop = plan.stops[0]
    assert stop.store_id == "s2"  # 10 × 0.8 = 8 beats 9
    assert (stop.subtotal, stop.discount, stop.rewards) == (10.0, 2.0, 0.16)  # 2% of the $8 actually paid
    assert plan.net_cost == pytest.approx(10.0 - 2.0 - 0.16)


def test_perks_do_not_stack_and_respect_membership_and_dates():
    from cartroute.solver.rules import best_perk

    perks = [
        Perk(perk_id="a", name="a", chain_id="g", percent_off=10, source="t"),
        Perk(perk_id="b", name="b", chain_id="g", percent_off=15, requires_membership="prime", source="t"),
        Perk(
            perk_id="c",
            name="c",
            chain_id="g",
            percent_off=30,
            valid_until=D0 - timedelta(days=1),
            source="t",
        ),
    ]
    assert best_perk(GROCERY, perks, frozenset(), D0) == ("a", pytest.approx(0.10))
    assert best_perk(GROCERY, perks, frozenset({"prime"}), D0) == ("b", pytest.approx(0.15))
    assert best_perk(GROCERY, perks, frozenset(), D0 - timedelta(days=1))[0] == "c"
