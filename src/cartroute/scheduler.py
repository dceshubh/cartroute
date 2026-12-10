"""Scheduled jobs (PLAN P4): keep trips and card offers fresh without the user asking.

* trips:  every planned trip dated today or tomorrow is re-priced and re-planned with fresh prices; what
          changed ("total $41.20 → $38.95; QFC → Safeway") is posted to the user's Shop chat.
* cards:  cards whose rates are older than a week are re-researched; results wait on My profile for the user
          to review (new rules always need the user's confirmation).

Run once (`cartroute scheduler --once`) or daily (`cartroute scheduler --hour 6`). Each job is
idempotent and per-user failures are isolated: one user's error never stops the others.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from cartroute.accounts.store import AccountStore
from cartroute.agents.offers import research_to_json, stale_cards
from cartroute.agents.shopping import scheduled_replan_input

log = logging.getLogger(__name__)


@dataclass
class JobReport:
    trips_refreshed: list[str] = field(default_factory=list)
    cards_researched: int = 0
    errors: list[str] = field(default_factory=list)
    alarms: list[str] = field(default_factory=list)  # monitoring alarms firing after the run


def plan_summary(values: dict[str, Any]) -> tuple[float | None, list[str]]:
    plan = values.get("plan") or {}
    return plan.get("net_cost"), [s["store_name"] for s in plan.get("stops", [])]


def change_note(before: dict[str, Any], after: dict[str, Any]) -> str:
    (c0, s0), (c1, s1) = plan_summary(before), plan_summary(after)
    parts = ["I refreshed prices for your planned trip."]
    if c0 is not None and c1 is not None:
        parts.append(
            f"Total ${c0:.2f} → ${c1:.2f}." if abs(c1 - c0) >= 0.01 else f"Total unchanged at ${c1:.2f}."
        )
    if s0 != s1:
        parts.append(f"Stores: {' → '.join(s0) or 'none'} ⇒ {' → '.join(s1) or 'none'}.")
    return " ".join(parts)


def refresh_trips(
    accounts: AccountStore,
    graph_for: Callable[[str], Any],
    today: date | None = None,
    monitor: Any | None = None,
) -> JobReport:
    """Re-plan trips dated today or tomorrow. `graph_for(user_id)` returns that user's planner graph."""
    today = today or date.today()
    report = JobReport()
    for uid in accounts.user_ids():
        cfg = {"configurable": {"thread_id": f"{uid}:planner"}}
        graph, started, ok = None, False, False
        try:
            graph = graph_for(uid)
            before = graph.get_state(cfg).values
            when = before.get("plan_date")
            if not when or not before.get("shopping_list"):
                continue
            if not today <= date.fromisoformat(when) <= today + timedelta(days=1):
                continue
            started = True
            after = _replan(graph, cfg, uid, monitor)
            ok = True
            accounts.append_message(uid, "assistant", change_note(before, after), thread="planner")
            report.trips_refreshed.append(uid)
        except Exception as e:  # isolate per-user failures
            report.errors.append(f"trip {uid}: {type(e).__name__}: {e}"[:200])
        finally:
            if started and not ok and graph is not None:
                _clear_force_replan(graph, cfg)
    return report


def _replan(graph: Any, cfg: dict[str, Any], uid: str, monitor: Any | None) -> dict[str, Any]:
    if monitor is None:
        return graph.invoke(scheduled_replan_input(), cfg)
    with monitor.run("scheduler.replan", uid) as run:
        after = graph.invoke(scheduled_replan_input(), cfg)
        run.observe(after)
    return after


def _clear_force_replan(graph: Any, cfg: dict[str, Any]) -> None:
    """A failed refresh must not leave the thread flagged, or every later chat turn would skip `understand`.

    Written as the `plan` node so the failed run's pending task is dropped and the thread is idle again.
    """
    try:
        graph.update_state(cfg, {"force_replan": False}, as_node="plan")
    except Exception as e:
        log.warning("scheduler: couldn't reset force_replan: %s", e)


def refresh_cards(accounts: AccountStore, research: Callable[[list], dict[str, Any]]) -> JobReport:
    """Research stale cards for every user and park the results for review (never saved automatically)."""
    report = JobReport()
    for uid in accounts.user_ids():
        try:
            profile = accounts.get_profile(uid)
            stale = stale_cards(profile)
            if not stale:
                continue
            for card_id, result in research(stale).items():
                accounts.put_pending_research(uid, card_id, research_to_json(result))
                report.cards_researched += 1
        except Exception as e:
            report.errors.append(f"cards {uid}: {type(e).__name__}: {e}"[:200])
    return report


def run_once(
    accounts: AccountStore,
    graph_for: Callable[[str], Any],
    research: Callable[[list], Any],
    monitor: Any | None = None,
) -> JobReport:
    a, b = refresh_trips(accounts, graph_for, monitor=monitor), refresh_cards(accounts, research)
    report = JobReport(a.trips_refreshed, b.cards_researched, a.errors + b.errors)
    if monitor is not None:  # the scheduler doubles as the alarm checker
        try:
            report.alarms = [f"{x['name']}={x['value']}" for x in monitor.check_alarms()]
        except Exception as e:
            report.errors.append(f"alarms: {type(e).__name__}: {e}"[:200])
    return report


def run_daily(hour: int, job: Callable[[], JobReport], sleep: Callable[[float], None] = time.sleep) -> None:
    """Run `job` every day at `hour`:00 local time (a minimal loop; use cron/launchd to keep it alive)."""
    while True:
        now = datetime.now()
        nxt = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        sleep((nxt - now).total_seconds())
        report = job()
        log.info("scheduler: %s", report)
