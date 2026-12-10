"""Independent checks for the solver.

`brute_force_objective` does NOT reuse the solver's subset enumeration or per-item option logic:
it enumerates every assignment of items to (eligible store | skip), and prices each item at each store
by enumerating every vector of pack counts (instead of the solver's knapsack). It shares only the pure
rules (`rules.py`) and the price-selection policy (`select_observations`), which have their own direct
unit tests. Exponential: use for small instances only.

`milp_objective` solves the travel-free version (μ = 0) as a MILP with PuLP + HiGHS.
"""

from __future__ import annotations

import math
from itertools import product as cartesian

import pulp

from cartroute.domain.models import PlanRequest
from cartroute.solver.context import ShoppingContext, select_observations
from cartroute.solver.rules import best_card, best_perk, can_shop_at, effective_pack_price
from cartroute.solver.travel import best_round_trip

SKIP = "__skip__"


def _eligible(req: PlanRequest, ctx: ShoppingContext) -> list[str]:
    home = (req.home_lat, req.home_lon)
    out = []
    for sid, st in ctx.stores.items():
        ch = ctx.chains[st.chain_id]
        if (
            sid not in req.banned_store_ids
            and (req.allowed_chain_ids is None or st.chain_id in req.allowed_chain_ids)
            and can_shop_at(ch, ctx.memberships)
            and ctx.radius_distance(home, (st.lat, st.lon)) <= req.radius_miles
        ):
            out.append(sid)
    return sorted(out)


def _min_pack_cost(offers: list[tuple[int, float]], quantity: int, bulk_ok: bool) -> float | None:
    """Cheapest pack-count vector buying exactly `quantity` units (or ≥ quantity if bulk_ok)."""
    cap = quantity + max(q for q, _ in offers) - 1 if bulk_ok else quantity
    ranges = [range(0, cap // q + 1) for q, _ in offers]
    best: float | None = None
    for counts in cartesian(*ranges):
        units = sum(n * q for n, (q, _) in zip(counts, offers, strict=True))
        if units < quantity or units > cap:
            continue
        c = sum(n * p for n, (_, p) in zip(counts, offers, strict=True))
        if best is None or c < best:
            best = c
    return best


def _cost_table(req: PlanRequest, ctx: ShoppingContext, stores: list[str]) -> dict[tuple[str, str], float]:
    """Post-reward cost of each (item, store) by exhaustive pack-count enumeration."""
    sel = select_observations(ctx.prices)
    rate = {
        s: best_card(
            ctx.chains[ctx.stores[s].chain_id], ctx.cards, ctx.reward_rules, req.plan_date, ctx.memberships
        )[1]
        for s in stores
    }
    perk = {
        s: best_perk(ctx.chains[ctx.stores[s].chain_id], ctx.perks, ctx.memberships, req.plan_date)[1]
        for s in stores
    }
    table: dict[tuple[str, str], float] = {}
    for item in req.items:
        for s in stores:
            offers = [
                (o.pack_qty, effective_pack_price(o, ctx.memberships, req.plan_date))
                for pid in item.acceptable_product_ids
                for o in sel.get((pid, s), [])
            ]
            if not offers:
                continue
            c = _min_pack_cost(offers, item.quantity, item.bulk_ok)
            if c is not None:
                table[(item.item_id, s)] = c * (1 - perk[s]) * (1 - rate[s])
    return table


def brute_force_objective(req: PlanRequest, ctx: ShoppingContext) -> float | None:
    """Optimal objective by exhaustive assignment, or None if infeasible. Excludes unavailable items."""
    stores = _eligible(req, ctx)
    if any(r not in stores for r in req.required_store_ids):
        return None
    table = _cost_table(req, ctx, stores)
    items = [i for i in req.items if any((i.item_id, s) in table for s in stores)]
    if not items:
        return None
    home = (req.home_lat, req.home_lon)
    choices = []
    for it in items:
        opts = [s for s in stores if (it.item_id, s) in table]
        if req.skip_penalty_usd is not None:
            opts.append(SKIP)
        choices.append(opts)

    best = math.inf
    for combo in cartesian(*choices):
        used = set(c for c in combo if c != SKIP) | set(req.required_store_ids)
        if len(used) > req.max_stops:
            continue
        cost = 0.0
        for it, c in zip(items, combo, strict=True):
            cost += req.skip_penalty_usd if c == SKIP else table[(it.item_id, c)]  # type: ignore[operator]
        miles, _ = best_round_trip(
            home, [(s, (ctx.stores[s].lat, ctx.stores[s].lon)) for s in sorted(used)], ctx.distance
        )
        best = min(best, cost + req.stop_penalty_usd * len(used) + req.mile_cost_usd * miles)
    return None if best is math.inf else best


def milp_objective(req: PlanRequest, ctx: ShoppingContext) -> float | None:
    """Optimal objective of the travel-free model (requires req.mile_cost_usd == 0)."""
    if req.mile_cost_usd != 0:
        raise ValueError("milp_objective models no travel cost; set mile_cost_usd=0")
    stores = _eligible(req, ctx)
    if any(r not in stores for r in req.required_store_ids):
        return None
    table = _cost_table(req, ctx, stores)
    items = [i for i in req.items if any((i.item_id, s) in table for s in stores)]
    if not items:
        return None

    prob = pulp.LpProblem("cartroute", pulp.LpMinimize)
    y = {s: pulp.LpVariable(f"y_{k}", cat="Binary") for k, s in enumerate(stores)}
    x = {
        (i.item_id, s): pulp.LpVariable(f"x_{a}_{b}", cat="Binary")
        for a, i in enumerate(items)
        for b, s in enumerate(stores)
        if (i.item_id, s) in table
    }
    skip = (
        {i.item_id: pulp.LpVariable(f"skip_{a}", cat="Binary") for a, i in enumerate(items)}
        if req.skip_penalty_usd is not None
        else {}
    )

    prob += (
        pulp.lpSum(table[k] * v for k, v in x.items())
        + req.stop_penalty_usd * pulp.lpSum(y.values())
        + pulp.lpSum((req.skip_penalty_usd or 0) * v for v in skip.values())
    )
    for it in items:
        prob += pulp.lpSum(v for (iid, _), v in x.items() if iid == it.item_id) + skip.get(it.item_id, 0) == 1
    for (_, s), v in x.items():
        prob += v <= y[s]
    prob += pulp.lpSum(y.values()) <= req.max_stops
    for r in req.required_store_ids:
        prob += y[r] == 1

    prob.solve(pulp.HiGHS(msg=False))
    if pulp.LpStatus[prob.status] != "Optimal":
        return None
    return float(pulp.value(prob.objective))
