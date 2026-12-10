"""E1 (LLM-only vs solver) and E2 (multi-agent vs single agent), offline with fakes.

Store names come from the recorded real OSM response; every PRICE here is a SYNTHETIC test value, and the
fake models below can never produce a reportable run (check_runs rejects 'fake' model ids).
"""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime

from langchain_core.messages import AIMessage

from cartroute.agents.market import FoundPrice, group_brands
from cartroute.domain.models import PlanStatus
from cartroute.evals.e1_llm_vs_solver import (
    Assignment,
    CardChoice,
    LLMPlan,
    arm_stats,
    plan_assignment,
    problem_payload,
    problems_from_snapshot,
    run_e1,
    score_plan,
)
from cartroute.evals.e2_multi_agent import (
    FlakyRunnable,
    InjectedFault,
    StorePrice,
    run_e2,
    single_agent_scan,
    unit_price_diff,
)
from cartroute.evals.harness import check_runs
from cartroute.evals.market_snapshot import brand_to_json, gold_card_set, load_snapshot
from cartroute.evals.stats import bootstrap_ci, p95, quantile, wilson_ci
from cartroute.solver.solver import solve
from test_market import CHAINS, HOME, URL, found_stores

ITEMS = ["milk", "eggs", "tomatoes"]
PRICES = {  # SYNTHETIC: brand → item → price
    "safeway": {"milk": 4.0, "eggs": 5.0, "tomatoes": 2.0},
    "qfc": {"milk": 3.5, "eggs": 6.0},
    "target": {"eggs": 4.0, "tomatoes": 2.5},
}


def row(item, price):
    per = "lb" if item == "tomatoes" else "each"
    return {
        "item": item,
        "product_name": f"{item} (synthetic)",
        "price": price,
        "per": per,
        "amount": 1.0 if per == "lb" else None,
        "amount_unit": "lb" if per == "lb" else None,
        "on_sale": False,
        "source_kind": "store_website",
        "source_url": URL,
    }


def write_snapshot(tmp_path):
    brands = group_brands(found_stores(), CHAINS, HOME, max_brands=6)
    scans = [
        {"brand_key": b.key, "prices": [row(i, p) for i, p in PRICES.get(b.key, {}).items()]} for b in brands
    ]
    doc = {
        "snapshot_id": "test_synthetic",
        "prices_synthetic": False,  # loader contract; the values above are synthetic test data
        "captured_at": datetime(2026, 12, 1, tzinfo=UTC).isoformat(),
        "home": list(HOME),
        "area": "Bellevue, WA",
        "radius_miles": 5,
        "brands": [brand_to_json(b) for b in brands],
        "lists": [{"list_id": "t", "items": ITEMS, "synthetic": True}],
        "scans": {"t": scans},
    }
    path = tmp_path / "snap.json"
    path.write_text(json.dumps(doc))
    return path


def test_stats_helpers():
    assert quantile([1, 2, 3, 4], 0.5) == 2.5 and p95([1.0] * 5) == 1.0
    p, lo, hi = wilson_ci(0, 10)
    assert p == 0 and lo == 0 and 0.2 < hi < 0.35
    est, lo, hi = bootstrap_ci([1.0, 2.0, 3.0])
    assert est == 2.0 and 1.0 <= lo <= est <= hi <= 3.0


def test_gold_card_set_has_real_rates_and_network_rules():
    cards, rules = gold_card_set(CHAINS)
    assert {c.card_id for c in cards} == {
        "amazon-prime-visa",
        "costco-anywhere-visa",
        "apple-card",
        "chase-sapphire-preferred",
    }
    wf = next(r for r in rules if r.rule_id == "amazon-prime-visa-whole_foods")
    assert wf.points_per_dollar == 5 and wf.requires_membership == "prime"


def test_shared_cost_function_reproduces_the_solver_objective_and_flags_violations(tmp_path):
    snap = load_snapshot(write_snapshot(tmp_path))
    problems = problems_from_snapshot(snap, stops=(2,))
    p = problems[0]
    plan = solve(p.req, p.ctx)
    assert plan.status is PlanStatus.OPTIMAL
    a, c = plan_assignment(plan)
    s = score_plan(a, c, p.req, p.ctx)
    assert s.valid and abs(s.cost - plan.objective) < 1e-6

    ids = {lbl: iid for iid, lbl in p.labels.items()}
    qfc = next(sid for sid, st in p.ctx.stores.items() if st.chain_id == "qfc")
    safeway = next(sid for sid, st in p.ctx.stores.items() if st.chain_id == "safeway")
    target = next(sid for sid, st in p.ctx.stores.items() if st.chain_id == "target")
    bad = score_plan(
        {ids["milk"]: qfc, ids["eggs"]: target, ids["tomatoes"]: qfc},  # QFC sells no tomatoes
        {qfc: "apple-card", target: "made-up-card"},
        p.req,
        p.ctx,
    )
    kinds = {v.split(":")[0] for v in bad.violations}
    assert kinds == {"unavailable_item", "card_not_accepted"} and bad.cost is None
    three = score_plan(
        {ids["milk"]: qfc, ids["eggs"]: target, ids["tomatoes"]: safeway},
        {qfc: "apple-card", target: "apple-card", safeway: "apple-card"},
        p.req,
        p.ctx,
    )
    assert [v.split(":")[0] for v in three.violations] == ["too_many_stops"]
    assert three.cost is not None and three.cost > s.cost  # every plan is costed the same way
    payload = problem_payload(p.req, p.ctx)
    assert set(payload["prices"]) == set(ITEMS) and "home" in payload["road_miles"]


class FakePlanner:
    """Stands in for an LLM arm: returns a fixed structured plan."""

    def __init__(self, plan):
        self.plan = plan

    def with_structured_output(self, schema, include_raw=False):
        outer = self

        class R:
            def invoke(self, messages):
                return {"parsed": outer.plan, "raw": AIMessage(content=""), "parsing_error": None}

        return R()


def test_run_e1_scores_llm_plans_against_the_solver(tmp_path):
    path = write_snapshot(tmp_path)
    snap = load_snapshot(path)
    p = problems_from_snapshot(snap, stops=(2,))[0]
    plan = solve(p.req, p.ctx)
    a, c = plan_assignment(plan)
    perfect = LLMPlan(
        assignments=[Assignment(item=p.labels[i], store_id=s) for i, s in a.items()],
        cards=[CardChoice(store_id=s, card_id=k or "") for s, k in c.items()],
    )
    worse = LLMPlan(assignments=[Assignment(item=x, store_id=next(iter(c))) for x in ["milk"]], cards=[])
    out = run_e1(
        snap,
        path,
        {"fake-perfect": FakePlanner(perfect), "fake-worse": FakePlanner(worse)},
        tmp_path / "runs",
        repeats=2,
        stops=(2,),
        workers=2,
    )
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    good = arm_stats(rows, "fake-perfect")
    assert good["n"] == 2 and good["gap"][0] == 0 and good["n_violating"] == 0 and not good["solver_better"]
    assert arm_stats(rows, "fake-worse")["viol_rule"]
    meta = json.loads((out / "meta.json").read_text())
    assert meta["any_synthetic"] is True
    assert check_runs(tmp_path / "runs")  # synthetic lists + fake models: never reportable as-is
    assert "SYNTHETIC" in (out / "summary.md").read_text()


def test_flaky_runnable_injects_seeded_failures():
    class Inner:
        def invoke(self, x):
            return x

    f = FlakyRunnable(Inner(), 0.2, random.Random(1))
    ok = failed = 0
    for _ in range(500):
        try:
            f.invoke(1)
            ok += 1
        except InjectedFault:
            failed += 1
    assert f.calls == 500 and f.failed == failed and 70 < failed < 130


class FakeSearch:
    def __init__(self):
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        return AIMessage(content=[{"type": "text", "text": "notes", "annotations": [{"url": URL}]}])


class FakeMarketExtract:
    """Returns rows for the single agent (with `store`) or per-brand rows, from the SYNTHETIC table."""

    def with_structured_output(self, schema):
        class R:
            def invoke(self, messages):
                text = messages[1].content
                if schema.__name__ == "MarketPrices":
                    rows = [
                        StorePrice(store=s, item=i, found=True, price=p, source_url=URL)
                        for s, k in [("Safeway", "safeway"), ("Target", "target"), ("Nowhere Mart", "x")]
                        for i, p in PRICES.get(k, {"milk": 1.0}).items()
                    ]
                    return schema(prices=rows)
                store = text.split("\n")[0].removeprefix("Store: ").lower()
                key = next((k for k in PRICES if k in store.replace(" ", "")), None)
                rows = [
                    FoundPrice(item=i, found=True, price=p, source_url=URL)
                    for i, p in PRICES.get(key, {}).items()
                ]
                return schema(prices=rows)

        return R()


def test_single_agent_rows_are_validated_per_brand(tmp_path):
    snap = load_snapshot(write_snapshot(tmp_path))
    search = FakeSearch()
    scans = single_agent_scan(snap.brands, ITEMS, "Bellevue, WA", search, FakeMarketExtract())
    assert search.calls == 1 and len(scans) == len(snap.brands)
    got = {s["brand_key"]: {r["item"] for r in s["prices"]} for s in scans}
    assert got["safeway"] == set(PRICES["safeway"]) and got["target"] == set(PRICES["target"])
    assert got["qfc"] == set()  # the single agent didn't price QFC
    assert any("Nowhere Mart" in d for s in scans for d in s["dropped"])


def test_unit_price_diff_compares_on_a_common_unit():
    a = row("tomatoes", 2.0)
    b = {**row("tomatoes", 6.0), "per": "each", "amount": 3.0, "amount_unit": "lb"}  # 3 lb bag = $2/lb
    assert unit_price_diff(a, b) == 0.0
    assert unit_price_diff(row("milk", 4.0), row("milk", 5.0)) == 1 / 4.5


def test_run_e2_end_to_end_with_fakes(tmp_path):
    path = write_snapshot(tmp_path)
    snap = load_snapshot(path)
    out = run_e2(
        snap,
        path,
        FakeSearch(),
        FakeMarketExtract(),
        tmp_path / "runs",
        models={"search": "fake-search", "extract": "fake-extract"},
        repeats=2,
        log=lambda *_: None,
    )
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    assert len(rows) == 2 * 2 * 2  # clean/faults × repeats × arms
    clean = {r["arm"]: r for r in rows if not r["faults"] and r["repeat"] == 0}
    assert clean["multi"]["priced_pairs"] == 7 and clean["single"]["priced_pairs"] == 5
    assert all(r["injected_failures"] is not None for r in rows if r["faults"])
    summary = (out / "summary.md").read_text()
    assert "Decision:" in summary and "SYNTHETIC" in summary


def test_infra_errors_are_flagged_but_injected_faults_are_not():
    from cartroute.evals.e2_multi_agent import infra_error

    assert infra_error([{"error": "OpenAIConnectionError: Connection error."}])
    assert infra_error([{"error": None}, {"error": "RateLimitError: quota"}])
    assert infra_error([{"error": "OpenAIRateLimitError: Error code: 429 - spend limit"}])
    assert not infra_error([{"error": "InjectedFault: injected tool-call failure"}, {"error": None}])


def test_e1_excludes_provider_errors_and_bootstraps_by_problem():
    from cartroute.evals.e1_llm_vs_solver import arm_stats

    rows = [
        {
            "arm": "llm",
            "valid": False,
            "gap": None,
            "error": "RateLimitError: 429",
            "list_id": "a",
            "max_stops": 2,
            "seconds": 1.0,
        },
        {
            "arm": "llm",
            "valid": True,
            "gap": 0.02,
            "error": None,
            "list_id": "a",
            "max_stops": 2,
            "seconds": 1.0,
        },
        {
            "arm": "llm",
            "valid": True,
            "gap": 0.04,
            "error": None,
            "list_id": "a",
            "max_stops": 2,
            "seconds": 1.0,
        },
        {
            "arm": "llm",
            "valid": True,
            "gap": 0.0,
            "error": None,
            "list_id": "b",
            "max_stops": 2,
            "seconds": 1.0,
        },
    ]
    st = arm_stats(rows, "llm")
    assert st["n"] == 3 and st["n_infra_excluded"] == 1 and st["n_violating"] == 0
    assert st["n_valid"] == 2  # two problems, repeats averaged
    only_errors = arm_stats([rows[0]], "llm")
    assert only_errors["n"] == 0 and only_errors["solver_better"] is False
