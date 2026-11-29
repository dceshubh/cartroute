import json
from datetime import date

from cartroute.data.world import load_world
from cartroute.evals.baselines import run_e0
from cartroute.evals.harness import RunWriter, check_runs
from conftest import DEMO_WORLD


def test_run_writer_and_check_runs(tmp_path):
    w = RunWriter("unit", tmp_path, models={"router": "gpt-5-nano"})
    w.add({"x": 1})
    out = w.write("# s\n")
    meta = json.loads((out / "meta.json").read_text())
    assert meta["n_results"] == 1 and "git_sha" in meta and meta["any_synthetic"] is False
    assert check_runs(tmp_path) == []

    fake = RunWriter("fake", tmp_path / "f", models={"router": "fake-list-chat-model"})
    fake.write("x")
    assert any("fake model" in p for p in check_runs(tmp_path / "f"))

    from cartroute.evals.harness import DatasetRef

    syn = RunWriter("syn", tmp_path / "s", datasets=[DatasetRef("l", synthetic=True, source="demo")])
    syn.write("x")
    syn.write("x")  # back-to-back runs must not collide
    assert len(check_runs(tmp_path / "s")) == 2
    assert check_runs(tmp_path / "s", allow_synthetic=True) == []

    (tmp_path / "bad" / "r1").mkdir(parents=True)
    (tmp_path / "bad" / "r1" / "meta.json").write_text("{}")
    (tmp_path / "bad" / "r1" / "results.jsonl").write_text("")
    assert any("any_synthetic" in p for p in check_runs(tmp_path / "bad"))


def test_e0_on_demo_world(tmp_path):
    out = run_e0(load_world(DEMO_WORLD), tmp_path, date(2026, 11, 29))
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines()]
    assert {r["list_id"] for r in rows} == {"weekly-basics", "indian-pantry", "big-monthly-stockup"}
    meta = json.loads((out / "meta.json").read_text())
    assert meta["any_synthetic"] is True
    assert "SYNTHETIC" in (out / "summary.md").read_text()
    big = next(r for r in rows if r["list_id"] == "big-monthly-stockup")
    assert len(big["optimal"]["stops"]) == 2 and big["objective_saving_vs_single"] > 0
    summary = (out / "summary.md").read_text()
    assert "infeasible (one store can't supply the list)" in summary  # never rendered as $0.00
    assert "| 0.00 |" not in summary
    for r in rows:
        # optimal (k=3) can never be worse than the single-store plan on the same items
        if "objective_saving_vs_single" in r:
            assert r["objective_saving_vs_single"] >= -1e-6
