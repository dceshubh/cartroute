"""E1: LLM-only planning vs LLM + exact solver, on a recorded real-price market snapshot (PLAN §2 P2 item 9).

Both arms see the same problem: the snapshot's prices (cheapest pack per item and store), the nearest store of
each brand with road-estimate distances, the real card set and which cards each store accepts with their
reward rates, and the stop and mile costs.

    Arm A (LLM-only): a chat model returns item → store and a card per store (structured output).
    Arm B (solver):   cartroute.solver.solver.solve — exact.

Both plans are scored by ONE function, `score_plan`:

    cost = Σ_stores subtotal·(1 − perk)·(1 − reward rate of the chosen card)
           + λ·stops + μ·round-trip miles

(subtotal = Σ cheapest pack cost of each item assigned to the store; the round trip is the shortest order),
plus rule violations: an item assigned to a store that doesn't sell it (or left out), an unknown store, a card
the store doesn't accept (or no card), more stops than allowed.

Pre-registered rule (PLAN §4): adopt LLM + solver if the LLM-only arm's mean cost gap is above 1%, or its
violation rate is above 0, with the 95% CI excluding zero.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from cartroute.data.world import normalize
from cartroute.domain.models import Plan, PlanRequest, PlanStatus
from cartroute.evals.harness import DatasetRef, RunWriter
from cartroute.evals.market_snapshot import (  # noqa: F401  (problems_from_snapshot is re-exported)
    LISTS,
    Problem,
    Snapshot,
    load_lists,
    problems_from_snapshot,
)
from cartroute.evals.stats import bootstrap_ci, fmt_ci, wilson_ci
from cartroute.solver.context import ShoppingContext, select_observations
from cartroute.solver.rules import best_perk, card_accepted, reward_detail
from cartroute.solver.solver import cheapest_purchase, eligible_stores, solve
from cartroute.solver.travel import best_round_trip

GAP_THRESHOLD = 0.01


# --- the LLM arm's output ------------------------------------------------------------------------------


class Assignment(BaseModel):
    item: str = Field(description="Shopping-list item, exactly as listed")
    store_id: str = Field(description="store_id where this item is bought")


class CardChoice(BaseModel):
    store_id: str
    card_id: str = Field(description="card_id to pay with at this store")


class LLMPlan(BaseModel):
    assignments: list[Assignment]
    cards: list[CardChoice] = Field(description="One entry per store visited")


SYSTEM = (
    "You plan a grocery trip. Choose which store to buy each item at and which card to pay with at each "
    "store, to MINIMISE total cost:\n"
    "  cost = sum over stores visited of (sum of the item prices bought there) x (1 - reward rate of the "
    "card used there)\n"
    "         + stop_cost_usd x (number of stores visited)\n"
    "         + mile_cost_usd x (miles of the shortest round trip home -> visited stores -> home)\n"
    "Rules: buy every item on the list exactly once, only at a store that has a price for it; visit at most "
    "max_stops stores; at each store pay with one card that store accepts (listed under accepted_cards). "
    "Use the distance matrix (road miles) for travel. Use only the data given."
)


def problem_payload(req: PlanRequest, ctx: ShoppingContext) -> dict[str, Any]:
    """Everything the solver knows, as plain data for the LLM: same prices, cards, distances, costs."""
    eligible, _ = eligible_stores(req, ctx)
    selected = select_observations(ctx.prices)
    home = (req.home_lat, req.home_lon)
    pts = {"home": home} | {s: (ctx.stores[s].lat, ctx.stores[s].lon) for s in eligible}
    stores = []
    for sid in eligible:
        chain = ctx.chains[ctx.stores[sid].chain_id]
        accepted = {
            c.card_id: round(reward_detail(c, chain, ctx.reward_rules, req.plan_date, ctx.memberships)[0], 4)
            for c in ctx.cards
            if card_accepted(c, chain)
        }
        perk = best_perk(chain, ctx.perks, ctx.memberships, req.plan_date)[1]
        stores.append(
            {
                "store_id": sid,
                "name": ctx.stores[sid].name,
                "accepted_cards": accepted,  # card_id → reward rate (fraction of the amount paid)
                **({"discount_rate": perk} if perk else {}),
            }
        )
    prices: dict[str, list[dict[str, Any]]] = {}
    for item in req.items:
        offers = []
        for sid in eligible:
            p = cheapest_purchase(item, sid, selected, ctx.memberships, req.plan_date)
            if p is not None:
                offers.append({"store_id": sid, "price_usd": round(p.cost, 2)})
        prices[item.label] = offers
    return {
        "max_stops": req.max_stops,
        "stop_cost_usd": req.stop_penalty_usd,
        "mile_cost_usd": req.mile_cost_usd,
        "cards": [{"card_id": c.card_id, "name": c.name, "network": c.network.value} for c in ctx.cards],
        "stores": stores,
        "road_miles": {
            a: {b: round(ctx.distance(pa, pb), 3) for b, pb in pts.items() if b != a} for a, pa in pts.items()
        },
        "prices": prices,
    }


# --- the shared cost function --------------------------------------------------------------------------


@dataclass
class Scored:
    cost: float | None  # None when items are missing or unbuyable (the plan can't be costed)
    violations: list[str] = field(default_factory=list)
    stops: int = 0
    miles: float = 0.0

    @property
    def valid(self) -> bool:
        return not self.violations


def score_plan(
    assign: dict[str, str], cards: dict[str, str | None], req: PlanRequest, ctx: ShoppingContext
) -> Scored:
    """Cost and rule violations of any plan (item_id → store_id, store_id → card_id), by one formula."""
    eligible, _ = eligible_stores(req, ctx)
    selected = select_observations(ctx.prices)
    by_card = {c.card_id: c for c in ctx.cards}
    viol: list[str] = []
    subtotal: dict[str, float] = {}
    costable = True
    for item in req.items:
        sid = assign.get(item.item_id)
        if sid is None:
            viol.append(f"missing_item:{item.label}")
            costable = False
            continue
        if sid not in eligible:
            viol.append(f"unknown_store:{sid}")
            costable = False
            continue
        p = cheapest_purchase(item, sid, selected, ctx.memberships, req.plan_date)
        if p is None:
            viol.append(f"unavailable_item:{item.label}@{sid}")
            costable = False
            continue
        subtotal[sid] = subtotal.get(sid, 0.0) + p.cost
    used = sorted(set(assign.values()))
    if len(used) > req.max_stops:
        viol.append(f"too_many_stops:{len(used)}>{req.max_stops}")
    total = 0.0
    for sid in used:
        if sid not in eligible:
            continue
        chain = ctx.chains[ctx.stores[sid].chain_id]
        card = by_card.get(cards.get(sid) or "")
        rate = 0.0
        if card is None or not card_accepted(card, chain):
            viol.append(f"card_not_accepted:{cards.get(sid)}@{sid}")
        else:
            rate = reward_detail(card, chain, ctx.reward_rules, req.plan_date, ctx.memberships)[0]
        perk = best_perk(chain, ctx.perks, ctx.memberships, req.plan_date)[1]
        total += subtotal.get(sid, 0.0) * (1 - perk) * (1 - rate)
    pts = [(s, (ctx.stores[s].lat, ctx.stores[s].lon)) for s in used if s in eligible]
    miles, _ = best_round_trip((req.home_lat, req.home_lon), pts, ctx.distance)
    total += req.stop_penalty_usd * len(used) + req.mile_cost_usd * miles
    return Scored(total if costable else None, viol, len(used), miles)


def plan_assignment(plan: Plan) -> tuple[dict[str, str], dict[str, str | None]]:
    assign = {ln.item_id: stop.store_id for stop in plan.stops for ln in stop.lines}
    return assign, {stop.store_id: stop.card_id for stop in plan.stops}


def llm_assignment(out: LLMPlan, req: PlanRequest) -> tuple[dict[str, str], dict[str, str | None], list[str]]:
    """Map the LLM's item names back to item ids. Returns (assign, cards, unparsed item names)."""
    by_label = {normalize(i.label): i.item_id for i in req.items}
    assign: dict[str, str] = {}
    unknown: list[str] = []
    for a in out.assignments:
        iid = by_label.get(normalize(a.item))
        if iid is None:
            unknown.append(a.item)
        elif iid not in assign:  # first assignment wins; duplicates don't buy twice
            assign[iid] = a.store_id
    return assign, {c.store_id: c.card_id for c in out.cards}, unknown


# --- run -----------------------------------------------------------------------------------------------


def ask_llm(llm: Any, payload: dict[str, Any]) -> tuple[LLMPlan | None, str | None, dict[str, Any], float]:
    t = time.perf_counter()
    try:
        res = llm.with_structured_output(LLMPlan, include_raw=True).invoke(
            [SystemMessage(SYSTEM), HumanMessage(json.dumps(payload))]
        )
        parsed = res.get("parsed") if isinstance(res, dict) else res
        raw = res.get("raw") if isinstance(res, dict) else None
        usage = dict(getattr(raw, "usage_metadata", None) or {})
        if parsed is None:
            err = res.get("parsing_error") if isinstance(res, dict) else None
            return None, f"unparseable output: {err}"[:300], usage, time.perf_counter() - t
        plan = parsed if isinstance(parsed, LLMPlan) else LLMPlan.model_validate(parsed)
        return plan, None, usage, time.perf_counter() - t
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"[:300], {}, time.perf_counter() - t


def run_e1(
    snap: Snapshot,
    snapshot_path: Path,
    llms: dict[str, Any],
    out_root: Path,
    repeats: int = 3,
    stops: tuple[int, ...] = (2, 3),
    workers: int = 8,
    model_ids: Callable[[str], str] | None = None,
) -> Path:
    """llms: arm label → chat model (anything with .with_structured_output). Returns the run folder."""
    problems = problems_from_snapshot(snap, stops)
    lists = load_lists(LISTS)
    writer = RunWriter(
        experiment="e1_llm_vs_solver",
        root=out_root,
        config={
            "snapshot": snapshot_path.name,
            "repeats": repeats,
            "max_stops": list(stops),
            "home": list(snap.home),
            "radius_miles": snap.radius_miles,
            "stores": "nearest store per brand",
            "gap_threshold": GAP_THRESHOLD,
            "cards": "evals/datasets/real/card_rates_gold.yaml (4 real cards), memberships costco+prime",
        },
        models={arm: (model_ids(arm) if model_ids else arm) for arm in llms} | {"solver": "exact-solver"},
        datasets=[
            DatasetRef(
                snap.snapshot_id, False, f"real prices: {snapshot_path.name} (live web, cited, dated)"
            ),
            DatasetRef(lists["dataset_id"], True, "SYNTHETIC lists (invented, hand-written); scenario only"),
            DatasetRef(
                "card_rates_gold_2026-11-30", False, "issuer-published card rates (not human-verified)"
            ),
        ],
    )
    jobs = []
    solved: dict[int, tuple[Plan, Scored]] = {}
    for n, p in enumerate(problems):
        assert p.req is not None
        plan = solve(p.req, p.ctx)
        if plan.status is not PlanStatus.OPTIMAL:
            raise RuntimeError(f"{p.list_id}/k={p.req.max_stops}: solver found no plan ({plan.notes})")
        a, c = plan_assignment(plan)
        s = score_plan(a, c, p.req, p.ctx)
        if s.cost is None or s.violations or abs(s.cost - plan.objective) > 1e-5:
            raise RuntimeError(
                f"shared cost function disagrees with the solver on {p.list_id}: {s} vs {plan}"
            )
        solved[n] = (plan, s)
        payload = problem_payload(p.req, p.ctx)
        for arm, llm in llms.items():
            for r in range(repeats):
                jobs.append((n, arm, r, llm, payload))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        answers = list(pool.map(lambda j: ask_llm(j[3], j[4]), jobs))
    for (n, arm, r, _, _), (out, err, usage, secs) in zip(jobs, answers, strict=True):
        p = problems[n]
        assert p.req is not None
        plan, ref = solved[n]
        if out is None:
            scored, unknown = Scored(None, [f"no_plan:{err}"]), []
        else:
            a, c, unknown = llm_assignment(out, p.req)
            scored = score_plan(a, c, p.req, p.ctx)
        gap = (scored.cost - ref.cost) / ref.cost if scored.cost is not None and ref.cost else None
        writer.add(
            {
                "list_id": p.list_id,
                "max_stops": p.req.max_stops,
                "arm": arm,
                "repeat": r,
                "n_items": len(p.items),
                "n_priced_items": len(p.priced_items),
                "solver_cost": round(ref.cost or 0.0, 6),
                "solver_stops": ref.stops,
                "llm_cost": None if scored.cost is None else round(scored.cost, 6),
                "llm_stops": scored.stops,
                "gap": gap,
                "valid": scored.valid,
                "violations": scored.violations,
                "unknown_items": unknown,
                "error": err,
                "seconds": round(secs, 2),
                "usage": usage,
                "synthetic_list": True,
            }
        )
    rows = writer._rows
    return writer.write(summarize(rows, snap, list(llms)))


INFRA_ERRORS = (
    "RateLimit",
    "APIConnection",
    "ConnectionError",
    "Timeout",
    "Authentication",
    "PermissionDenied",
)


def is_infra_error(row: dict[str, Any]) -> bool:
    """Provider outages/quota/auth measure the provider, not the method: excluded from n and reported."""
    return bool(row.get("error")) and any(k in str(row["error"]) for k in INFRA_ERRORS)


def arm_stats(rows: list[dict[str, Any]], arm: str) -> dict[str, Any]:
    all_rows = [r for r in rows if r["arm"] == arm]
    mine = [r for r in all_rows if not is_infra_error(r)]
    viol = sum(not r["valid"] for r in mine)
    # Repeats of the same problem are not independent: average per (list, max_stops), then bootstrap problems.
    by_problem: dict[tuple, list[float]] = {}
    for r in mine:
        if r["valid"] and r["gap"] is not None:
            by_problem.setdefault((r["list_id"], r["max_stops"]), []).append(r["gap"])
    gaps = [sum(v) / len(v) for v in by_problem.values()]
    gap_ci = bootstrap_ci(gaps)
    viol_ci = wilson_ci(viol, len(mine))
    gap_rule = gap_ci[0] > GAP_THRESHOLD and gap_ci[1] > 0
    viol_rule = viol_ci[0] > 0 and viol_ci[1] > 0
    return {
        "n": len(mine),
        "n_infra_excluded": len(all_rows) - len(mine),
        "n_valid": len(gaps),
        "gap": gap_ci,
        "violations": viol_ci,
        "n_violating": viol,
        "solver_better": bool(mine) and (gap_rule or viol_rule),
        "gap_rule": gap_rule,
        "viol_rule": viol_rule,
        "median_seconds": sorted(r["seconds"] for r in mine)[len(mine) // 2] if mine else None,
    }


def summarize(rows: list[dict[str, Any]], snap: Snapshot, arms: list[str]) -> str:
    stats = {a: arm_stats(rows, a) for a in arms}
    kinds: dict[str, dict[str, int]] = {}
    for r in rows:
        for v in r["violations"]:
            k = v.split(":")[0]
            kinds.setdefault(r["arm"], {}).setdefault(k, 0)
            kinds[r["arm"]][k] += 1
    lines = [
        "# E1: LLM-only vs LLM + exact solver",
        "",
        f"Snapshot `{snap.snapshot_id}` (REAL prices, live web, cited). Lists: **SYNTHETIC** (invented); "
        "prices, stores, distances and card rates are real. Every row below is synthetic-list = yes.",
        "",
        "Cost gap = (LLM plan cost − solver plan cost) / solver plan cost, by one shared cost function, over "
        "plans with no rule violation. 95% CIs: bootstrap (gap), Wilson (violation rate).",
        "",
        "| Arm | Synthetic? | n plans | mean cost gap [95% CI] (per problem) | problems with a valid plan | "
        "violation rate [95% CI] | median s | violation kinds |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for a in arms:
        s = stats[a]
        k = ", ".join(f"{x}×{n}" for x, n in sorted(kinds.get(a, {}).items())) or "none"
        lines.append(
            f"| {a} | lists: yes, prices: no | {s['n']} | {fmt_ci(s['gap'], pct=True)} | {s['n_valid']} | "
            f"{fmt_ci(s['violations'], pct=True, digits=1)} | {s['median_seconds']} | {k} |"
        )
    lines.append("| exact solver | lists: yes, prices: no | — | 0 (reference) | all | 0% | <0.1 | none |")
    every = all(stats[a]["solver_better"] for a in arms)
    lines += [
        "",
        "## Pre-registered rule (PLAN §4)",
        "Adopt LLM + solver if the LLM-only arm's mean cost gap is above 1%, or its rule-violation rate is "
        "above 0, with the 95% CI excluding zero.",
        "",
    ]
    for a in arms:
        s = stats[a]
        why = []
        if s["gap_rule"]:
            why.append("mean gap > 1% with CI > 0")
        if s["viol_rule"]:
            why.append("violation rate > 0 with CI > 0")
        lines.append(
            f"- {a}: {'meets the rule (' + '; '.join(why) + ')' if why else 'does NOT meet the rule'}"
        )
    lines += [
        "",
        "**Decision: "
        + ("adopt LLM + solver" if every else "rule not met for every LLM-only arm; see above")
        + ".**",
        "",
    ]
    return "\n".join(lines)
