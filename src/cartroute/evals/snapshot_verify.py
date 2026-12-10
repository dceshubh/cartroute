"""Solver verification on a recorded real-price market snapshot. No LLM involved.

For every shopping list × max_stops, the exact solver's objective is checked against two independent
verifiers (`cartroute.solver.verify`):

  * brute force — every item → store assignment, every pack-count vector, with travel, at the solver
    defaults (λ=5, μ=0.67) and the four corners of the sweep grid;
  * MILP (PuLP + HiGHS) — the travel-free model (μ = 0), at every λ on a grid.

The prices are REAL (cited, dated); the lists are SYNTHETIC, so the run lives in runs/synthetic/.
Agreement means |solver − verifier| < tolerance, or both say infeasible.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from cartroute.domain.models import PlanStatus
from cartroute.evals.harness import RunWriter
from cartroute.evals.market_snapshot import load_snapshot, problems_from_snapshot, snapshot_datasets
from cartroute.evals.stats import fmt_ci, wilson_ci
from cartroute.solver.solver import solve
from cartroute.solver.verify import brute_force_objective, milp_objective

TOL = 1e-4
DEFAULT_STOPS = (1, 2, 3)
DEFAULT_MILP_LAMBDAS = (0.0, 1.0, 2.5, 5.0, 10.0, 20.0, 40.0)
# brute force (with travel) at (λ, μ): the solver defaults plus the corners of the sweep grid
DEFAULT_BF_GRID = ((5.0, 0.67), (0.0, 0.0), (0.0, 12.0), (40.0, 0.0), (40.0, 12.0))


def _agree(solver_obj: float | None, verifier_obj: float | None, tol: float) -> bool:
    if solver_obj is None or verifier_obj is None:
        return solver_obj is None and verifier_obj is None
    return abs(solver_obj - verifier_obj) < tol


def verify_rows(
    snap: Any,
    stops: tuple[int, ...] = DEFAULT_STOPS,
    milp_lambdas: tuple[float, ...] = DEFAULT_MILP_LAMBDAS,
    tol: float = TOL,
    bf_grid: tuple[tuple[float, float], ...] = DEFAULT_BF_GRID,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for p in problems_from_snapshot(snap, stops):
        req, ctx = p.req, p.ctx
        assert req is not None
        for lam, mu in bf_grid:
            rb = req.model_copy(update={"stop_penalty_usd": lam, "mile_cost_usd": mu})
            plan = solve(rb, ctx)
            s_obj = plan.objective if plan.status is PlanStatus.OPTIMAL else None
            t = time.perf_counter()
            bf = brute_force_objective(rb, ctx)
            rows.append(
                {
                    "list_id": p.list_id,
                    "synthetic_list": True,
                    "max_stops": req.max_stops,
                    "check": "brute_force",
                    "stop_penalty_usd": lam,
                    "mile_cost_usd": mu,
                    "solver_status": plan.status.value,
                    "solver_objective": s_obj,
                    "verifier_objective": bf,
                    "abs_diff": abs(s_obj - bf) if s_obj is not None and bf is not None else None,
                    "agree": _agree(s_obj, bf, tol),
                    "verifier_seconds": round(time.perf_counter() - t, 3),
                    "solver_stores": [s.store_id for s in plan.stops],
                }
            )
        for lam in milp_lambdas:
            r0 = req.model_copy(update={"mile_cost_usd": 0.0, "stop_penalty_usd": lam})
            p0 = solve(r0, ctx)
            s0 = p0.objective if p0.status is PlanStatus.OPTIMAL else None
            t = time.perf_counter()
            m0 = milp_objective(r0, ctx)
            rows.append(
                {
                    "list_id": p.list_id,
                    "synthetic_list": True,
                    "max_stops": req.max_stops,
                    "check": "milp_travel_free",
                    "stop_penalty_usd": lam,
                    "mile_cost_usd": 0.0,
                    "solver_status": p0.status.value,
                    "solver_objective": s0,
                    "verifier_objective": m0,
                    "abs_diff": abs(s0 - m0) if s0 is not None and m0 is not None else None,
                    "agree": _agree(s0, m0, tol),
                    "verifier_seconds": round(time.perf_counter() - t, 3),
                    "solver_stores": [s.store_id for s in p0.stops],
                }
            )
    return rows


def summarize(rows: list[dict[str, Any]], snapshot_name: str, tol: float) -> str:
    lines = [
        "# Solver verification on a real-price market snapshot (no LLM)",
        "",
        f"> **Prices are REAL** (`{snapshot_name}`); **the lists are SYNTHETIC** (invented). Run in "
        "`runs/synthetic/`.",
        "",
        f"Agreement = |solver − verifier| < {tol:g}, or both infeasible. Brute force includes travel "
        "(solver defaults λ=5, μ=0.67, plus the sweep-grid corners λ∈{0,40} × μ∈{0,12}); MILP is "
        "travel-free (μ = 0) at each λ on the grid. Cases share the same 3 lists, so the Wilson CI treats "
        "correlated checks as independent: read it as a rough bound only.",
        "",
        "| Check | Cases | Agree | Agreement [95% Wilson CI] | Max |diff| | Both infeasible |",
        "|---|---|---|---|---|---|",
    ]
    for check in ("brute_force", "milp_travel_free"):
        mine = [r for r in rows if r["check"] == check]
        k = sum(r["agree"] for r in mine)
        diffs = [r["abs_diff"] for r in mine if r["abs_diff"] is not None]
        lines.append(
            f"| {check} | {len(mine)} | {k} | {fmt_ci(wilson_ci(k, len(mine)), pct=True, digits=1)} | "
            f"{f'{max(diffs):.2e}' if diffs else 'n/a'} | "
            f"{sum(r['solver_objective'] is None and r['verifier_objective'] is None for r in mine)} |"
            if mine
            else f"| {check} | 0 | 0 | n/a | n/a | 0 |"
        )
    lines += [
        "",
        "## Brute force (with travel) at the solver defaults (λ=5, μ=0.67), per list × max_stops",
        "",
        "| List | max_stops | Solver $ | Brute force $ | Agree | Brute-force seconds |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        if r["check"] != "brute_force" or (r["stop_penalty_usd"], r["mile_cost_usd"]) != (5.0, 0.67):
            continue
        s = "infeasible" if r["solver_objective"] is None else f"{r['solver_objective']:.4f}"
        v = "infeasible" if r["verifier_objective"] is None else f"{r['verifier_objective']:.4f}"
        lines.append(
            f"| {r['list_id']} | {r['max_stops']} | {s} | {v} | {'yes' if r['agree'] else '**NO**'} | "
            f"{r['verifier_seconds']:.1f} |"
        )
    bad = [r for r in rows if not r["agree"]]
    lines += ["", f"Disagreements: {len(bad)}."]
    for r in bad:
        lines.append(
            f"- {r['check']} {r['list_id']} k={r['max_stops']} λ={r['stop_penalty_usd']:g}: "
            f"solver {r['solver_objective']} vs {r['verifier_objective']}"
        )
    return "\n".join(lines) + "\n"


def run_verify_snapshot(
    snapshot_path: Path,
    out_root: Path,
    stops: tuple[int, ...] = DEFAULT_STOPS,
    milp_lambdas: tuple[float, ...] = DEFAULT_MILP_LAMBDAS,
    tol: float = TOL,
) -> Path:
    snap = load_snapshot(snapshot_path)
    rows = verify_rows(snap, stops, milp_lambdas, tol)
    writer = RunWriter(
        experiment="solver_verify_snapshot",
        root=out_root,
        config={
            "snapshot": snapshot_path.name,
            "max_stops": list(stops),
            "milp_stop_penalties_usd": list(milp_lambdas),
            "brute_force_grid": [list(x) for x in DEFAULT_BF_GRID],
            "tolerance": tol,
            "stores": "nearest store per brand",
            "verifiers": "cartroute.solver.verify: brute_force_objective (with travel), milp_objective (μ=0)",
        },
        datasets=snapshot_datasets(snap, snapshot_path),
    )
    for r in rows:
        writer.add(r)
    return writer.write(summarize(rows, snapshot_path.name, tol))
