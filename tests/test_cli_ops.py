"""CLI ops commands and the daily scheduler loop, offline: LLM and market factories are monkeypatched.

Receipts, labels, prices and verdicts here are SYNTHETIC test values.
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from datetime import date, datetime

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from cartroute import cli_ops, scheduler
from cartroute.accounts.store import AccountStore
from cartroute.agents.offers import ResearchResult, research_from_json
from cartroute.agents.shopping import ItemMention, ShoppingTurn, build_planner_graph
from cartroute.cli import build_parser, main
from cartroute.data.world import load_world
from cartroute.domain.models import Card, CardNetwork
from conftest import DEMO_WORLD
from test_market import HOME
from test_scheduler import Scripted, market_with


@pytest.fixture
def state(tmp_path, monkeypatch):
    d = tmp_path / "state"
    d.mkdir()
    for name in ("OPENAI_API_KEY", "LANGSMITH_API_KEY", "KROGER_CLIENT_ID", "KROGER_CLIENT_SECRET"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("CARTROUTE_LLM_PROVIDER", "fake")
    monkeypatch.setenv("CARTROUTE_STATE_DIR", str(d))
    return d


# --- registration --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "fn", "expected"),
    [
        (["import-receipts", "--user", "u"], "cmd_import_receipts", {"dir": "data/receipts/extracted"}),
        (["scheduler", "--once"], "cmd_scheduler", {"once": True, "hour": 6}),
        (["scheduler", "--hour", "7"], "cmd_scheduler", {"once": False, "hour": 7}),
        (["e3"], "cmd_e3", {"out": "runs/synthetic", "users": 4}),
        (["judge-kappa", "--run", "r"], "cmd_judge_kappa", {"labels": "data/labels/judge_labelling.csv"}),
        (["results"], "cmd_results", {"runs": "runs", "out": "RESULTS.md"}),
    ],
)
def test_ops_commands_are_registered_with_their_defaults(argv, fn, expected):
    args = build_parser().parse_args(argv)
    assert args.fn is getattr(cli_ops, fn)
    assert {k: getattr(args, k) for k in expected} == expected


def test_required_arguments_are_enforced():
    parser = build_parser()
    for argv in (["import-receipts"], ["judge-kappa"]):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)


# --- results / judge-kappa -----------------------------------------------------------------------------


def test_cmd_results_writes_and_prints_the_table(tmp_path, capsys):
    run = tmp_path / "runs" / "20261201T000000000000Z_e7"
    run.mkdir(parents=True)
    run.joinpath("meta.json").write_text(json.dumps({"experiment": "e7", "models": {"a": "m1"}}))
    run.joinpath("summary.md").write_text("# E7\n\nAccuracy 9/10\n")
    out = tmp_path / "RESULTS.md"
    assert main(["results", "--runs", str(tmp_path / "runs"), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert printed == out.read_text() + "\n"  # print() adds the final newline
    assert "| e7 | real | a: m1 | Accuracy 9/10 |" in printed


def _judge_run(tmp_path, verdicts: dict[str, str]):
    run = tmp_path / "run"
    run.mkdir()
    run.joinpath("results.jsonl").write_text(
        "\n".join(json.dumps({"id": i, "verdict": v, "reasoning": "r"}) for i, v in verdicts.items()) + "\n"
    )
    return run


def _labels(tmp_path, rows):
    path = tmp_path / "labels.csv"
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "store", "label_owner", "label_second"])
        w.writerows(rows)
    return path


def test_cmd_judge_kappa_reports_agreement_on_double_labelled_items(tmp_path, capsys):
    verdicts = {"j0": "SUPPORTED", "j1": "NOT_SUPPORTED", "j2": "SUPPORTED", "j3": "NOT_SUPPORTED"}
    labels = _labels(
        tmp_path,
        [
            ["j0", "s", "supported", "SUPPORTED"],  # case and spaces are normalised
            ["j1", "s", " not_supported ", "NOT_SUPPORTED"],
            ["j2", "s", "SUPPORTED", "SUPPORTED"],
            ["j3", "s", "NOT_SUPPORTED", "NOT_SUPPORTED"],
            ["j4", "s", "SUPPORTED", ""],  # only one human label: left out
            ["j9", "s", "SUPPORTED", "SUPPORTED"],  # not judged: left out
        ],
    )
    run = _judge_run(tmp_path, verdicts)
    assert main(["judge-kappa", "--run", str(run), "--labels", str(labels)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("{'n': 4,")
    assert "'human_human': (1.0," in out and "'judge_owner': (1.0," in out


def test_cmd_judge_kappa_without_human_labels_says_so(tmp_path, capsys):
    run = _judge_run(tmp_path, {"j0": "SUPPORTED"})
    labels = _labels(tmp_path, [["j0", "s", "", ""]])
    assert cli_ops.cmd_judge_kappa(argparse.Namespace(run=str(run), labels=str(labels))) == 0
    assert "no items carry both human labels yet" in capsys.readouterr().out


# --- import-receipts -----------------------------------------------------------------------------------


class ItemNamer:
    """Fake extractor: names each receipt line from a fixed map (fewer names than lines is tolerated)."""

    def __init__(self, names):
        self.names, self.calls = names, []

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages):
        lines = messages[1].content.splitlines()
        self.calls.append(lines)
        return {"items": [self.names.get(ln) for ln in lines][:-1] if len(lines) > 1 else []}


def _receipt(directory, rid, day):
    directory.joinpath(f"{rid}.json").write_text(
        json.dumps(
            {
                "receipt_id": rid,
                "store_id": "costco-bellevue",
                "purchased_at": f"2026-11-{day:02d}T18:00:00+00:00",
                "source": "synthetic test receipt",
                "lines": [
                    {"raw_text": "KS ORG A2 MILK", "line_total": 12.99},
                    {"raw_text": "BATTERIES AA", "line_total": 19.99},
                ],
            }
        )
    )


def test_cmd_import_receipts_loads_history_and_learns_preferences(state, tmp_path, monkeypatch, capsys):
    from cartroute.memory.history import PurchaseHistory

    acc = AccountStore(state / "accounts.sqlite", hash_iterations=1000)
    uid = acc.register("asha", "long-password-1").user_id
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    for i, day in enumerate((2, 9, 16)):
        _receipt(receipts, f"r{i}", day)
    namer = ItemNamer({"KS ORG A2 MILK": "a2 milk"})
    monkeypatch.setattr("cartroute.llm.chat_model", lambda role, settings, *a, **k: namer)

    assert main(["import-receipts", "--user", "asha", "--dir", str(receipts)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("added 6 lines; learned 1 preference(s): a2 milk")
    assert namer.calls[0] == ["KS ORG A2 MILK", "BATTERIES AA"]  # line text only, never the whole file
    saved = PurchaseHistory(state / "history.sqlite").receipts(uid)
    assert len(saved) == 3 and {r["store_name"] for r in saved} == {"Costco Bellevue"}

    # Re-importing the same receipts adds nothing (receipt ids are the dedupe key).
    assert main(["import-receipts", "--user", "asha", "--dir", str(receipts)]) == 0
    assert capsys.readouterr().out.startswith("added 0 lines")


def test_cmd_import_receipts_unknown_user(state, tmp_path, capsys):
    AccountStore(state / "accounts.sqlite", hash_iterations=1000)
    assert main(["import-receipts", "--user", "nobody", "--dir", str(tmp_path)]) == 2
    assert "no user 'nobody'" in capsys.readouterr().out


# --- scheduler -----------------------------------------------------------------------------------------


class FakeService:
    """Stands in for build_market_service: same `view` signature, prices from a synthetic scan."""

    def __init__(self, price):
        self.price, self.calls = price, []

    def view(self, home, radius, items, area, hints=None, receipt_prices=(), preferred=()):
        self.calls.append((tuple(items), area))
        return market_with(self.price)(items, home, radius)


def test_cmd_scheduler_once_refreshes_todays_trip_and_parks_card_research(state, monkeypatch, capsys):
    acc = AccountStore(state / "accounts.sqlite", hash_iterations=1000)
    user = acc.register("asha", "long-password-1")
    card = Card(card_id="prime-visa", name="Prime Visa", network=CardNetwork.VISA)  # never checked: stale
    acc.save_profile(
        user.model_copy(
            update={"home_lat": HOME[0], "home_lon": HOME[1], "home_label": "Bellevue", "cards": (card,)}
        )
    )
    profile = acc.get_profile(user.user_id)
    cfg = {"configurable": {"thread_id": f"{user.user_id}:planner"}}
    conn = sqlite3.connect(str(state / "planner.sqlite"), check_same_thread=False)
    g = build_planner_graph(
        load_world(DEMO_WORLD),
        lambda: profile,
        Scripted([ShoppingTurn(intent="plan_trip", add_items=[ItemMention(name="milk")])]),
        SqliteSaver(conn),
        date.today(),
        market=market_with(4.0),
    )
    g.invoke({"message": "plan milk today", "history": []}, cfg)
    g.invoke(Command(resume={"remove": []}), cfg)
    conn.close()

    service = FakeService(3.5)
    researched = []
    monkeypatch.setattr("cartroute.agents.market.build_market_service", lambda s, chains, ttl_s: service)
    monkeypatch.setattr("cartroute.llm.chat_model", lambda role, settings, *a, **k: Scripted([]))
    monkeypatch.setattr("cartroute.llm.search_model", lambda settings, *a, **k: "search")

    def research(cards, chains, search, extract):
        researched.append(([c.card_id for c in cards], search))
        return {c.card_id: ResearchResult(card_id=c.card_id, network=CardNetwork.VISA) for c in cards}

    monkeypatch.setattr("cartroute.agents.offers.research_cards", research)
    assert main(["scheduler", "--once"]) == 0
    out = capsys.readouterr().out
    assert f"trips_refreshed=['{user.user_id}']" in out and "cards_researched=1" in out and "errors=[]" in out
    assert service.calls == [(("milk",), "Bellevue")]
    assert researched == [(["prime-visa"], "search")]
    assert "Total $4.00 → $3.50" in acc.messages(user.user_id, thread="planner")[-1][1]
    [parked] = acc.take_pending_research(user.user_id)
    assert research_from_json(parked).card_id == "prime-visa"


def test_cmd_scheduler_daily_hands_the_job_to_run_daily(state, monkeypatch):
    seen = {}
    monkeypatch.setattr("cartroute.agents.market.build_market_service", lambda s, chains, ttl_s: None)
    monkeypatch.setattr(scheduler, "run_daily", lambda hour, job: seen.update(hour=hour, job=job))
    assert main(["scheduler", "--hour", "5"]) == 0
    assert seen["hour"] == 5 and callable(seen["job"])


class Stop(Exception):
    pass


class FixedClock(datetime):
    now_value = datetime(2026, 12, 4, 5, 30)

    @classmethod
    def now(cls, tz=None):
        return cls.now_value


@pytest.mark.parametrize(
    ("now", "hour", "first_sleep"),
    [
        (datetime(2026, 12, 4, 5, 30), 6, 30 * 60),  # later today
        (datetime(2026, 12, 4, 6, 0), 6, 24 * 3600),  # exactly on the hour: tomorrow, not twice today
        (datetime(2026, 12, 4, 23, 15), 6, 6 * 3600 + 45 * 60),  # tomorrow morning
    ],
)
def test_run_daily_sleeps_until_the_hour_then_runs_the_job(monkeypatch, now, hour, first_sleep):
    monkeypatch.setattr(FixedClock, "now_value", now)
    monkeypatch.setattr(scheduler, "datetime", FixedClock)
    sleeps, runs = [], []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 1:
            raise Stop

    def job():
        runs.append(1)
        return scheduler.JobReport()

    with pytest.raises(Stop):
        scheduler.run_daily(hour, job, sleep=sleep)
    assert sleeps[0] == first_sleep and runs == [1]


def test_run_daily_propagates_a_job_failure(monkeypatch):
    monkeypatch.setattr(scheduler, "datetime", FixedClock)

    def job():
        raise Stop

    with pytest.raises(Stop):
        scheduler.run_daily(6, job, sleep=lambda s: None)


def test_cmd_e3_passes_role_models_and_prints_the_summary(state, tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    seen = {}

    def fake_run_e3(answer, memory, out, models, sessions):
        seen.update(answer=answer, memory=memory, out=out, models=models, sessions=sessions)
        out.mkdir(parents=True)
        out.joinpath("summary.md").write_text("# E3\nrecall 3/4\n")
        return SimpleNamespace(out=out)

    monkeypatch.setattr("cartroute.evals.e3_memory.run_e3", fake_run_e3)
    monkeypatch.setattr("cartroute.llm.chat_model", lambda role, settings, *a, **k: f"llm:{role}")
    monkeypatch.setenv("CARTROUTE_MODEL_PLANNER", "planner-x")
    monkeypatch.setenv("CARTROUTE_MODEL_ROUTER", "router-y")
    assert main(["e3", "--out", str(tmp_path / "e3"), "--users", "2"]) == 0
    assert capsys.readouterr().out.startswith("# E3\nrecall 3/4")
    assert (seen["answer"], seen["memory"], seen["sessions"]) == ("llm:planner", "llm:router", 2)
    assert seen["models"] == {"answer": "planner-x", "memory_writer_and_summary": "router-y"}
