"""Judge harness: dataset balance, κ maths, labelling round trip. Rows are SYNTHETIC test values."""

from __future__ import annotations

import csv
import json

import pytest

from cartroute.evals.judge import (
    Verdict,
    agreement,
    build_dataset,
    cohen_kappa,
    export_for_labelling,
    judge,
    kappa_ci,
    load_labels,
)


def scans(n=10):
    rows = [
        {"item": f"i{k}", "product_name": f"P{k}", "price": 2.0 + k, "per": "each", "source_kind": "website"}
        for k in range(n)
    ]
    return [
        {"brand_key": "safeway", "notes": "Safeway prices: ...", "prices": rows},
        {"brand_key": "x", "notes": "", "prices": rows},
    ]  # no notes → not usable for judging


def test_dataset_is_balanced_and_marks_perturbed_rows():
    items = build_dataset(scans(), n=8)
    assert len(items) == 8 and sum(x["perturbed"] for x in items) == 4
    assert all(x["brand"] == "safeway" for x in items)
    assert all("perturbation" in x["row"] for x in items if x["perturbed"])
    assert build_dataset(scans(), n=8) == items  # deterministic


def test_cohen_kappa_known_values():
    assert cohen_kappa(["S", "S", "N", "N"], ["S", "S", "N", "N"]) == 1.0
    assert cohen_kappa(["S", "N", "S", "N"], ["N", "S", "N", "S"]) == pytest.approx(-1.0)
    assert cohen_kappa(["S", "S", "S", "N"], ["S", "S", "N", "N"]) == pytest.approx(0.5)
    k, lo, hi = kappa_ci(["S", "N"] * 20, ["S", "N"] * 19 + ["N", "S"])
    assert lo <= k <= hi <= 1.0


def test_labelling_csv_round_trip_and_agreement(tmp_path):
    items = build_dataset(scans(), n=6)
    path = tmp_path / "labels.csv"
    export_for_labelling(items, path)
    rows = list(csv.DictReader(path.open()))
    for r in rows:
        r["label_owner"] = r["label_second"] = (
            "SUPPORTED" if "family" not in r["product"] and float(r["price"]) < 20 else "NOT_SUPPORTED"
        )
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    labels = load_labels(path)
    judged = {i: r["label_owner"] for i, r in labels.items()}
    out = agreement(judged, labels)
    assert out["n"] == 6 and out["human_human"][0] in (1.0,) and out["judge_owner"][0] == 1.0
    assert agreement(judged, {})["n"] == 0


def test_judge_reasons_before_verdict():
    class Fake:
        def with_structured_output(self, schema):
            return self

        def invoke(self, messages):
            assert "Research notes" in messages[1].content and "Price: $" in messages[1].content
            return Verdict(reasoning="notes say $2.00", verdict="SUPPORTED")

    item = build_dataset(scans(), n=2)[0]
    assert judge(Fake(), item).verdict == "SUPPORTED"
    assert list(Verdict.model_fields) == ["reasoning", "verdict"]  # reasoning is generated first


def test_results_table_is_built_from_run_folders(tmp_path):
    from cartroute.evals.harness import DatasetRef, RunWriter
    from cartroute.evals.results import render

    RunWriter("e9", tmp_path / "runs", datasets=[DatasetRef("d", False, "x")]).write(
        "# E9\n\n**adopt B** (95% CI 1% to 2%)\n"
    )
    RunWriter("e8", tmp_path / "runs" / "synthetic", datasets=[DatasetRef("s", True, "x")]).write(
        "# E8\n\nRecall 90%\n"
    )
    out = render(tmp_path / "runs")
    assert "| e9 | real |" in out and "adopt B" in out and "| e8 | synthetic |" in out and "Recall 90%" in out


def _run(folder, name, experiment, summary):
    d = folder / name
    d.mkdir(parents=True)
    d.joinpath("meta.json").write_text(
        json.dumps({"experiment": experiment, "any_synthetic": "synthetic" in str(folder)})
    )
    d.joinpath("summary.md").write_text(summary)


def test_results_pick_the_latest_run_per_experiment_across_folders_and_clean_headlines(tmp_path):
    from cartroute.evals.results import collect, headline, render

    root = tmp_path / "runs"
    _run(root, "20261202T000000000000Z_e5", "e5", "Recall 80%\n")  # newer, in runs/
    _run(root / "synthetic", "20261201T000000000000Z_e5", "e5", "Recall 10%\n")  # older, read later
    _run(root / "synthetic", "20261203T000000000000Z_e6", "e6", "| arm | **adopt** 3/4 |\n")
    _run(root, "20261201T000000000000Z_e6", "e6", "Recall 5%\n")
    got = {r["meta"]["experiment"]: r["dir"].name for r in collect(root)}
    assert got == {"e5": "20261202T000000000000Z_e5", "e6": "20261203T000000000000Z_e6"}
    assert headline("| arm | **adopt B** 3/4 |") == "arm / adopt B 3/4"
    out = render(root)
    assert "**" not in out.split("|---|")[-1] and "Recall 80%" in out


def test_kappa_ci_survives_an_all_nan_bootstrap():
    k, lo, hi = kappa_ci([], [])
    assert k != k and lo != lo and hi != hi  # NaN, not an IndexError


def test_agreement_reports_ai_labeller_separately_from_humans():
    labels = {
        "j0": {"label_owner": "", "label_second": "", "label_agent": "SUPPORTED"},
        "j1": {"label_owner": "", "label_second": "", "label_agent": "NOT_SUPPORTED"},
        "j2": {"label_owner": "", "label_second": "", "label_agent": "SUPPORTED"},
        "j3": {"label_owner": "", "label_second": "", "label_agent": ""},
    }
    judged = {"j0": "SUPPORTED", "j1": "NOT_SUPPORTED", "j2": "NOT_SUPPORTED", "j3": "SUPPORTED"}
    out = agreement(judged, labels)
    assert out["n"] == 0  # no human labels: the agent's labels never count as human
    ja = out["judge_agent"]
    assert ja["labeller"].endswith("not human") and ja["n"] == 3
    assert ja["accuracy"] == pytest.approx(2 / 3)
    assert ja["kappa"][0] == pytest.approx(cohen_kappa(["S", "N", "N"], ["S", "N", "S"]))
    assert "judge_agent" not in agreement(judged, {"j0": {"label_owner": "SUPPORTED"}})
