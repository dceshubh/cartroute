"""Exact multi-store planner.

Formulation (docs/PLAN.md §6, edge cases in docs/DECISIONS.md ADR-008):

    S'      = stores within the straight-line radius, not banned, chain allowed, membership held
    c(i,s)  = cheapest way to buy item i at store s: an unbounded min-cost "pack covering" over every
              acceptable product × pack size on offer there (exactly the quantity, or at least the
              quantity when bulk_ok), using shelf / still-valid promo / member prices; ∞ if impossible
    g(i,s)  = c(i,s) · (1 − d(s)) · (1 − r(s)), d(s) = best perk (e.g. employee discount) at the chain,
              r(s) = reward rate of the best card the store accepts
    minimise over T ⊆ S', |T| ≤ k, required ⊆ T:
        Σ_i min( min_{s∈T} g(i,s), skip_penalty )  +  λ·|stores used|  +  μ·shortest round trip(home, used)

Items no store in S' can supply are reported as unavailable and excluded up front. Enumeration over
store subsets is exact; |S'| = 25 with k = 3 takes well under 0.1 s, k = 4 about 1 s.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from itertools import combinations

from cartroute.domain.models import (
    ItemRequest,
    LineChoice,
    Plan,
    PlanRequest,
    PlanStatus,
    PlanStop,
    PriceObservation,
)
from cartroute.solver.context import ShoppingContext, select_observations
from cartroute.solver.rules import (
    best_card_detail,
    best_perk,
    can_shop_at,
    capped_payout,
    effective_pack_price,
)
from cartroute.solver.travel import best_round_trip

INF = math.inf
_EPS = 1e-9


@dataclass(frozen=True)
class _Offer:
    product_id: str
    pack_qty: int
    pack_price: float
    obs: PriceObservation


@dataclass(frozen=True)
class Purchase:
    """Cheapest way to buy one item at one store, before card rewards."""

    cost: float
    units: int
    packs: tuple[tuple[_Offer, int], ...]  # (offer, how many packs)


def eligible_stores(req: PlanRequest, ctx: ShoppingContext) -> tuple[list[str], list[str]]:
    """Return (eligible store ids, human-readable notes about exclusions)."""
    home = (req.home_lat, req.home_lon)
    out: list[str] = []
    notes: list[str] = []
    for sid in sorted(ctx.stores):
        store = ctx.stores[sid]
        chain = ctx.chains[store.chain_id]
        if sid in req.banned_store_ids:
            continue
        if req.allowed_chain_ids is not None and store.chain_id not in req.allowed_chain_ids:
            continue
        if not can_shop_at(chain, ctx.memberships):
            notes.append(f"{store.name}: requires membership '{chain.membership_required}'")
            continue
        if ctx.radius_distance(home, (store.lat, store.lon)) > req.radius_miles:
            continue
        out.append(sid)
    return out, notes


def _check_item_sizes(item: ItemRequest, ctx: ShoppingContext) -> None:
    """Quantities count product units, so acceptable products must be the same size."""
    sizes = {
        (ctx.products[p].size, ctx.products[p].unit) for p in item.acceptable_product_ids if p in ctx.products
    }
    if len(sizes) > 1:
        raise ValueError(
            f"item '{item.label}': acceptable products have different sizes {sorted(sizes)}; "
            "split them into separate items or normalise the catalog"
        )


def cheapest_purchase(
    item: ItemRequest,
    store_id: str,
    selected: dict[tuple[str, str], list[PriceObservation]],
    memberships: frozenset[str],
    on: date,
) -> Purchase | None:
    """Min-cost combination of packs (any acceptable product, any pack size) covering the quantity.

    Unbounded knapsack over units 0..U, where U = quantity (exact) or quantity + largest pack − 1
    (bulk_ok, i.e. allow buying more). Ties prefer fewer units, then fewer packs.
    """
    offers: dict[int, _Offer] = {}  # cheapest offer per pack size (products are interchangeable)
    for pid in sorted(item.acceptable_product_ids):
        for obs in selected.get((pid, store_id), []):
            o = _Offer(pid, obs.pack_qty, effective_pack_price(obs, memberships, on), obs)
            cur = offers.get(o.pack_qty)
            if cur is None or o.pack_price < cur.pack_price - _EPS:
                offers[o.pack_qty] = o
    if not offers:
        return None
    q = item.quantity
    top = q + max(offers) - 1 if item.bulk_ok else q
    cost = [INF] * (top + 1)
    npacks = [0] * (top + 1)
    choice: list[_Offer | None] = [None] * (top + 1)
    cost[0] = 0.0
    for u in range(1, top + 1):
        for size in sorted(offers):
            if size > u or cost[u - size] == INF:
                continue
            c, n = cost[u - size] + offers[size].pack_price, npacks[u - size] + 1
            if c < cost[u] - _EPS or (abs(c - cost[u]) <= _EPS and n < npacks[u]):
                cost[u], npacks[u], choice[u] = c, n, offers[size]
    candidates = [u for u in range(q, top + 1) if cost[u] < INF]
    if not candidates:
        return None
    best_u = min(candidates, key=lambda u: (round(cost[u], 9), u, npacks[u]))
    counts: dict[int, int] = {}
    u = best_u
    while u:
        o = choice[u]
        assert o is not None
        counts[o.pack_qty] = counts.get(o.pack_qty, 0) + 1
        u -= o.pack_qty
    packs = tuple((offers[size], n) for size, n in sorted(counts.items(), reverse=True))
    return Purchase(cost=cost[best_u], units=best_u, packs=packs)


def solve(req: PlanRequest, ctx: ShoppingContext) -> Plan:
    home = (req.home_lat, req.home_lon)
    for it in req.items:
        _check_item_sizes(it, ctx)
    eligible, notes = eligible_stores(req, ctx)

    missing_required = [s for s in req.required_store_ids if s not in eligible]
    if missing_required:
        return Plan(
            status=PlanStatus.INFEASIBLE,
            eligible_store_ids=tuple(eligible),
            notes=tuple(notes) + (f"required store(s) not eligible: {', '.join(missing_required)}",),
        )
    if len(req.required_store_ids) > req.max_stops:
        return Plan(
            status=PlanStatus.INFEASIBLE,
            eligible_store_ids=tuple(eligible),
            notes=tuple(notes) + ("more required stores than max_stops",),
        )

    selected = select_observations(ctx.prices)
    card_detail = {
        sid: best_card_detail(
            ctx.chains[ctx.stores[sid].chain_id], ctx.cards, ctx.reward_rules, req.plan_date, ctx.memberships
        )
        for sid in eligible
    }
    card_at: dict[str, tuple[str | None, float]] = {sid: (c, r) for sid, (c, r, _) in card_detail.items()}
    perk_at: dict[str, float] = {
        sid: best_perk(ctx.chains[ctx.stores[sid].chain_id], ctx.perks, ctx.memberships, req.plan_date)[1]
        for sid in eligible
    }
    purchases: dict[tuple[str, str], Purchase] = {}
    g: dict[tuple[str, str], float] = {}
    for item in req.items:
        for sid in eligible:
            p = cheapest_purchase(item, sid, selected, ctx.memberships, req.plan_date)
            if p is not None:
                purchases[(item.item_id, sid)] = p
                # pay (1 − perk) of the price, with a card that earns r on what is paid
                g[(item.item_id, sid)] = p.cost * (1.0 - perk_at[sid]) * (1.0 - card_at[sid][1])

    unavailable = tuple(i.item_id for i in req.items if not any((i.item_id, s) in g for s in eligible))
    items = [i for i in req.items if i.item_id not in unavailable]
    if not items:
        return Plan(
            status=PlanStatus.INFEASIBLE,
            unavailable_item_ids=unavailable,
            eligible_store_ids=tuple(eligible),
            notes=tuple(notes) + ("no item can be bought",),
        )

    required = tuple(req.required_store_ids)  # validated: sorted and de-duplicated
    free = [s for s in eligible if s not in required]
    best_key: tuple[float, int, tuple[str, ...]] | None = None
    best_detail: tuple[dict[str, str], tuple[str, ...], float, tuple[str, ...]] | None = None
    evaluated = 0

    for extra in range(0, req.max_stops - len(required) + 1):
        for combo in combinations(free, extra):
            T = tuple(sorted(required + combo))
            if not T and req.skip_penalty_usd is None:
                continue  # the empty trip is only a candidate when items may be skipped
            evaluated += 1
            assign: dict[str, str] = {}
            skipped: list[str] = []
            cost = 0.0
            feasible = True
            for item in items:
                best_s, best_g = None, INF
                for sid in T:
                    v = g.get((item.item_id, sid), INF)
                    if v < best_g - 1e-12:
                        best_s, best_g = sid, v
                if req.skip_penalty_usd is not None and req.skip_penalty_usd < best_g:
                    skipped.append(item.item_id)  # strictly cheaper to skip; a tie buys the item
                    cost += req.skip_penalty_usd
                elif best_s is None:
                    feasible = False
                    break
                else:
                    assign[item.item_id] = best_s
                    cost += best_g
            if not feasible:
                continue
            # Stops that sell nothing are only kept when required (they are dominated otherwise).
            used = tuple(sorted(set(assign.values()) | set(required)))
            miles, order = best_round_trip(
                home, [(s, (ctx.stores[s].lat, ctx.stores[s].lon)) for s in used], ctx.distance
            )
            obj = cost + req.stop_penalty_usd * len(used) + req.mile_cost_usd * miles
            key = (round(obj, 9), len(used), used)
            if best_key is None or key < best_key:
                best_key = key
                best_detail = (assign, tuple(skipped), miles, order)

    if best_key is None or best_detail is None:
        return Plan(
            status=PlanStatus.INFEASIBLE,
            unavailable_item_ids=unavailable,
            eligible_store_ids=tuple(eligible),
            subsets_evaluated=evaluated,
            notes=tuple(notes) + (f"no set of ≤{req.max_stops} stores covers every available item",),
        )

    assign, skipped, miles, order = best_detail
    by_id = {i.item_id: i for i in items}
    stops: list[PlanStop] = []
    cap_notes: list[str] = []
    used_caps: dict[str, float] = {}
    item_cost = discounts = rewards = 0.0
    for pos, sid in enumerate(order, start=1):
        store = ctx.stores[sid]
        lines: list[LineChoice] = []
        for item_id in sorted(k for k, v in assign.items() if v == sid):
            for offer, n in purchases[(item_id, sid)].packs:
                unit = round(offer.pack_price, 2)
                lines.append(
                    LineChoice(
                        item_id=item_id,
                        label=by_id[item_id].label,
                        product_id=offer.product_id,
                        packs=n,
                        pack_qty=offer.pack_qty,
                        unit_price_paid=unit,
                        line_cost=round(n * unit, 2),
                        price_source=offer.obs.source,
                        online_only=offer.obs.online_only,
                    )
                )
        # Displayed money is built bottom-up from rounded lines so every total reconciles to the cent.
        subtotal = round(sum(ln.line_cost for ln in lines), 2)
        discount_rate = perk_at[sid]
        discount = round(subtotal * discount_rate, 2)
        chain = ctx.chains[store.chain_id]
        card_id, rate, rule, stop_rewards = capped_payout(
            chain, ctx.cards, ctx.reward_rules, req.plan_date, ctx.memberships, subtotal - discount, used_caps
        )
        capped = stop_rewards < round((subtotal - discount) * rate, 2) - 1e-9
        if capped and rule is not None:
            # Store choice ranks with full rates (roadmap F7); the card and reward here honour the cap.
            cap_notes.append(f"{store.name}: offer {rule.rule_id} is capped at ${rule.max_reward_usd:.2f}")
        item_cost += subtotal
        discounts += discount
        rewards += stop_rewards
        stops.append(
            PlanStop(
                store_id=sid,
                chain_id=store.chain_id,
                store_name=store.name,
                order=pos,
                lines=tuple(lines),
                subtotal=subtotal,
                discount_rate=discount_rate,
                discount=discount,
                card_id=card_id,
                reward_rate=rate,
                rewards=stop_rewards,
                reward_rule_id=rule.rule_id if rule else None,
                reward_capped=capped,
            )
        )

    return Plan(
        status=PlanStatus.OPTIMAL,
        stops=tuple(stops),
        unavailable_item_ids=unavailable,
        skipped_item_ids=skipped,
        item_cost=round(item_cost, 2),
        discounts=round(discounts, 2),
        rewards=round(rewards, 2),
        net_cost=round(item_cost - discounts - rewards, 2),
        travel_miles=round(miles, 2),
        objective=round(best_key[0], 6),
        eligible_store_ids=tuple(eligible),
        subsets_evaluated=evaluated,
        notes=tuple(notes) + tuple(cap_notes),
    )
