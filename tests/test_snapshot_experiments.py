"""E0, the λ/μ sweep and solver verification on a recorded market snapshot (no LLM, no network).

The fixture is a SUBSET of the real Bellevue snapshot (3 brands, nearest store each; 2 synthetic lists cut
to 3 items): real cited prices, see tests/fixtures/recorded/README.md.
"""

import json
import shutil
from datetime import date

from cartroute.evals.baselines import greedy_cheapest_assignment, nearest_store_id, run_e0_snapshot
from cartroute.evals.e1_llm_vs_solver import plan_assignment, score_plan
from cartroute.evals.harness import check_runs
from cartroute.evals.market_snapshot import load_snapshot, problems_from_snapshot
from cartroute.evals.snapshot_verify import run_verify_snapshot
from cartroute.evals.sweep import run_sweep, snapshot_worlds
from cartroute.solver.solver import solve
from conftest import REPO

MINI = REPO / "tests" / "fixtures" / "recorded" / "market_snapshot_bellevue_2026-12-01T2020Z_mini.json"


def _rows(out):
    return [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]


def test_fixture_is_real_and_lists_are_labelled_synthetic():
    raw = json.loads(MINI.read_text())
    assert raw["prices_synthetic"] is False and all(x["synthetic"] for x in raw["lists"])
    prices = [p for scans in raw["scans"].values() for s in scans for p in s["prices"]]
    assert prices and all(p["source_url"].startswith("http") and p["captured_at"] for p in prices)


def test_e0_snapshot_baselines_are_never_better_than_optimal(tmp_path):
    out = run_e0_snapshot(MINI, tmp_path / "synthetic")
    meta = json.loads((out / "meta.json").read_text())
    assert meta["any_synthetic"] is True and meta["models"] == {}
    assert {d["synthetic"] for d in meta["datasets"]} == {True, False}  # real prices, synthetic lists
    rows = _rows(out)
    assert {r["list_id"] for r in rows} == {"weekly-staples", "family-mixed"}
    for r in rows:
        b = r["baselines"]
        assert b["optimal"]["objective"] == b["optimal"]["solver_objective"]  # one cost formula
        for name in ("optimal_k2", "single_cheapest", "nearest_store"):
            if b[name]["objective"] is not None:
                assert r[f"objective_gap_{name}"] >= -1e-6
        # greedy buys every item at its cheapest post-reward store: its basket can't cost more
        assert b["greedy_cheapest"]["net_cost"] <= b["optimal"]["net_cost"] + 1e-6
    fam = next(r for r in rows if r["list_id"] == "family-mixed")
    assert fam["baselines"]["nearest_store"]["objective"] is None  # Safeway has no cheddar price
    assert fam["baselines"]["nearest_store"]["items_stocked"] == 2
    summary = (out / "summary.md").read_text()
    assert "SYNTHETIC" in summary and "REAL" in summary and "infeasible, stocks 2 items" in summary
    assert check_runs(tmp_path) == []  # allowed under runs/synthetic/


def test_greedy_ignores_the_stop_limit_and_is_flagged():
    p = next(x for x in problems_from_snapshot(load_snapshot(MINI), (1,)) if x.list_id == "family-mixed")
    assert p.req is not None
    assign, cards, missing = greedy_cheapest_assignment(p.req, p.ctx)
    assert not missing and set(cards) == set(assign.values())
    # without Target: eggs + apples are cheapest at Safeway, which has no cheddar → greedy splits the basket
    target = next(s for s, st in p.ctx.stores.items() if st.chain_id == "target")
    req = p.req.model_copy(update={"banned_store_ids": (target,)})
    assign, cards, _ = greedy_cheapest_assignment(req, p.ctx)
    assert len(set(assign.values())) > 1
    s = score_plan(assign, cards, req, p.ctx)
    assert s.cost is not None and any(v.startswith("too_many_stops") for v in s.violations)
    assert s.cost >= solve(req, p.ctx).objective - 1e-6
    near = nearest_store_id(p.req, p.ctx)
    assert near is not None and p.ctx.stores[near].chain_id == "safeway"
    plan = solve(p.req, p.ctx)
    assert score_plan(*plan_assignment(plan), p.req, p.ctx).cost is not None


def test_sweep_reads_snapshot_json(tmp_path):
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    shutil.copy(MINI, snaps / MINI.name)
    (snaps / "not_a_snapshot.json").write_text('{"prices_synthetic": true}')
    found, notes = snapshot_worlds(snaps)
    assert [n for n, _ in found] == [MINI.stem] and any("not_a_snapshot" in n for n in notes)
    out = run_sweep(None, snaps, tmp_path, date(2026, 12, 1), [0, 5, 40], [0, 0.67, 12])
    rows = _rows(out)
    assert rows and all(r["world"] == f"snapshot:{MINI.stem}" and r["prices_real"] for r in rows)
    meta = json.loads((out / "meta.json").read_text())
    assert meta["any_synthetic"] is True
    for lst in {r["list_id"] for r in rows}:
        for mu in (0, 0.67, 12):
            stops = [r["stops"] for r in rows if r["list_id"] == lst and r["mile_cost_usd"] == mu]
            assert stops == sorted(stops, reverse=True)
        assert all(r.get("price_premium_usd", 0) >= 0 for r in rows if r["list_id"] == lst)
    summary = (out / "summary.md").read_text()
    assert "REAL recorded prices" in summary and f"Overall · snapshot:{MINI.stem}" in summary


def test_verify_snapshot_agrees_with_brute_force_and_milp(tmp_path):
    out = run_verify_snapshot(MINI, tmp_path, stops=(1, 2), milp_lambdas=(0.0, 5.0))
    rows = _rows(out)
    assert {r["check"] for r in rows} == {"brute_force", "milp_travel_free"}
    assert len([r for r in rows if r["check"] == "milp_travel_free"]) == 2 * 2 * 2  # lists × k × λ
    assert all(r["agree"] for r in rows)
    assert "Disagreements: 0." in (out / "summary.md").read_text()


def test_cli_e0_snapshot_and_verify_snapshot(tmp_path, capsys):
    from cartroute.cli import main

    assert main(["e0", "--snapshot", str(MINI), "--out", str(tmp_path)]) == 0
    assert "E0 on a real-price market snapshot" in capsys.readouterr().out
    assert main(["verify-snapshot", "--snapshot", str(MINI), "--stops", "1", "--out", str(tmp_path)]) == 0
    assert "Disagreements: 0." in capsys.readouterr().out
