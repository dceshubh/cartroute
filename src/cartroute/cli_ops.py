"""CLI commands for memory, scheduling and evaluation (registered by cartroute.cli)."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path
from typing import Any

from cartroute.config import load_settings


def _accounts() -> Any:
    from cartroute.accounts.store import AccountStore

    return AccountStore(load_settings().state_dir / "accounts.sqlite")


def _store() -> Any:
    from langgraph.store.sqlite import SqliteStore

    path = load_settings().state_dir / "memory.sqlite"
    store = SqliteStore(sqlite3.connect(str(path), check_same_thread=False, isolation_level=None))
    store.setup()
    return store


def _history() -> Any:
    from cartroute.memory.history import PurchaseHistory

    return PurchaseHistory(load_settings().state_dir / "history.sqlite")


def cmd_import_receipts(args: argparse.Namespace) -> int:
    """Load structured receipts (data/receipts/extracted) into a purchase history; learn preferences."""
    from langchain_core.messages import HumanMessage, SystemMessage
    from pydantic import BaseModel

    from cartroute.agents.receipts import ParsedReceipt, ReceiptLineOut
    from cartroute.data.discovery import map_chain
    from cartroute.data.providers import load_receipts
    from cartroute.data.world import DEFAULT_CHAINS, load_chains
    from cartroute.llm import chat_model
    from cartroute.memory.history import PurchaseHistory, infer_preferences

    class Items(BaseModel):
        items: list[str | None]

    s = load_settings()
    acc = _accounts()
    user = next((u for u in _usernames(acc) if u[1] == args.user), None)
    if user is None:
        print(f"no user {args.user!r}")
        return 2
    chains = list(load_chains(DEFAULT_CHAINS).values())
    llm = chat_model("extractor", s)
    history = PurchaseHistory(s.state_dir / "history.sqlite")
    added = 0
    for r in load_receipts(Path(args.dir)):
        raw = [ln.raw_text for ln in r.lines]
        out = llm.with_structured_output(Items).invoke(
            [
                SystemMessage(
                    "For each receipt line give the plain grocery item a shopper would write on a list "
                    "(e.g. 'a2 milk', 'tomatoes', 'paneer'), or null for non-grocery. Same order, same count."
                ),
                HumanMessage("\n".join(raw)),
            ]
        )
        names = (out.items if isinstance(out, Items) else Items.model_validate(out).items) + [None] * len(raw)
        lines = [
            ReceiptLineOut(
                raw_text=ln.raw_text, item=(n or None), quantity=ln.packs, line_total=ln.line_total
            )
            for ln, n in zip(r.lines, names, strict=False)
        ]
        parsed = ParsedReceipt(
            r.store_id.replace("-", " ").title(),
            map_chain(r.store_id.replace("-", " "), None, chains),
            r.purchased_at,
            None,
            lines,
            None,
        )
        added += history.add(user[0], r.receipt_id, parsed)
    learned = infer_preferences(_store(), history, user[0])
    print(
        f"added {added} lines; learned {len(learned)} preference(s): " + ", ".join(x["item"] for x in learned)
    )
    return 0


def _usernames(acc: Any) -> list[tuple[str, str]]:
    with sqlite3.connect(acc.db_path) as c:
        return [(r[0], r[1]) for r in c.execute("SELECT user_id, username FROM users")]


def cmd_scheduler(args: argparse.Namespace) -> int:
    """Run the trip refresh and card refresh jobs once, or daily at --hour."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    from cartroute import scheduler
    from cartroute.agents import market as mk
    from cartroute.agents import shopping
    from cartroute.agents.offers import research_cards
    from cartroute.data.world import DEFAULT_CHAINS, load_chains, load_world
    from cartroute.llm import chat_model, llm_available, search_model
    from cartroute.observability import configure_tracing_from
    from cartroute.ui.state import DEMO_WORLD

    s = load_settings()
    configure_tracing_from(s)  # scheduled re-plans and card refreshes appear in LangSmith like user turns
    acc = _accounts()
    chains = load_chains(DEFAULT_CHAINS)
    # Same market as the web app (Kroger API when configured), with a shorter cache: fresh-ish prices.
    market = mk.build_market_service(s, chains, ttl_s=12 * 3600)
    s.state_dir.mkdir(parents=True, exist_ok=True)
    saver = SqliteSaver(sqlite3.connect(str(s.state_dir / "planner.sqlite"), check_same_thread=False))
    world = load_world(DEMO_WORLD)
    store, history = _store(), _history()

    def graph_for(uid: str) -> Any:
        profile = acc.get_profile(uid)
        area = profile.home_label or "Bellevue, WA"
        return shopping.build_planner_graph(
            world,
            lambda: acc.get_profile(uid),
            chat_model("planner", s),
            saver,
            market=mk.planner_market(market, uid, area, store, history, profile.memberships),
            store=store,
        )

    def research(cards: list) -> Any:
        return research_cards(cards, list(chains.values()), search_model(s), chat_model("extractor", s))

    from cartroute.monitoring import enable_online_judge, monitor_for

    mon = monitor_for(s.state_dir)
    if llm_available(s):
        enable_online_judge(mon, chat_model("judge", s))

    def job() -> Any:
        return scheduler.run_once(acc, graph_for, research, mon)

    if args.once:
        print(job())
        return 0
    scheduler.run_daily(args.hour, job)
    return 0


def cmd_e3(args: argparse.Namespace) -> int:
    from cartroute.evals.e3_memory import run_e3
    from cartroute.llm import chat_model

    s = load_settings()
    res = run_e3(
        chat_model("planner", s),
        chat_model("router", s),
        Path(args.out),
        {"answer": s.model_planner, "memory_writer_and_summary": s.model_router},
        sessions=args.users,
    )
    print((res.out / "summary.md").read_text())
    return 0


def cmd_judge_kappa(args: argparse.Namespace) -> int:
    import json

    from cartroute.evals.judge import agreement, load_labels

    run = Path(args.run)
    judged = {}
    for line in (run / "results.jsonl").read_text().splitlines():
        r = json.loads(line)
        judged[r["id"]] = r["verdict"]
    out = agreement(judged, load_labels(Path(args.labels)))
    print(out)
    return 0


def register(sub: Any) -> None:
    sp = sub.add_parser("import-receipts", help="load structured receipts into a user's purchase history")
    sp.add_argument("--user", required=True)
    sp.add_argument("--dir", default="data/receipts/extracted")
    sp.set_defaults(fn=cmd_import_receipts)

    sp = sub.add_parser("scheduler", help="refresh planned trips and stale card rates (once or daily)")
    sp.add_argument("--once", action="store_true")
    sp.add_argument("--hour", type=int, default=6)
    sp.set_defaults(fn=cmd_scheduler)

    sp = sub.add_parser("e3", help="E3: full history vs compaction + memory (live, synthetic sessions)")
    sp.add_argument("--out", default="runs/synthetic")
    sp.add_argument("--users", type=int, default=4)
    sp.set_defaults(fn=cmd_e3)

    sp = sub.add_parser("judge-kappa", help="kappa between the judge and human labels (after labelling)")
    sp.add_argument("--run", required=True, help="judge run folder")
    sp.add_argument("--labels", default="data/labels/judge_labelling.csv")
    sp.set_defaults(fn=cmd_judge_kappa)

    sp = sub.add_parser("monitor", help="metrics, online evals and alarms from the run records")
    sp.add_argument("--hours", type=float, default=24, help="time window (default 24 h)")
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(fn=cmd_monitor)

    register_results(sub)


def cmd_monitor(args: argparse.Namespace) -> int:
    """Print the window's metrics and any firing alarms; exit 1 when an alarm fires (for cron / CI)."""
    from cartroute.monitoring import monitor_for

    state_dir = Path(args.state_dir) if args.state_dir else load_settings().state_dir
    mon = monitor_for(state_dir)
    m = mon.metrics(args.hours)
    print(f"Last {args.hours:g} h: {m['runs']} runs, {m['errors']} errors")
    for k in ("error_rate", "latency_p50_s", "latency_p95_s", "price_coverage", "brand_failure_rate",
              "tokens", "cost_usd", "online_eval_fail_rate"):  # fmt: skip
        print(f"  {k:24s} {m[k] if m[k] is not None else 'n/a'}")
    if m["cost_unknown_runs"]:
        print(f"  ({m['cost_unknown_runs']} runs used a model with no price in config/model_prices.yaml)")
    print(f"  outcomes                 {m['outcomes']}")
    for check, v in m["online_evals"].items():
        print(f"  online eval {check:28s} {v['passed']}/{v['n']} passed")
    firing = mon.check_alarms(args.hours)
    for a in firing:
        print(
            f"ALARM {a['name']} [{a['severity']}]: {a['metric']} = {a['value']} ({a['op']} {a['threshold']})"
        )
    if not firing:
        print("No alarms firing.")
    return 1 if firing else 0


def cmd_results(args: argparse.Namespace) -> int:
    from cartroute.evals.results import write_results

    out = write_results(Path(args.runs), Path(args.out))
    print(out.read_text())
    return 0


def register_results(sub: Any) -> None:
    sp = sub.add_parser("results", help="regenerate RESULTS.md from the run folders")
    sp.add_argument("--runs", default="runs")
    sp.add_argument("--out", default="RESULTS.md")
    sp.set_defaults(fn=cmd_results)
