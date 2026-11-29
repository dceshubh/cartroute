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
from cartroute.domain.models import Plan, PlanStatus
from cartroute.evals.harness import DatasetRef, RunWriter
from cartroute.solver.solver import solve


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
