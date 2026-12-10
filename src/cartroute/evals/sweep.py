"""λ/μ sweep: how the exact planner trades basket price against stops and driving. No LLM involved.

λ = stop penalty ($ per stop), μ = mile cost ($ per mile driven). For every shopping list in a world and
every (λ, μ) on a grid, solve exactly and record stops, round-trip miles, net basket cost and the objective
(net cost + λ·stops + μ·miles). The "price premium" is how much more the basket costs than the
cheapest basket the planner can buy within max_stops (the λ = μ = 0 plan): what the shopper pays to drive
less.

Worlds: the SYNTHETIC demo world, plus every real recorded market snapshot under
evals/datasets/real/market_snapshots/: a world directory (stores.yaml + products.jsonl) or a recorded
snapshot JSON (`cartroute record-market`; REAL prices, SYNTHETIC lists, max_stops = 3).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from statistics import mean
from typing import Any

from cartroute.data.world import World, load_world, plan_request_for, resolve_list
from cartroute.domain.models import PlanRequest, PlanStatus
from cartroute.evals.harness import DatasetRef, RunWriter
from cartroute.evals.market_snapshot import load_snapshot, problems_from_snapshot, snapshot_datasets
from cartroute.solver.context import ShoppingContext
from cartroute.solver.solver import solve

SNAPSHOT_MAX_STOPS = 3


def parse_grid(text: str) -> list[float]:
    vals = sorted({float(x) for x in text.split(",") if x.strip()})
    if not vals or any(v < 0 for v in vals):
        raise ValueError(f"grid must be non-negative numbers: {text!r}")
    return vals


def _is_snapshot_json(p: Path) -> bool:
    try:
        return json.loads(p.read_text()).get("prices_synthetic") is False
    except (OSError, ValueError, AttributeError):
        return False


def snapshot_worlds(snapshots: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    """Real snapshots: world directories (stores.yaml + products.jsonl) and recorded snapshot JSON files.

    Returns (name, path) pairs and notes about anything skipped."""
    if not snapshots.is_dir():
        return [], [f"no real market snapshots at {snapshots}; swept the demo world only"]
    found, notes = [], []
    for d in sorted(snapshots.iterdir()):
        if d.is_dir():
            if (d / "stores.yaml").exists() and (d / "products.jsonl").exists():
                found.append((d.name, d))
            else:
                notes.append(f"{d.name}: not a world directory (needs stores.yaml, products.jsonl); skipped")
        elif d.suffix == ".json":
            if _is_snapshot_json(d):
                found.append((d.stem, d))
            else:
                notes.append(f"{d.name}: not a real-price market snapshot (prices_synthetic: false); skipped")
    if not found:
        notes.append(f"{snapshots} has no loadable snapshots; swept the demo world only")
    return found, notes


def sweep_case(
    world_id: str,
    synthetic: bool,
    list_id: str,
    req: PlanRequest,
    ctx: ShoppingContext,
    lambdas: list[float],
    mus: list[float],
    extra: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Solve one planning request at every (λ, μ) on the grid."""
    rows = []
    base = None
    for lam in lambdas:
        for mu in mus:
            plan = solve(req.model_copy(update={"stop_penalty_usd": lam, "mile_cost_usd": mu}), ctx)
            row = {
                "world": world_id,
                "synthetic": synthetic,
                **(extra or {}),
                "list_id": list_id,
                "max_stops": req.max_stops,
                "stop_penalty_usd": lam,
                "mile_cost_usd": mu,
                "status": plan.status.value,
                "stops": len(plan.stops),
                "stores": [s.store_id for s in plan.stops],
                "travel_miles": round(plan.travel_miles, 2),
                "net_cost": plan.net_cost,
                "objective": round(plan.objective, 4),
                "unavailable": list(plan.unavailable_item_ids),
            }
            if plan.status is PlanStatus.OPTIMAL and lam == lambdas[0] and mu == mus[0]:
                base = plan
            if (
                base is not None
                and plan.status is PlanStatus.OPTIMAL
                and plan.unavailable_item_ids == base.unavailable_item_ids
            ):
                row["price_premium_usd"] = round(plan.net_cost - base.net_cost, 2)
            rows.append(row)
    return rows


def sweep_world(
    world_id: str, world: World, plan_date: date, lambdas: list[float], mus: list[float]
) -> list[dict[str, Any]]:
    ctx = world.context()
    rows = []
    for lst in world.lists:
        res = resolve_list(lst, world.products)
        if not res.items:
            continue
        req = plan_request_for(world, res.items, plan_date)
        rows += sweep_case(world_id, world.synthetic, lst.list_id, req, ctx, lambdas, mus)
    return rows


def sweep_snapshot(
    world_id: str, path: Path, lambdas: list[float], mus: list[float], max_stops: int = SNAPSHOT_MAX_STOPS
) -> tuple[list[dict[str, Any]], list[DatasetRef]]:
    """Sweep every list of a recorded snapshot JSON (real prices; lists are synthetic, so rows are too)."""
    snap = load_snapshot(path)
    rows = []
    for p in problems_from_snapshot(snap, (max_stops,)):
        assert p.req is not None
        extra = {"prices_real": True, "n_priced": len(p.priced_items), "n_items": len(p.items)}
        rows += sweep_case(world_id, True, p.list_id, p.req, p.ctx, lambdas, mus, extra)
    return rows, snapshot_datasets(snap, path)


def run_sweep(
    demo_world: Path | None,
    snapshots: Path,
    out_root: Path,
    plan_date: date,
    lambdas: list[float],
    mus: list[float],
) -> Path:
    """Sweep the demo world (unless `demo_world` is None) and every real snapshot under `snapshots`."""
    rows: list[dict[str, Any]] = []
    datasets: list[DatasetRef] = []
    world_ids: list[str] = []
    if demo_world is not None:
        demo = load_world(demo_world)
        rows += sweep_world(demo_world.name, demo, plan_date, lambdas, mus)
        datasets += [DatasetRef(f"{demo_world.name}/{x.list_id}", x.synthetic, x.source) for x in demo.lists]
        world_ids.append(demo_world.name)
    snaps, notes = snapshot_worlds(snapshots)
    for name, d in snaps:
        wid = f"snapshot:{name}"
        try:
            if d.is_dir():
                w = load_world(d)
                rows += sweep_world(wid, w, plan_date, lambdas, mus)
                datasets += [DatasetRef(f"{wid}/{x.list_id}", x.synthetic, x.source) for x in w.lists]
            else:
                srows, sdata = sweep_snapshot(wid, d, lambdas, mus)
                rows += srows
                datasets += sdata
                notes.append(
                    f"{name}: REAL prices (recorded {d.name}), SYNTHETIC lists, nearest store per brand, "
                    f"max_stops={SNAPSHOT_MAX_STOPS}, plan date = capture date"
                )
        except (ValueError, KeyError) as e:
            notes.append(f"{name}: failed to load ({e}); skipped")
            continue
        world_ids.append(wid)
    run = RunWriter(
        "lambda_mu_sweep",
        out_root,
        config={
            "plan_date": plan_date.isoformat(),
            "stop_penalties_usd": lambdas,
            "mile_costs_usd": mus,
            "worlds": world_ids,
            "notes": notes,
        },
        datasets=datasets,
    )
    for r in rows:
        run.add(r)
    return run.write(summary(rows, lambdas, mus, notes, demo_world is not None))


def _cell(rows: list[dict[str, Any]]) -> str:
    r = rows[0]
    if r["status"] != "optimal":
        return "infeasible"
    prem = r.get("price_premium_usd")
    return f"{r['stops']} / {r['travel_miles']:.1f} / ${r['net_cost']:.2f}" + (
        f" (+{prem:.2f})" if prem else ""
    )


def _overall(ok: list[dict[str, Any]], lambdas: list[float], mus: list[float]) -> list[str]:
    lines = ["| λ | mean stops | mean miles | mean net $ | mean premium $ |", "|---|---|---|---|---|"]
    mid_mu = mus[len(mus) // 2]
    for lam in lambdas:
        sel = [r for r in ok if r["stop_penalty_usd"] == lam and r["mile_cost_usd"] == mid_mu]
        if sel:
            prem = [r["price_premium_usd"] for r in sel if "price_premium_usd" in r]
            lines.append(
                f"| {lam:g} (μ={mid_mu:g}) | {mean(r['stops'] for r in sel):.2f} | "
                f"{mean(r['travel_miles'] for r in sel):.1f} | {mean(r['net_cost'] for r in sel):.2f} | "
                f"{mean(prem) if prem else 0:.2f} |"
            )
    lines += ["", "| μ | mean stops | mean miles | mean net $ | mean premium $ |", "|---|---|---|---|---|"]
    mid_lam = lambdas[len(lambdas) // 2]
    for mu in mus:
        sel = [r for r in ok if r["stop_penalty_usd"] == mid_lam and r["mile_cost_usd"] == mu]
        if sel:
            prem = [r["price_premium_usd"] for r in sel if "price_premium_usd" in r]
            lines.append(
                f"| {mu:g} (λ={mid_lam:g}) | {mean(r['stops'] for r in sel):.2f} | "
                f"{mean(r['travel_miles'] for r in sel):.1f} | {mean(r['net_cost'] for r in sel):.2f} | "
                f"{mean(prem) if prem else 0:.2f} |"
            )
    return lines


def summary(
    rows: list[dict[str, Any]], lambdas: list[float], mus: list[float], notes: list[str], synthetic: bool
) -> str:
    lines = ["# λ/μ sweep (exact solver, no LLM)", ""]
    if synthetic:
        lines += [
            "> **SYNTHETIC DATA** (demo world): shows how the planner responds to λ and μ; not a result "
            "about real prices.",
            "",
        ]
    if any(r.get("prices_real") for r in rows):
        lines += [
            "> **Snapshot worlds:** REAL recorded prices (cited, dated) with SYNTHETIC (invented) shopping "
            "lists. Describes the planner on real prices; not a real user's trips.",
            "",
        ]
    lines += [f"- {n}" for n in notes] + [""]
    lines += [
        "Cell = stops / round-trip miles / net basket $ (+ price premium over the λ=μ=0 plan). "
        "λ = $ per stop, μ = $ per mile.",
        "",
    ]
    for key in dict.fromkeys((r["world"], r["list_id"]) for r in rows):
        mine = [r for r in rows if (r["world"], r["list_id"]) == key]
        lines += [f"## {key[0]} · {key[1]}", ""]
        lines.append("| λ \\ μ | " + " | ".join(f"{m:g}" for m in mus) + " |")
        lines.append("|---" * (len(mus) + 1) + "|")
        for lam in lambdas:
            cells = [
                _cell([r for r in mine if r["stop_penalty_usd"] == lam and r["mile_cost_usd"] == mu])
                for mu in mus
            ]
            lines.append(f"| {lam:g} | " + " | ".join(cells) + " |")
        lines.append("")
    for world in dict.fromkeys(r["world"] for r in rows):
        ok = [r for r in rows if r["world"] == world and r["status"] == "optimal"]
        lines += [f"## Overall · {world} (mean over lists)", ""] + _overall(ok, lambdas, mus) + [""]
    lines += ["Deterministic: re-running on the same commit gives identical numbers."]
    return "\n".join(lines) + "\n"
