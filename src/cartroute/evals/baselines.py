"""E0: how much does multi-store, card-aware planning save over simple strategies? No LLM involved.

For each shopping list:
  * optimal        – the solver with the profile's max_stops
  * single_cheapest – the solver restricted to one stop (best single store)
  * default_store   – everything at the profile's usual store (if configured)
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from statistics import mean
from typing import Any

from cartroute.data.world import World, plan_request_for, resolve_list
from cartroute.domain.models import Plan, PlanRequest, PlanStatus
from cartroute.evals.harness import DatasetRef, RunWriter
from cartroute.evals.market_snapshot import Snapshot, load_snapshot, problems_from_snapshot, snapshot_datasets
from cartroute.evals.stats import bootstrap_ci, fmt_ci
from cartroute.solver.context import ShoppingContext, select_observations
from cartroute.solver.rules import best_card, best_perk
from cartroute.solver.solver import cheapest_purchase, eligible_stores, solve


def _plan_summary(p: Plan) -> dict[str, Any]:
    return {
        "status": p.status.value,
        "stops": [s.store_id for s in p.stops],
        "net_cost": p.net_cost,
        "item_cost": p.item_cost,
        "rewards": p.rewards,
        "travel_miles": p.travel_miles,
        "objective": p.objective,
        "unavailable": list(p.unavailable_item_ids),
    }


def run_e0(world: World, out_root: Path, plan_date: date, repo_dir: Path = Path(".")) -> Path:
    ctx = world.context()
    writer = RunWriter(
        experiment="e0_baselines",
        root=out_root,
        repo_dir=repo_dir,
        config={
            "plan_date": plan_date.isoformat(),
            "max_stops": world.profile.max_stops,
            "radius_miles": world.profile.radius_miles,
            "stop_penalty_usd": world.profile.stop_penalty_usd,
            "mile_cost_usd": world.profile.mile_cost_usd,
            "n_stores": len(world.stores),
            "n_price_rows": len(world.prices),
        },
        datasets=[DatasetRef(lst.list_id, lst.synthetic, lst.source) for lst in world.lists],
    )
    rows: list[dict[str, Any]] = []
    for lst in world.lists:
        res = resolve_list(lst, world.products)
        if not res.items:
            row = {
                "list_id": lst.list_id,
                "synthetic": lst.synthetic,
                "error": "no resolvable items",
                "unresolved": list(res.unresolved),
            }
            rows.append(row)
            writer.add(row)
            continue
        opt = solve(plan_request_for(world, res.items, plan_date), ctx)
        single = solve(plan_request_for(world, res.items, plan_date, max_stops=1), ctx)
        default = None
        if world.profile.default_store_id:
            default = solve(
                plan_request_for(
                    world,
                    res.items,
                    plan_date,
                    max_stops=1,
                    required_store_ids=(world.profile.default_store_id,),
                ),
                ctx,
            )
        row = {
            "list_id": lst.list_id,
            "synthetic": lst.synthetic,
            "n_items": len(res.items),
            "unresolved": list(res.unresolved),
            "optimal": _plan_summary(opt),
            "single_cheapest": _plan_summary(single),
            "default_store": _plan_summary(default) if default else None,
        }
        # Savings are only comparable when every plan bought the same items.
        if (
            opt.status is PlanStatus.OPTIMAL
            and single.status is PlanStatus.OPTIMAL
            and opt.unavailable_item_ids == single.unavailable_item_ids
            and not opt.skipped_item_ids
        ):
            row["objective_saving_vs_single"] = round(single.objective - opt.objective, 2)
            row["net_cost_saving_vs_single"] = round(single.net_cost - opt.net_cost, 2)
        if (
            default
            and default.status is PlanStatus.OPTIMAL
            and opt.status is PlanStatus.OPTIMAL
            and default.unavailable_item_ids == opt.unavailable_item_ids
        ):
            row["objective_saving_vs_default"] = round(default.objective - opt.objective, 2)
            row["net_cost_saving_vs_default"] = round(default.net_cost - opt.net_cost, 2)
        rows.append(row)
        writer.add(row)
    return writer.write(_summary(rows, world.synthetic))


def _cost(summary: dict[str, Any] | None) -> str:
    """Net cost cell; infeasible plans must never render as $0.00."""
    if summary is None:
        return "n/a (no default store)"
    if summary["status"] != "optimal":
        return "infeasible (one store can't supply the list)"
    return f"{summary['net_cost']:.2f}"


def _summary(rows: list[dict[str, Any]], synthetic: bool) -> str:
    lines = ["# E0 — baselines (no LLM)", ""]
    if synthetic:
        lines += [
            "> **SYNTHETIC DATA.** These numbers come from the demo fixture and are not reportable results.",
            "",
        ]
    lines += [
        "| List | Synthetic? | Items | Optimal stops | Optimal net $ | Single-store net $ | "
        "Default-store net $ | Objective saving vs single $ | vs default $ |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        if "error" in r:
            lines.append(f"| {r['list_id']} | {r['synthetic']} | — | error: {r['error']} | | | | | |")
            continue
        lines.append(
            f"| {r['list_id']} | {r['synthetic']} | {r['n_items']} | {', '.join(r['optimal']['stops'])} | "
            f"{_cost(r['optimal'])} | {_cost(r['single_cheapest'])} | {_cost(r['default_store'])} | "
            f"{r.get('objective_saving_vs_single', '—')} | {r.get('objective_saving_vs_default', '—')} |"
        )
    sv = [r["objective_saving_vs_single"] for r in rows if "objective_saving_vs_single" in r]
    if sv:
        lines += [
            "",
            f"Mean objective saving vs best single store: **${mean(sv):.2f}** over n={len(sv)} lists "
            "(objective = net item cost + stop penalty + travel cost).",
        ]
    lines += ["", "Small n: treat as descriptive. Confidence intervals are added when real lists are loaded."]
    return "\n".join(lines) + "\n"


# --- E0 on a recorded real-price market snapshot ---------------------------------------------------------
#
# Same question as above, on REAL prices (a frozen live scan, see market_snapshot.py). The snapshot has no
# profile, so "default store" becomes the nearest store. Baselines, all scored by E1's `score_plan` (one
# formula: net cost after perks and the best card + λ·stops + μ·round-trip miles):
#   optimal          exact solver, max_stops = 3 (and 2)
#   single_cheapest  exact solver restricted to one stop
#   nearest_store    everything at the nearest store (infeasible if it lacks an item)
#   greedy_cheapest  each item at the store where it is cheapest after perks and card rewards, ignoring
#                    travel and the stop limit (it can use more stops than max_stops; flagged, still costed)

SNAPSHOT_STOPS = (2, 3)


def nearest_store_id(req: PlanRequest, ctx: ShoppingContext) -> str | None:
    """Nearest eligible store by the travel distance the planner uses (ties on store_id)."""
    eligible, _ = eligible_stores(req, ctx)
    home = (req.home_lat, req.home_lon)
    return min(
        eligible, key=lambda s: (ctx.distance(home, (ctx.stores[s].lat, ctx.stores[s].lon)), s), default=None
    )


def greedy_cheapest_assignment(
    req: PlanRequest, ctx: ShoppingContext
) -> tuple[dict[str, str], dict[str, str | None], list[str]]:
    """Each item at its cheapest post-reward store, ignoring travel and max_stops.

    Returns (item_id → store_id, store_id → best card, item labels no eligible store sells)."""
    eligible, _ = eligible_stores(req, ctx)
    selected = select_observations(ctx.prices)
    rate: dict[str, tuple[str | None, float]] = {}
    perk: dict[str, float] = {}
    for s in eligible:
        chain = ctx.chains[ctx.stores[s].chain_id]
        rate[s] = best_card(chain, ctx.cards, ctx.reward_rules, req.plan_date, ctx.memberships)
        perk[s] = best_perk(chain, ctx.perks, ctx.memberships, req.plan_date)[1]
    assign: dict[str, str] = {}
    missing: list[str] = []
    for item in req.items:
        options = []
        for s in eligible:
            p = cheapest_purchase(item, s, selected, ctx.memberships, req.plan_date)
            if p is not None:
                options.append((round(p.cost * (1 - perk[s]) * (1 - rate[s][1]), 9), s))
        if options:
            assign[item.item_id] = min(options)[1]
        else:
            missing.append(item.label)
    return assign, {s: rate[s][0] for s in set(assign.values())}, missing


def _scored(
    name: str, assign: dict[str, str], cards: dict[str, str | None], req: PlanRequest, ctx: ShoppingContext
) -> dict[str, Any]:
    from cartroute.evals.e1_llm_vs_solver import score_plan  # E1's single cost function

    s = score_plan(assign, cards, req, ctx)
    stores = sorted(set(assign.values()))
    out: dict[str, Any] = {
        "baseline": name,
        "feasible": s.cost is not None,
        "stops": s.stops,
        "stores": stores,
        "store_names": [ctx.stores[x].name for x in stores if x in ctx.stores],
        "travel_miles": round(s.miles, 3),
        "objective": round(s.cost, 4) if s.cost is not None else None,
        "violations": s.violations,
    }
    if s.cost is not None:
        out["net_cost"] = round(s.cost - req.stop_penalty_usd * s.stops - req.mile_cost_usd * s.miles, 2)
    return out


def _solver_baseline(name: str, req: PlanRequest, ctx: ShoppingContext) -> dict[str, Any]:
    from cartroute.evals.e1_llm_vs_solver import plan_assignment

    plan = solve(req, ctx)
    if plan.status is not PlanStatus.OPTIMAL:
        return {"baseline": name, "feasible": False, "stops": 0, "objective": None, "violations": []}
    a, c = plan_assignment(plan)
    out = _scored(name, a, c, req, ctx)
    out["solver_objective"] = round(plan.objective, 4)
    return out


def snapshot_rows(snap: Snapshot) -> list[dict[str, Any]]:
    """One row per shopping list in the snapshot, with every baseline costed on the same formula."""
    problems = problems_from_snapshot(snap, SNAPSHOT_STOPS)
    rows = []
    for list_id in snap.lists:
        mine = {p.req.max_stops: p for p in problems if p.list_id == list_id and p.req is not None}
        if 3 not in mine:
            rows.append({"list_id": list_id, "synthetic_list": True, "error": "nothing on the list priced"})
            continue
        p3 = mine[3]
        req, ctx = p3.req, p3.ctx
        assert req is not None
        baselines = {
            "optimal": _solver_baseline("optimal", req, ctx),
            "optimal_k2": _solver_baseline("optimal_k2", req.model_copy(update={"max_stops": 2}), ctx),
            "single_cheapest": _solver_baseline(
                "single_cheapest", req.model_copy(update={"max_stops": 1}), ctx
            ),
        }
        near = nearest_store_id(req, ctx)
        if near is not None:
            baselines["nearest_store"] = _solver_baseline(
                "nearest_store", req.model_copy(update={"max_stops": 1, "required_store_ids": (near,)}), ctx
            )
            selected = select_observations(ctx.prices)
            baselines["nearest_store"]["store"] = near
            baselines["nearest_store"]["store_name"] = ctx.stores[near].name
            baselines["nearest_store"]["items_stocked"] = sum(
                cheapest_purchase(i, near, selected, ctx.memberships, req.plan_date) is not None
                for i in req.items
            )
        g_assign, g_cards, _ = greedy_cheapest_assignment(req, ctx)
        baselines["greedy_cheapest"] = _scored("greedy_cheapest", g_assign, g_cards, req, ctx)
        opt = baselines["optimal"]["objective"]
        row: dict[str, Any] = {
            "list_id": list_id,
            "synthetic_list": True,
            "n_items": len(p3.items),
            "n_priced": len(p3.priced_items),
            "unpriced": [i for i in p3.items if i not in p3.priced_items],
            "stop_penalty_usd": req.stop_penalty_usd,
            "mile_cost_usd": req.mile_cost_usd,
            "baselines": baselines,
        }
        for name, b in baselines.items():
            if name != "optimal" and opt is not None and b.get("objective") is not None:
                row[f"objective_gap_{name}"] = round(b["objective"] - opt, 4)
        rows.append(row)
    return rows


SNAPSHOT_BASELINES = ("optimal_k2", "single_cheapest", "nearest_store", "greedy_cheapest")


def _b_cell(b: dict[str, Any] | None) -> str:
    if b is None:
        return "n/a"
    if b.get("objective") is None:
        extra = f", stocks {b['items_stocked']} items" if "items_stocked" in b else ""
        return f"infeasible{extra}"
    flag = " ⚠ " + "; ".join(b["violations"]) if b.get("violations") else ""
    return f"{b['stops']} / {b['travel_miles']:.1f} / ${b['net_cost']:.2f} / **{b['objective']:.2f}**{flag}"


def snapshot_summary(rows: list[dict[str, Any]], snap: Snapshot, snapshot_path: Path) -> str:
    ok = [r for r in rows if "error" not in r]
    lines = [
        "# E0 on a real-price market snapshot — baselines vs the exact solver (no LLM)",
        "",
        f"> **Prices are REAL** (`{snapshot_path.name}`, captured {snap.captured_at.isoformat()}, "
        "cited URLs). **The shopping lists are SYNTHETIC** (invented, hand-written), so this run lives in "
        "`runs/synthetic/`. Stores: nearest store of each brand. Cards: 4 real cards (issuer rates).",
        "",
        f"Cost formula (E1's `score_plan`): net basket $ after perks and the best accepted card + "
        f"λ·stops + μ·round-trip miles, with λ = ${ok[0]['stop_penalty_usd'] if ok else '?'}/stop and "
        f"μ = ${ok[0]['mile_cost_usd'] if ok else '?'}/mi (the solver defaults).",
        "",
        "Cell = stops / round-trip miles / net basket $ / **objective $**.",
        "",
        "| List | Priced items | Optimal (k=3) | Optimal (k=2) | Best single store | Nearest store | "
        "Greedy per-item cheapest |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        if "error" in r:
            lines.append(f"| {r['list_id']} | error: {r['error']} | | | | | |")
            continue
        b = r["baselines"]
        near = b.get("nearest_store")
        near_cell = _b_cell(near) + (f" ({near['store_name']})" if near else "")
        lines.append(
            f"| {r['list_id']} | {r['n_priced']}/{r['n_items']} | {_b_cell(b['optimal'])} "
            f"({', '.join(b['optimal'].get('store_names', []))}) | {_b_cell(b['optimal_k2'])} | "
            f"{_b_cell(b['single_cheapest'])} | {near_cell} | {_b_cell(b['greedy_cheapest'])} |"
        )
    lines += [
        "",
        "## Objective gap of each baseline over the optimal plan (k=3)",
        "",
        "Mean over lists with a feasible baseline; 95% percentile-bootstrap CI over lists. With n ≤ 3 lists "
        "the CI only shows the spread of 3 numbers: descriptive, not inferential.",
        "",
        "| Baseline | n feasible / lists | Gap per list $ | Mean gap $ [95% CI] | Mean gap % of optimal |",
        "|---|---|---|---|---|",
    ]
    for name in SNAPSHOT_BASELINES:
        gaps = [r[f"objective_gap_{name}"] for r in ok if f"objective_gap_{name}" in r]
        pct = [
            100 * r[f"objective_gap_{name}"] / r["baselines"]["optimal"]["objective"]
            for r in ok
            if f"objective_gap_{name}" in r
        ]
        lines.append(
            f"| {name} | {len(gaps)}/{len(ok)} | {', '.join(f'{g:.2f}' for g in gaps) or '—'} | "
            f"{fmt_ci(bootstrap_ci(gaps))} | {mean(pct):.1f}% |"
            if gaps
            else f"| {name} | 0/{len(ok)} | — | n/a | n/a |"
        )
    greedy_viol = [r["list_id"] for r in ok if r["baselines"]["greedy_cheapest"].get("violations")]
    if greedy_viol:
        lines += [
            "",
            f"Greedy per-item cheapest breaks the 3-stop limit on: {', '.join(greedy_viol)} "
            "(costed anyway, with all its stops and miles).",
        ]
    lines += ["", "Deterministic: re-running on the same commit and snapshot gives identical numbers."]
    return "\n".join(lines) + "\n"


def run_e0_snapshot(snapshot_path: Path, out_root: Path, repo_dir: Path = Path(".")) -> Path:
    snap = load_snapshot(snapshot_path)
    rows = snapshot_rows(snap)
    writer = RunWriter(
        experiment="e0_baselines_snapshot",
        root=out_root,
        repo_dir=repo_dir,
        config={
            "snapshot": snapshot_path.name,
            "home": list(snap.home),
            "radius_miles": snap.radius_miles,
            "stores": "nearest store per brand",
            "max_stops": list(SNAPSHOT_STOPS),
            "baselines": ["optimal", *SNAPSHOT_BASELINES],
            "cost_function": "cartroute.evals.e1_llm_vs_solver.score_plan",
            "cards": "evals/datasets/real/card_rates_gold.yaml (4 real cards), memberships costco+prime",
        },
        datasets=snapshot_datasets(snap, snapshot_path),
    )
    for r in rows:
        writer.add(r)
    return writer.write(snapshot_summary(rows, snap, snapshot_path))
