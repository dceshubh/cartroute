"""Run records, online evals, metrics and alarms (monitoring.py)."""

from __future__ import annotations

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from cartroute import monitoring as mon
from cartroute.monitoring import (
    AlarmRule,
    EvalResult,
    Monitor,
    compute_metrics,
    cost_usd,
    evaluate_alarms,
    online_checks,
)

PRICES = {
    "gpt-6.2-sol": {"input": 2.0, "cached_input": 0.1, "output": 10.0},
    "gpt-6-luna": {"input": 0.1, "output": 0.5},
}


class UsageModel(FakeListChatModel):
    """A fake chat model that reports token usage like a provider would."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        msg = AIMessage(
            content="ok",
            usage_metadata={"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100},
            response_metadata={"model_name": "gpt-6.2-sol-2026-11-01"},
        )
        return ChatResult(generations=[ChatGeneration(message=msg)])


PLAN = {
    "status": "optimal",
    "stops": [
        {"subtotal": 5.5, "lines": [{"line_cost": 2.0}, {"line_cost": 3.5}]},
        {"subtotal": 4.0, "lines": [{"line_cost": 4.0}]},
    ],
    "item_cost": 9.5,
    "discounts": 0.0,
    "rewards": 0.19,
    "net_cost": 9.31,
}
STATE = {
    "plan": PLAN,
    "constraints": {"max_stops": 2},
    "shopping_list": [{"name": "milk"}, {"name": "eggs"}, {"name": "rice"}],
    "market": {
        "brands": ["QFC", "Costco", "Walmart"],
        "errors": ["walmart"],
        "priced_at_brands": {"milk": 2, "eggs": 1, "rice": 0},
    },
    "reply": "Two stops, $9.31 after $0.19 back on your card.",
}


def test_cost_uses_configured_prices_and_dated_model_ids():
    usage = {"gpt-6.2-sol-2026-11-01": {"input_tokens": 1_000_000, "output_tokens": 100_000}}
    assert cost_usd(usage, PRICES) == pytest.approx(3.0)
    cached = {
        "gpt-6.2-sol": {
            "input_tokens": 1_000_000,
            "output_tokens": 0,
            "input_token_details": {"cache_read": 500_000},
        }
    }
    assert cost_usd(cached, PRICES) == pytest.approx(1.05)
    assert cost_usd({"gpt-9": {"input_tokens": 5}}, PRICES) is None  # unknown price: unknown, never $0


def test_run_record_captures_outcome_tokens_cost_and_market(tmp_path):
    m = Monitor(tmp_path / "mon.sqlite", prices=PRICES)
    llm = UsageModel(responses=["x"])
    with m.run("planner.turn", "alice") as run:
        llm.invoke("hi")
        llm.invoke("again")
        run.observe(STATE)
    [r] = m.runs()
    assert r["status"] == "ok" and r["outcome"] == "plan" and r["stop_reason"] == "completed"
    assert (r["llm_calls"], r["tokens_in"], r["tokens_out"]) == (2, 2000, 200)
    assert r["cost_usd"] == pytest.approx((2000 * 2 + 200 * 10) / 1e6)
    assert (r["items"], r["items_priced"], r["brands"], r["brands_failed"]) == (3, 2, 3, 1)
    assert r["user"] != "alice" and len(r["user"]) == 12  # only a salted hash is stored
    checks = {e["check_name"]: e["passed"] for e in m.evals()}
    assert checks == {
        "plan_reconciles": 1,
        "respects_max_stops": 1,
        "reply_amounts_grounded": 1,
        "price_coverage_ok": 1,
    }


def test_errors_are_recorded_and_re_raised(tmp_path):
    m = Monitor(tmp_path / "mon.sqlite", prices=PRICES)
    with pytest.raises(TimeoutError), m.run("planner.confirm", "bob"):
        raise TimeoutError("search timed out")
    [r] = m.runs()
    assert (r["status"], r["outcome"], r["stop_reason"]) == ("error", "error", "exception:TimeoutError")
    assert "timed out" in r["error"]


def test_waiting_for_confirmation_is_an_interrupt_not_a_failure(tmp_path):
    m = Monitor(tmp_path / "mon.sqlite", prices=PRICES)
    with m.run("planner.turn", "c") as run:
        run.observe({"reply": "Confirm to plan it.", "shopping_list": [{"name": "milk"}]}, waiting=True)
    [r] = m.runs()
    assert (r["outcome"], r["stop_reason"]) == ("awaiting_confirmation", "interrupt:confirm_list")


def test_online_checks_catch_ungrounded_amounts_and_broken_plans():
    bad = {**STATE, "reply": "Total $9.31, and you save $7.77 versus Safeway."}  # $7.77 isn't solver output
    [grounded] = [r for r in online_checks(bad) if r.check == "reply_amounts_grounded"]
    assert not grounded.passed and "7.77" in grounded.detail
    broken = {**STATE, "plan": {**PLAN, "net_cost": 8.0}, "constraints": {"max_stops": 1}}
    results = {r.check: r.passed for r in online_checks(broken)}
    assert results["plan_reconciles"] is False and results["respects_max_stops"] is False


ZERO = {
    "status": "ok",
    "latency_s": 1,
    "tokens_in": 0,
    "tokens_out": 0,
    "items": 0,
    "items_priced": 0,
    "brands": 0,
}
ZERO["brands_failed"] = 0


def test_metrics_and_alarms():
    runs = [
        {**ZERO, "outcome": "plan", "latency_s": s, "tokens_in": 10, "tokens_out": 1, "cost_usd": 0.01,
         "items": 4, "items_priced": 1, "brands": 10, "brands_failed": 4}
        for s in (10, 20, 30, 40, 200)
    ] + [{**ZERO, "status": "error", "outcome": "error", "cost_usd": None}]  # fmt: skip
    evals = [{"check_name": "plan_reconciles", "passed": 1}] * 9 + [
        {"check_name": "plan_reconciles", "passed": 0}
    ]
    m = compute_metrics(runs, evals)
    assert m["runs"] == 6 and m["error_rate"] == pytest.approx(1 / 6, abs=1e-3)
    assert m["latency_p50_s"] == 30 and m["latency_p95_s"] == 200
    assert m["price_coverage"] == 0.25 and m["brand_failure_rate"] == 0.4 and m["cost_unknown_runs"] == 1
    fired = {a["name"] for a in evaluate_alarms(m)}
    assert fired == {"error_rate_high", "latency_p95_high", "price_coverage_low", "store_failures_high",
                     "online_eval_failing"}  # fmt: skip
    # rate alarms wait for enough runs: one failure out of two is noise
    assert not evaluate_alarms({"runs": 2, "error_rate": 0.5}, [AlarmRule("e", "error_rate", ">", 0.1)])


def test_check_alarms_logs_each_alarm_once_an_hour(tmp_path):
    m = Monitor(tmp_path / "mon.sqlite", prices=PRICES)
    for i in range(6):
        with pytest.raises(RuntimeError), m.run("planner.turn", f"u{i}"):
            raise RuntimeError("down")
    assert [a["name"] for a in m.check_alarms()] == ["error_rate_high"]
    m.check_alarms()
    assert len(m.fired()) == 1


def test_sampled_judge_scores_fresh_scraped_prices_only(tmp_path):
    m = Monitor(tmp_path / "mon.sqlite", prices=PRICES)
    judge = FakeListChatModel(responses=['{"reasoning": "notes say $3.49", "verdict": "SUPPORTED"}'] * 5)
    mon.enable_online_judge(m, judge.bind(), every=1, seed=0)
    calls = []
    import cartroute.evals.judge as j

    orig = j.judge
    j.judge = lambda llm, item: (
        calls.append(item["row"]["item"]) or j.Verdict(reasoning="ok", verdict="SUPPORTED")
    )
    try:
        scans = [
            {"brand_key": "safeway", "notes": "Milk $3.49", "from_cache": 1, "prices": [
                {"item": "cached", "source_kind": "store_website"},
                {"item": "milk", "source_kind": "store_website", "price": 3.49},
                {"item": "old", "source_kind": "store_website", "stale": True},
            ]},
            {"brand_key": "qfc", "notes": "", "prices": [{"item": "eggs", "source_kind": "kroger_api"}]},
        ]  # fmt: skip
        assert mon.sample_prices_for_judge(scans, background=False) == 1
    finally:
        j.judge = orig
        mon.enable_online_judge(None, None)  # type: ignore[arg-type]
    assert calls == ["milk"]
    assert [(e["check_name"], e["passed"]) for e in m.evals()] == [("judge_price_supported", 1)]


def test_failed_evals_go_to_langsmith_feedback_when_traced(tmp_path):
    sent = []
    m = Monitor(
        tmp_path / "mon.sqlite", prices=PRICES, feedback=lambda rec, res: sent.append((rec.run_id, res.check))
    )
    with m.run("planner.turn", "d") as run:
        run.observe({**STATE, "reply": "It costs $1.23."})
    assert ("reply_amounts_grounded" in {c for _, c in sent}) and len(sent) == 4
    m.record_eval(None, EvalResult("judge_price_supported", True))  # no run: nothing to attach to
    assert len(sent) == 4


def test_e0_gate_fails_when_a_baseline_beats_the_solver(tmp_path):
    import json

    from cartroute.cli import e0_gate

    def write(objs):
        rows = [
            {"list_id": "l1", "baselines": {k: {"feasible": True, "objective": v} for k, v in objs.items()}}
        ]
        (tmp_path / "results.jsonl").write_text("\n".join(json.dumps(r) for r in rows))

    write({"optimal": 10.0, "nearest_store": 12.0})
    assert e0_gate(tmp_path) == 0
    write({"optimal": 10.0, "greedy_cheapest": 9.5})
    assert e0_gate(tmp_path) == 1


class SearchModel(FakeListChatModel):
    """A fake Responses-API model: two hosted web-search calls and token usage per response."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        msg = AIMessage(
            content=[
                {"type": "web_search_call", "id": "ws_1", "status": "completed"},
                {"type": "server_tool_call", "name": "web_search", "id": "ws_2"},
                {"type": "text", "text": "Milk $3.49"},
            ],
            usage_metadata={"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100},
            response_metadata={"model_name": "gpt-6-luna"},
        )
        return ChatResult(generations=[ChatGeneration(message=msg)])


def test_run_cost_is_end_to_end_tokens_searches_judge_and_speech(tmp_path):
    m = Monitor(tmp_path / "mon.sqlite", prices=PRICES)
    with m.run("planner.confirm", "alice") as run:
        SearchModel(responses=["x"]).invoke("price milk")
        mon.charge("audio_usd", 0.006)
        mon.charge("not_a_part", 99)  # ignored
        run.observe(STATE)
        rec = mon.CURRENT_RUN.get()
    tokens = (1000 * 0.1 + 100 * 0.5) / 1e6
    [r] = m.runs()
    assert r["search_calls"] == 2 and r["search_usd"] == pytest.approx(0.02)
    assert r["tokens_usd"] == pytest.approx(tokens) and r["audio_usd"] == pytest.approx(0.006)
    assert r["cost_usd"] == pytest.approx(tokens + 0.02 + 0.006)
    m.add_judge_cost(rec, 0.003)  # the background judge finishes later
    [r] = m.runs()
    assert r["judge_usd"] == pytest.approx(0.003) and r["cost_usd"] == pytest.approx(tokens + 0.029)
    metrics = m.metrics(24)
    assert metrics["search_calls"] == 2 and metrics["cost_usd"] == pytest.approx(tokens + 0.029, abs=1e-4)
    assert set(metrics["cost_parts"]) == {"tokens_usd", "search_usd", "judge_usd", "audio_usd"}
    assert metrics["cost_by_kind"]["planner.confirm"]["runs"] == 1


def test_judge_cost_is_measured_and_added_to_its_run(tmp_path):
    m = Monitor(tmp_path / "mon.sqlite", prices=PRICES)
    judge_llm = UsageModel(responses=["x"])
    import cartroute.evals.judge as j

    orig = j.judge
    j.judge = lambda llm, item: (llm.invoke("judge"), j.Verdict(reasoning="ok", verdict="SUPPORTED"))[1]
    mon.enable_online_judge(m, judge_llm, every=1, seed=0)
    try:
        with m.run("planner.confirm", "alice") as run:
            run.observe({})
            mon.sample_prices_for_judge(
                [
                    {
                        "brand_key": "safeway",
                        "notes": "Milk $3.49",
                        "prices": [{"item": "milk", "price": 3.49}],
                    }
                ],
                background=False,
            )
    finally:
        j.judge = orig
        mon.enable_online_judge(None, None)  # type: ignore[arg-type]
    [r] = m.runs()
    judge_cost = (1000 * 2 + 100 * 10) / 1e6
    assert r["judge_usd"] == pytest.approx(judge_cost)
    assert r["tokens_usd"] == 0  # the judge's tokens are not double-counted in the run's own tokens


def test_old_monitoring_databases_are_migrated(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE runs (run_id TEXT PRIMARY KEY, kind TEXT, user TEXT, started_at TEXT, status TEXT,"
            " outcome TEXT, stop_reason TEXT, error TEXT, latency_s REAL, llm_calls INTEGER,"
            " tokens_in INTEGER, tokens_out INTEGER, models TEXT, cost_usd REAL, items INTEGER,"
            " items_priced INTEGER,"
            " brands INTEGER, brands_failed INTEGER, trace_id TEXT, langsmith_run_id TEXT)"
        )
        c.execute(
            "INSERT INTO runs (run_id, kind, started_at, status, outcome, cost_usd) "
            "VALUES ('r1', 'planner.turn', '2099-01-01T00:00:00+00:00', 'ok', 'plan', 0.5)"
        )
    m = Monitor(path, prices=PRICES)
    [r] = m.runs(24 * 365 * 100)
    assert r["tokens_usd"] == 0.5 and r["search_usd"] == 0 and r["cost_usd"] == 0.5


def test_non_planner_runs_record_cost_without_plan_checks(tmp_path):
    m = Monitor(tmp_path / "mon.sqlite", prices=PRICES)
    with m.run("onboarding.turn", "alice", evals=False) as run:
        UsageModel(responses=["x"]).invoke("I have a Costco card, $5 off")
        run.observe({"reply": "1 change(s) proposed, $5"})
    [r] = m.runs()
    assert r["kind"] == "onboarding.turn" and r["cost_usd"] > 0 and m.evals() == []
