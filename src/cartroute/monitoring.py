"""Production monitoring: a run record per agent run, online evals, metrics and alarms.

Every planner turn, list confirmation and scheduled re-plan runs inside `Monitor.run(...)`, which stores one
row in `monitoring.sqlite` (our own trace store, kept even when LangSmith is off):

- execution status (ok / error) and the error, task outcome (plan, question, answer…) and stop reason
- latency, LLM calls, input / output tokens per model, and the run's full cost, broken down: model tokens
  (config/model_prices.yaml; search-content tokens included), hosted web-search calls ($10 per 1k), the
  sampled judge (added when its background check finishes) and speech-to-text. Data APIs (Kroger,
  OpenStreetMap, Nominatim) are free tiers and cost $0; hosting is not per-run (deploy/aws/README.md).
- live-market coverage: brands scanned, brands that failed, items priced, stale prices used
- the LangSmith trace id, so a bad run can be opened in the trace UI

Online evals run on every record (deterministic, free): the plan's money fields reconcile, every dollar amount
in the reply comes from solver output, the plan respects the stop limit, and enough of the list is priced.
A sampled LLM judge (1 in `JUDGE_EVERY` live prices) checks a scraped price against its research notes in a
background thread. Results are stored and, when tracing is on, attached to the trace as LangSmith feedback.

`metrics()` aggregates a time window; `check_alarms()` compares it with `ALARMS` thresholds, stores what fires
and logs a warning. The scheduler checks alarms on every run; `cartroute monitor` prints them and exits 1 when
any fire, so cron or CI can page on it. User ids are stored only as a salted hash.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from cartroute.gateways.identity import acting_for

log = logging.getLogger("cartroute.monitoring")

PRICES_FILE = Path(__file__).resolve().parents[2] / "config" / "model_prices.yaml"
JUDGE_EVERY = 10  # judge 1 in N scraped prices online
MIN_RUNS_FOR_RATE_ALARMS = 5


@dataclass(frozen=True)
class AlarmRule:
    name: str
    metric: str
    op: str  # ">" or "<"
    threshold: float
    severity: str = "warning"
    help: str = ""


ALARMS: tuple[AlarmRule, ...] = (
    AlarmRule("error_rate_high", "error_rate", ">", 0.10, "critical", "More than 10% of runs failed"),
    AlarmRule("latency_p95_high", "latency_p95_s", ">", 180.0, "warning", "p95 run latency above 3 minutes"),
    AlarmRule(
        "price_coverage_low", "price_coverage", "<", 0.50, "warning", "Under half the listed items priced"
    ),
    AlarmRule(
        "store_failures_high", "brand_failure_rate", ">", 0.30, "warning", "Over 30% of store scans failed"
    ),
    AlarmRule("online_eval_failing", "online_eval_fail_rate", ">", 0.05, "critical", "Online checks failing"),
    AlarmRule(
        "daily_cost_high",
        "cost_usd",
        ">",
        5.00,
        "warning",
        "AI cost above $5 in the window (tokens + web searches + judge + speech)",
    ),  # fmt: skip
)


# --- pricing ----------------------------------------------------------------------------------------------


def load_prices(path: Path = PRICES_FILE) -> dict[str, dict[str, float]]:
    try:
        return (yaml.safe_load(path.read_text()) or {}).get("models") or {}
    except FileNotFoundError:
        return {}


def price_for(model: str, prices: dict[str, dict[str, float]]) -> dict[str, float] | None:
    """Exact id, else the longest configured id the name starts with (dated snapshots: gpt-6-luna-2026-…)."""
    if model in prices:
        return prices[model]
    hits = [m for m in prices if model.startswith(m)]
    return prices[max(hits, key=len)] if hits else None


WEB_SEARCH_USD_PER_CALL = (
    0.01  # OpenAI hosted web search: $10.00 / 1k calls (pricing page, checked 2026-12-08)
)
COST_PARTS = ("tokens_usd", "search_usd", "judge_usd", "audio_usd")


def count_web_searches(message: Any) -> int:
    """Hosted web-search calls in one model response (Responses API blocks, either LangChain format)."""
    blocks = list(message.content) if isinstance(getattr(message, "content", None), list) else []
    blocks += list((getattr(message, "additional_kwargs", None) or {}).get("tool_outputs") or [])
    return sum(
        1
        for b in blocks
        if isinstance(b, dict)
        and (
            b.get("type") == "web_search_call"
            or (b.get("type") == "server_tool_call" and b.get("name") == "web_search")
        )
    )


def cost_usd(usage: dict[str, dict[str, Any]], prices: dict[str, dict[str, float]]) -> float | None:
    """Token cost of `usage` ({model: usage_metadata}); None when any model used has no configured price."""
    total = 0.0
    for model, u in usage.items():
        p = price_for(model, prices)
        if p is None or "input" not in p or "output" not in p:
            return None
        cached = int((u.get("input_token_details") or {}).get("cache_read") or 0)
        fresh_in = max(0, int(u.get("input_tokens") or 0) - cached)
        total += fresh_in * p["input"] + cached * p.get("cached_input", p["input"])
        total += int(u.get("output_tokens") or 0) * p["output"]
    return round(total / 1_000_000, 6)


# --- run record -------------------------------------------------------------------------------------------


@dataclass
class RunRecord:
    run_id: str
    kind: str  # planner.turn, planner.confirm, scheduler.replan
    user: str  # salted hash, never the raw id
    started_at: str
    status: str = "ok"  # ok | error
    outcome: str = "unknown"  # plan | no_plan | awaiting_confirmation | answer | error
    stop_reason: str = "completed"  # completed | interrupt:confirm_list | exception:<Type>
    error: str | None = None
    latency_s: float = 0.0
    llm_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    models: dict[str, int] = field(default_factory=dict)  # model → total tokens
    search_calls: int = 0
    tokens_usd: float | None = None  # all model tokens (None: a model without a configured price)
    search_usd: float = 0.0  # hosted web-search calls
    judge_usd: float = 0.0  # sampled LLM judge, added when it finishes
    audio_usd: float = 0.0  # speech-to-text
    cost_usd: float | None = None  # total of the four (None when tokens_usd is unknown)
    items: int = 0
    items_priced: int = 0
    brands: int = 0
    brands_failed: int = 0
    trace_id: str | None = None
    langsmith_run_id: str | None = None


@dataclass
class EvalResult:
    check: str
    passed: bool
    detail: str = ""


CURRENT_RUN: contextvars.ContextVar[RunRecord | None] = contextvars.ContextVar("cartroute_run", default=None)


def _usage_handler_type() -> type:
    from langchain_core.callbacks import UsageMetadataCallbackHandler

    class CountingUsage(UsageMetadataCallbackHandler):
        """Token usage per model (langchain-core's handler), the number of LLM calls and web searches."""

        def __init__(self) -> None:
            super().__init__()
            self.calls = 0
            self.searches = 0

        def on_llm_end(self, response: Any, **kwargs: Any) -> None:
            found = sum(
                count_web_searches(getattr(g, "message", None))
                for gens in getattr(response, "generations", None) or []
                for g in gens
            )
            with self._lock:
                self.calls += 1
                self.searches += found
            super().on_llm_end(response, **kwargs)

    return CountingUsage


_USAGE_VAR: contextvars.ContextVar[Any] = contextvars.ContextVar("cartroute_usage", default=None)
_USAGE_HOOK: dict[str, bool] = {"registered": False}


def _usage_var() -> contextvars.ContextVar[Any]:
    """Register the usage handler's context var once per process (langchain's helper adds one per call)."""
    if not _USAGE_HOOK["registered"]:
        from langchain_core.tracers.context import register_configure_hook

        register_configure_hook(_USAGE_VAR, inheritable=True)
        _USAGE_HOOK["registered"] = True
    return _USAGE_VAR


class RunHandle:
    """What the code inside `Monitor.run` reports: the graph's output state and whether it is waiting."""

    def __init__(self, record: RunRecord) -> None:
        self.record = record
        self.state: dict[str, Any] = {}
        self.waiting = False

    def observe(self, state: dict[str, Any] | None, waiting: bool = False) -> None:
        self.state, self.waiting = dict(state or {}), waiting


@contextmanager
def measured() -> Iterator[Any]:
    """Count the LLM usage of the code inside (its own counter, nested runs untouched)."""
    usage = _usage_handler_type()()
    token = _usage_var().set(usage)
    try:
        yield usage
    finally:
        _USAGE_VAR.reset(token)


def usage_cost(usage: Any, prices: dict[str, dict[str, float]]) -> tuple[float | None, float]:
    """(token cost, web-search cost) of what a counter saw."""
    meta = dict(usage.usage_metadata)
    return (cost_usd(meta, prices) if meta else 0.0), round(usage.searches * WEB_SEARCH_USD_PER_CALL, 6)


def charge(part: str, usd: float) -> None:
    """Add a cost the token counter can't see (e.g. speech-to-text) to the current run, if any."""
    rec = CURRENT_RUN.get()
    if rec is not None and part in COST_PARTS and usd:
        setattr(rec, part, round((getattr(rec, part) or 0.0) + usd, 6))


def _total(rec: RunRecord) -> float | None:
    if rec.tokens_usd is None:
        return None
    return round(rec.tokens_usd + rec.search_usd + rec.judge_usd + rec.audio_usd, 6)


def _user_hash(user_id: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{user_id}".encode()).hexdigest()[:12]


def _now() -> datetime:
    return datetime.now(UTC)


class Monitor:
    def __init__(
        self,
        path: Path,
        prices: dict[str, dict[str, float]] | None = None,
        salt: str = "cartroute",
        feedback: Callable[[RunRecord, EvalResult], None] | None = None,
    ) -> None:
        self.path = path
        self.prices = load_prices() if prices is None else prices
        self.salt = salt
        self.feedback = feedback
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, kind TEXT, user TEXT, started_at TEXT, status TEXT, outcome TEXT,
                    stop_reason TEXT, error TEXT, latency_s REAL, llm_calls INTEGER, tokens_in INTEGER,
                    tokens_out INTEGER, models TEXT, cost_usd REAL, items INTEGER, items_priced INTEGER,
                    brands INTEGER, brands_failed INTEGER, trace_id TEXT, langsmith_run_id TEXT,
                    search_calls INTEGER DEFAULT 0, tokens_usd REAL, search_usd REAL DEFAULT 0,
                    judge_usd REAL DEFAULT 0, audio_usd REAL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS runs_started ON runs(started_at);
                CREATE TABLE IF NOT EXISTS online_evals (
                    run_id TEXT, at TEXT, check_name TEXT, passed INTEGER, detail TEXT);
                CREATE INDEX IF NOT EXISTS evals_at ON online_evals(at);
                CREATE TABLE IF NOT EXISTS alarms (
                    at TEXT, name TEXT, severity TEXT, metric TEXT, value REAL, threshold REAL, help TEXT);
                """
            )
            have = {r[1] for r in c.execute("PRAGMA table_info(runs)")}
            for col, decl in (
                ("search_calls", "INTEGER DEFAULT 0"),
                ("tokens_usd", "REAL"),
                ("search_usd", "REAL DEFAULT 0"),
                ("judge_usd", "REAL DEFAULT 0"),
                ("audio_usd", "REAL DEFAULT 0"),
            ):
                if col not in have:  # databases from before the cost breakdown
                    c.execute(f"ALTER TABLE runs ADD COLUMN {col} {decl}")
            # old rows: their cost was tokens only
            c.execute(
                "UPDATE runs SET tokens_usd = cost_usd WHERE tokens_usd IS NULL AND cost_usd IS NOT NULL"
            )

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    # -- recording --------------------------------------------------------------------------------------

    @contextmanager
    def run(self, kind: str, user_id: str, evals: bool = True) -> Iterator[RunHandle]:
        """Record one agent run. Exceptions are recorded and re-raised; recording itself never raises.
        `evals=False` for runs that aren't planner turns (onboarding, card research, receipts, voice,
        compaction): recorded for their outcome and cost, without the plan checks."""
        rec = RunRecord(uuid.uuid4().hex, kind, _user_hash(user_id, self.salt), _now().isoformat())
        rec.trace_id, rec.langsmith_run_id = _current_trace()
        handle = RunHandle(rec)
        usage = _usage_handler_type()()
        token, utoken = CURRENT_RUN.set(rec), _usage_var().set(usage)
        t = time.perf_counter()
        try:
            with acting_for(user_id):  # the gateways meter this run against the (hashed) user
                yield handle
        except Exception as e:
            rec.status, rec.outcome = "error", "error"
            rec.stop_reason, rec.error = f"exception:{type(e).__name__}", str(e)[:300]
            raise
        finally:
            _USAGE_VAR.reset(utoken)
            CURRENT_RUN.reset(token)
            rec.latency_s = round(time.perf_counter() - t, 3)
            rec.llm_calls = usage.calls
            rec.search_calls = usage.searches
            self._finish(rec, handle, dict(usage.usage_metadata), evals)

    def _finish(
        self, rec: RunRecord, handle: RunHandle, usage: dict[str, dict[str, Any]], evals: bool = True
    ) -> None:
        try:
            rec.tokens_in = sum(int(u.get("input_tokens") or 0) for u in usage.values())
            rec.tokens_out = sum(int(u.get("output_tokens") or 0) for u in usage.values())
            rec.models = {m: int(u.get("total_tokens") or 0) for m, u in usage.items()}
            rec.tokens_usd = cost_usd(usage, self.prices) if usage else 0.0
            rec.search_usd = round(rec.search_calls * WEB_SEARCH_USD_PER_CALL, 6)
            rec.cost_usd = _total(rec)
            if rec.status == "ok":
                describe(rec, handle.state, handle.waiting)
            else:
                describe_market(rec, handle.state)
            self.save(rec)
            for result in online_checks(handle.state, handle.waiting) if rec.status == "ok" and evals else []:
                self.record_eval(rec, result)
        except Exception as e:  # monitoring must never break the app
            log.warning("monitoring: couldn't record run %s: %s", rec.run_id, e)

    def save(self, rec: RunRecord) -> None:
        """Insert or update the run's row. The judge's cost is added by `add_judge_cost`, possibly before this
        row exists, so an update keeps the stored judge_usd and adds it to the run's own total."""
        row = asdict(rec)
        row["models"] = json.dumps(row["models"])
        cols = ", ".join(row)
        updates = ", ".join(
            f"{k} = excluded.{k}" for k in row if k not in ("run_id", "judge_usd", "cost_usd")
        )
        with self._db() as c:
            c.execute(
                f"INSERT INTO runs ({cols}) VALUES ({', '.join('?' * len(row))}) "
                f"ON CONFLICT(run_id) DO UPDATE SET {updates}, cost_usd = CASE WHEN excluded.cost_usd IS NULL"
                " THEN NULL ELSE excluded.cost_usd + COALESCE(runs.judge_usd, 0) END",
                list(row.values()),
            )

    def add_judge_cost(self, rec: RunRecord | None, usd: float | None) -> None:
        """The judge runs in the background and may finish before or after its run is saved: add its cost to
        that run's row either way (one atomic upsert; `save` keeps it)."""
        if rec is None or usd is None:
            return
        with self._db() as c:
            c.execute(
                "INSERT INTO runs (run_id, judge_usd) VALUES (?, ?) ON CONFLICT(run_id) DO UPDATE SET"
                " judge_usd = COALESCE(runs.judge_usd, 0) + excluded.judge_usd,"
                " cost_usd = CASE WHEN runs.cost_usd IS NULL THEN NULL"
                " ELSE runs.cost_usd + excluded.judge_usd END",
                (rec.run_id, usd),
            )

    def record_eval(self, rec: RunRecord | None, result: EvalResult) -> None:
        with self._db() as c:
            c.execute(
                "INSERT INTO online_evals VALUES (?, ?, ?, ?, ?)",
                (
                    rec.run_id if rec else None,
                    _now().isoformat(),
                    result.check,
                    int(result.passed),
                    result.detail,
                ),
            )
        if not result.passed:
            log.warning("online eval failed: %s (%s)", result.check, result.detail)
        if rec is not None and self.feedback is not None:
            try:
                self.feedback(rec, result)
            except Exception as e:
                log.debug("feedback not sent: %s", e)

    # -- reading ----------------------------------------------------------------------------------------

    def runs(self, hours: float = 24, limit: int = 500) -> list[dict[str, Any]]:
        since = (_now() - timedelta(hours=hours)).isoformat()
        with self._db() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT * FROM runs WHERE started_at >= ? ORDER BY started_at DESC LIMIT ?", (since, limit)
            ).fetchall()
        return [{**dict(r), "models": json.loads(r["models"] or "{}")} for r in rows]

    def evals(self, hours: float = 24) -> list[dict[str, Any]]:
        since = (_now() - timedelta(hours=hours)).isoformat()
        with self._db() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute("SELECT * FROM online_evals WHERE at >= ? ORDER BY at DESC", (since,)).fetchall()
        return [dict(r) for r in rows]

    def fired(self, hours: float = 24) -> list[dict[str, Any]]:
        since = (_now() - timedelta(hours=hours)).isoformat()
        with self._db() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute("SELECT * FROM alarms WHERE at >= ? ORDER BY at DESC", (since,)).fetchall()
        return [dict(r) for r in rows]

    def metrics(self, hours: float = 24) -> dict[str, Any]:
        return compute_metrics(self.runs(hours, limit=100_000), self.evals(hours))

    def check_alarms(self, hours: float = 24, rules: Sequence[AlarmRule] = ALARMS) -> list[dict[str, Any]]:
        """Alarms firing over the window. Each fires at most once per hour in the alarm log."""
        m = self.metrics(hours)
        firing = evaluate_alarms(m, rules)
        recent = {a["name"] for a in self.fired(hours=1)}
        with self._db() as c:
            for a in firing:
                if a["name"] in recent:
                    continue
                c.execute(
                    "INSERT INTO alarms VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        _now().isoformat(),
                        a["name"],
                        a["severity"],
                        a["metric"],
                        a["value"],
                        a["threshold"],
                        a["help"],
                    ),
                )
                log.warning("ALARM %s [%s]: %s = %s (threshold %s)", a["name"], a["severity"], a["metric"],
                            a["value"], a["threshold"])  # fmt: skip
        return firing


def _current_trace() -> tuple[str | None, str | None]:
    try:
        from langsmith import get_current_run_tree

        rt = get_current_run_tree()
    except Exception:
        return None, None
    if rt is None:
        return None, None
    return str(rt.trace_id), str(rt.id)


# --- outcome and online checks ----------------------------------------------------------------------------


def describe_market(rec: RunRecord, state: dict[str, Any]) -> None:
    m = state.get("market") or {}
    items = [e.get("name") for e in state.get("shopping_list") or []]
    priced = m.get("priced_at_brands") or {}
    rec.items = len(items) or len(priced)
    rec.items_priced = sum(1 for v in priced.values() if v) if priced else 0
    rec.brands = len(m.get("brands") or [])
    rec.brands_failed = len(m.get("errors") or [])


def describe(rec: RunRecord, state: dict[str, Any], waiting: bool) -> None:
    """Task outcome and stop reason from the graph's output state."""
    describe_market(rec, state)
    if waiting:
        rec.outcome, rec.stop_reason = "awaiting_confirmation", "interrupt:confirm_list"
    elif state.get("plan"):
        status = (state["plan"] or {}).get("status")
        rec.outcome = "plan" if status == "optimal" else "no_plan"
    elif state.get("reply"):
        rec.outcome = "answer"
    else:
        rec.outcome = "no_reply"


_MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)")


def _numbers(obj: Any) -> set[float]:
    out: set[float] = set()
    if isinstance(obj, bool):
        return out
    if isinstance(obj, int | float):
        out.add(round(float(obj), 2))
    elif isinstance(obj, dict):
        for v in obj.values():
            out |= _numbers(v)
    elif isinstance(obj, list | tuple):
        for v in obj:
            out |= _numbers(v)
    elif isinstance(obj, str):
        out |= {round(float(x.replace(",", "")), 2) for x in _MONEY.findall(obj)}
    return out


def online_checks(state: dict[str, Any], waiting: bool = False) -> list[EvalResult]:
    """Deterministic checks on one run's output (cheap enough to run on every turn)."""
    out: list[EvalResult] = []
    plan = state.get("plan")
    reply = state.get("reply") or ""
    if plan and plan.get("status") == "optimal":
        stops = plan.get("stops") or []
        lines = sum(ln.get("line_cost", 0) for s in stops for ln in s.get("lines", []))
        sub = sum(s.get("subtotal", 0) for s in stops)
        net = plan.get("item_cost", 0) - plan.get("discounts", 0) - plan.get("rewards", 0)
        ok = abs(lines - sub) < 0.02 and abs(sub - plan.get("item_cost", 0)) < 0.02
        ok = ok and abs(net - plan.get("net_cost", 0)) < 0.02
        out.append(EvalResult("plan_reconciles", ok, "" if ok else f"lines={lines:.2f} subtotal={sub:.2f}"))
        cap = (state.get("constraints") or {}).get("max_stops")
        if cap:
            ok = len(stops) <= int(cap)
            out.append(EvalResult("respects_max_stops", ok, f"{len(stops)} stops, limit {cap}"))
    if reply and not waiting:
        # Every dollar amount the user reads must come from solver / market output (the LLM never computes).
        # A coarse check: an invented amount that happens to equal some number in the state passes.
        allowed = _numbers({k: v for k, v in state.items() if k not in ("reply", "message", "history")})
        said = _numbers(reply)
        bad = sorted(x for x in said if not any(abs(x - a) <= 0.01 for a in allowed))
        out.append(EvalResult("reply_amounts_grounded", not bad, f"ungrounded: {bad}" if bad else ""))
    priced = (state.get("market") or {}).get("priced_at_brands")
    if priced and plan:
        share = sum(1 for v in priced.values() if v) / len(priced)
        out.append(EvalResult("price_coverage_ok", share >= 0.5, f"{share:.0%} of items priced"))
    return out


# --- sampled LLM judge on live prices ---------------------------------------------------------------------

_JUDGE: dict[str, Any] = {"llm": None, "monitor": None, "rate": 1 / JUDGE_EVERY, "rnd": random.Random()}


def enable_online_judge(
    monitor: Monitor, llm: Any, every: int = JUDGE_EVERY, seed: int | None = None
) -> None:
    _JUDGE.update(llm=llm, monitor=monitor, rate=1 / max(1, every), rnd=random.Random(seed))


def sample_prices_for_judge(scans: Sequence[dict[str, Any]], background: bool = True) -> int:
    """Send a random 1-in-N of the freshly scraped prices (those with research notes) to the judge."""
    llm, monitor = _JUDGE["llm"], _JUDGE["monitor"]
    if llm is None or monitor is None:
        return 0
    picked = [
        {"brand": s["brand_key"], "notes": s["notes"], "row": r}
        for s in scans
        if s.get("notes")
        for r in s.get("prices", [])[int(s.get("from_cache") or 0) :]  # cached rows aren't from these notes
        if r.get("source_kind") not in ("receipt", "kroger_api") and not r.get("stale")
        and _JUDGE["rnd"].random() < _JUDGE["rate"]
    ]  # fmt: skip
    rec = CURRENT_RUN.get()
    for item in picked:
        if background:
            ctx = contextvars.copy_context()  # keeps the acting user's tag for the LLM gateway
            threading.Thread(target=ctx.run, args=(_judge_one, monitor, llm, rec, item), daemon=True).start()
        else:
            _judge_one(monitor, llm, rec, item)
    return len(picked)


def _judge_one(monitor: Monitor, llm: Any, rec: RunRecord | None, item: dict[str, Any]) -> None:
    from cartroute.evals.judge import judge

    r = item["row"]
    what = f"{item['brand']} · {r.get('item')} · ${r.get('price')}"
    try:
        with measured() as usage:
            v = judge(llm, item)
        tokens, searches = usage_cost(usage, monitor.prices)
        monitor.add_judge_cost(rec, None if tokens is None else tokens + searches)
        monitor.record_eval(
            rec, EvalResult("judge_price_supported", v.verdict == "SUPPORTED", f"{what}: {v.reasoning}"[:300])
        )
    except Exception as e:
        log.warning("online judge failed on %s: %s", what, e)


# --- metrics and alarms -----------------------------------------------------------------------------------


def _pct(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(q * (len(s) - 1))))], 3)


def compute_metrics(runs: Sequence[dict[str, Any]], evals: Sequence[dict[str, Any]]) -> dict[str, Any]:
    n = len(runs)
    lat = [r["latency_s"] for r in runs if r["status"] == "ok"]
    scanned = [r for r in runs if r.get("brands")]
    items = sum(r["items"] or 0 for r in scanned)
    brands = sum(r["brands"] or 0 for r in scanned)
    costs = [r["cost_usd"] for r in runs]
    known = [c for c in costs if c is not None]
    parts = {p: round(sum(r.get(p) or 0 for r in runs), 4) for p in COST_PARTS}
    by_kind: dict[str, dict[str, float]] = {}
    for r in runs:
        k = by_kind.setdefault(r.get("kind") or "unknown", {"runs": 0, "cost_usd": 0.0})
        k["runs"] += 1
        k["cost_usd"] = round(k["cost_usd"] + (r["cost_usd"] or 0), 4)
    outcomes: dict[str, int] = {}
    for r in runs:
        outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
    by_check: dict[str, list[int]] = {}
    for e in evals:
        by_check.setdefault(e["check_name"], []).append(e["passed"])
    return {
        "runs": n,
        "errors": sum(r["status"] == "error" for r in runs),
        "error_rate": round(sum(r["status"] == "error" for r in runs) / n, 4) if n else None,
        "latency_p50_s": _pct(lat, 0.5),
        "latency_p95_s": _pct(lat, 0.95),
        "tokens": sum((r["tokens_in"] or 0) + (r["tokens_out"] or 0) for r in runs),
        "cost_usd": round(sum(known), 4) if known else (0.0 if n else None),
        "cost_unknown_runs": sum(c is None for c in costs),
        "cost_parts": parts,
        "cost_per_run_usd": round(sum(known) / len(known), 4) if known else None,
        "cost_by_kind": by_kind,
        "search_calls": sum(r.get("search_calls") or 0 for r in runs),
        "price_coverage": round(sum(r["items_priced"] or 0 for r in scanned) / items, 4) if items else None,
        "brand_failure_rate": round(sum(r["brands_failed"] or 0 for r in scanned) / brands, 4)
        if brands
        else None,
        "outcomes": outcomes,
        "online_evals": {k: {"n": len(v), "passed": sum(v)} for k, v in sorted(by_check.items())},
        "online_eval_fail_rate": round(1 - sum(map(sum, by_check.values())) / len(evals), 4)
        if evals
        else None,
    }


def evaluate_alarms(m: dict[str, Any], rules: Sequence[AlarmRule] = ALARMS) -> list[dict[str, Any]]:
    firing = []
    for rule in rules:
        value = m.get(rule.metric)
        if value is None:
            continue
        if (
            rule.metric in ("error_rate", "online_eval_fail_rate")
            and (m.get("runs") or 0) < MIN_RUNS_FOR_RATE_ALARMS
        ):
            continue  # one failure in two runs is noise, not an outage
        if (rule.op == ">" and value > rule.threshold) or (rule.op == "<" and value < rule.threshold):
            firing.append({**asdict(rule), "value": value})
    return firing


# --- wiring -----------------------------------------------------------------------------------------------


def langsmith_feedback(rec: RunRecord, result: EvalResult) -> None:
    """Attach an online-eval result to the run's LangSmith trace (no-op when the run wasn't traced)."""
    if not rec.langsmith_run_id:
        return
    from langsmith.run_trees import get_cached_client

    from cartroute.observability import agent_address

    client = get_cached_client()
    address = agent_address()  # feedback must name where the run lives: its agent address, else its project
    if address:
        where: dict[str, Any] = {"address": address}
    else:
        project = os.environ.get("LANGSMITH_PROJECT", "cartroute")
        where = {"session_id": client.read_project(project_name=project).id}
    client.create_feedback(
        **where,
        run_id=rec.langsmith_run_id,
        trace_id=rec.trace_id,
        key=f"online.{result.check}",
        score=1.0 if result.passed else 0.0,
        comment=result.detail[:500] or None,
    )


_MONITORS: dict[Path, Monitor] = {}
_LOCK = threading.Lock()


def monitor_for(state_dir: Path) -> Monitor:
    """One Monitor per state directory (shared by the app's sessions), with LangSmith feedback."""
    path = (state_dir / "monitoring.sqlite").resolve()
    with _LOCK:
        if path not in _MONITORS:
            _MONITORS[path] = Monitor(path, feedback=langsmith_feedback)
        return _MONITORS[path]
