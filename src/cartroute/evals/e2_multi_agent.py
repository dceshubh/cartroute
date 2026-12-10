"""E2: multi-agent fan-out (one price agent per brand) vs one single agent, live.

PLAN §2 P2 item 11 and P4 item 7.

Same brands (from the recorded snapshot), same items (its lists), same models (search + extractor), same
time budget (per-request timeout = BUDGET_S; a run that exceeds the budget counts as no prices), same
validation (`validate_prices`: cited URL, listed item, plausible price), no cache and no Kroger API in
either arm.

    Arm A (multi-agent): the live market graph — LangGraph `Send` fans out one web-search agent per brand.
    Arm B (single agent): ONE hosted web-search call asked to price every item at every brand (the hosted
                          tool runs its own internal search loop), then ONE extraction into
                          (store, item) rows.

Measured per (list, repeat):
  - coverage: validated (brand, item) pairs / (brands × items)
  - price agreement between arms where both priced a pair (|a − b| / mean, on a common unit)
  - wall-clock latency (p50, p95)
  - fault recovery: every model call (search and extraction) goes through `FlakyRunnable`, which fails 20% of
    calls (seeded); a plan is USABLE if the exact solver returns a plan covering ≥ 75% of the list's items.

Pre-registered rule (PLAN §4): adopt the orchestrator + sub-agents only if price retrieval is no worse (CI
overlaps or is better) AND fault recovery or p95 latency improves beyond the 95% CI. Otherwise ship the single
agent and log the pivot. Price retrieval has no ground truth here, so coverage stands in for it (stated).
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from cartroute.agents.market import (
    EXTRACT_PROMPT,
    Brand,
    BrandScan,
    FoundPrice,
    build_market_graph,
    comparable_offers,
    validate_prices,
)
from cartroute.agents.offers import citations_from
from cartroute.data.world import normalize
from cartroute.domain.models import PlanStatus
from cartroute.evals.harness import DatasetRef, RunWriter
from cartroute.evals.market_snapshot import LISTS, Snapshot, build_problem, load_lists
from cartroute.evals.stats import bootstrap_ci, bootstrap_diff_ci, fmt_ci, p50, p95, wilson_ci
from cartroute.solver.solver import solve

BUDGET_S = 600.0
FAULT_RATE = 0.2
USABLE_MIN_ITEM_SHARE = 0.75


# --- fault injection -----------------------------------------------------------------------------------


class InjectedFault(RuntimeError):
    pass


class FlakyRunnable:
    """Wraps a model: each invoke (and each structured-output invoke) fails with probability `rate`."""

    def __init__(
        self, inner: Any, rate: float, rng: random.Random, lock: threading.Lock | None = None
    ) -> None:
        self.inner, self.rate, self.rng = inner, rate, rng
        self.lock = lock or threading.Lock()
        self.calls = 0
        self.failed = 0

    def _roll(self) -> None:
        with self.lock:
            self.calls += 1
            fail = self.rng.random() < self.rate
            if fail:
                self.failed += 1
        if fail:
            raise InjectedFault("injected tool-call failure")

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        self._roll()
        return self.inner.invoke(*args, **kwargs)

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        outer, inner = self, self.inner.with_structured_output(schema, **kwargs)

        class _Structured:
            def invoke(self, *args: Any, **kw: Any) -> Any:
                outer._roll()
                return inner.invoke(*args, **kw)

        return _Structured()


# --- arm B: one single agent ---------------------------------------------------------------------------


class StorePrice(FoundPrice):
    store: str = Field(description="Store name exactly as listed")


class MarketPrices(BaseModel):
    prices: list[StorePrice] = []


def single_agent_prompt(brands: Sequence[Brand], area: str, items: Sequence[str]) -> str:
    stores = "\n".join(f"- {b.name}" for b in brands)
    listing = "\n".join(f"- {i}" for i in items)
    return (
        f"Find the current shelf price of each item below at EACH of these grocery stores near {area}. "
        "Prefer each store's own website or weekly ad; otherwise a delivery app listing for that store "
        "(say which). "
        "For each store and item give the exact product (brand, size), the price, whether it is per pound, "
        "whether it is a sale price, and cite the page. Pick the everyday version most shoppers buy (e.g. a "
        "half-gallon or gallon of milk, loose tomatoes per lb). If you can't find a price for an item at a "
        f"store, say so; never estimate.\nStores:\n{stores}\nItems:\n{listing}"
    )


SINGLE_EXTRACT = (
    EXTRACT_PROMPT
    + " Give one entry per (store, item) pair, with `store` copied exactly from the store list."
)


def match_brand(said: str, brands: Sequence[Brand]) -> Brand | None:
    n = normalize(said)
    for b in brands:
        if normalize(b.name) == n:
            return b
    hits = [b for b in brands if normalize(b.name) in n or n in normalize(b.name)]
    return max(hits, key=lambda b: len(b.name)) if hits else None


def single_agent_scan(
    brands: Sequence[Brand], items: Sequence[str], area: str, search_llm: Any, extract_llm: Any
) -> list[dict[str, Any]]:
    """One search call + one extraction for all brands; rows validated per brand like the per-brand agents."""
    t = time.perf_counter()
    scans = {b.key: BrandScan(b.key) for b in brands}

    def fail(msg: str) -> list[dict[str, Any]]:
        for s in scans.values():
            s.error, s.seconds = msg, time.perf_counter() - t
        return [s.__dict__ for s in scans.values()]

    try:
        reply = search_llm.invoke([HumanMessage(single_agent_prompt(brands, area, items))])
        cites = citations_from(reply)
        if not cites:
            return fail("search returned no cited pages")
        urls = "\n".join(f"- {u}" for u in cites)
        stores = "\n".join(f"- {b.name}" for b in brands)
        raw = extract_llm.with_structured_output(MarketPrices).invoke(
            [
                SystemMessage(SINGLE_EXTRACT),
                HumanMessage(
                    f"Stores:\n{stores}\nNotes:\n{getattr(reply, 'text', '')}\n\nCited URLs:\n{urls}"
                ),
            ]
        )
        found = raw if isinstance(raw, MarketPrices) else MarketPrices.model_validate(raw)
    except Exception as e:
        return fail(f"{type(e).__name__}: {e}"[:300])
    by_brand: dict[str, list[FoundPrice]] = {b.key: [] for b in brands}
    unknown: list[str] = []
    for row in found.prices:
        b = match_brand(row.store, brands)
        if b is None:
            unknown.append(row.store)
            continue
        by_brand[b.key].append(FoundPrice.model_validate(row.model_dump(exclude={"store"})))
    secs = time.perf_counter() - t
    for key, rows in by_brand.items():
        s = scans[key]
        s.prices, s.dropped = validate_prices(rows, items, cites)
        s.seconds = secs
    if unknown:
        scans[brands[0].key].dropped.append(f"rows for unlisted stores: {sorted(set(unknown))}"[:300])
    return [s.__dict__ for s in scans.values()]


def multi_agent_scan(
    brands: Sequence[Brand],
    items: Sequence[str],
    area: str,
    home: tuple[float, float],
    search_llm: Any,
    extract_llm: Any,
) -> list[dict[str, Any]]:
    # retries=0: the single-agent arm has no retry, so neither does this one (a fair architecture comparison).
    graph = build_market_graph(
        {b.key: b for b in brands},
        area,
        home,
        search_llm,
        extract_llm,
        None,
        None,
        retries=0,
        source_order=False,
    )
    out = graph.invoke(
        {"brand_keys": [b.key for b in brands], "items": list(items), "scans": []},
        {"max_concurrency": max(1, len(brands))},
    )
    return list(out.get("scans", []))


# --- metrics -------------------------------------------------------------------------------------------


def priced_pairs(
    scans: Sequence[dict[str, Any]], items: Sequence[str]
) -> dict[tuple[str, str], dict[str, Any]]:
    from cartroute.agents.market import match_item

    out: dict[tuple[str, str], dict[str, Any]] = {}
    for s in scans:
        for r in s["prices"]:
            item = match_item(r["item"], items)
            if item is not None:
                out.setdefault((s["brand_key"], item), r)
    return out


def unit_price_diff(a: dict[str, Any], b: dict[str, Any]) -> float | None:
    """|a − b| / mean(a, b) on a common unit (comparable_offers); None when the rows aren't comparable."""
    offers = comparable_offers([a, b])
    if len(offers) != 2:
        return None
    ua, ub = (price / qty for _, price, qty, _ in offers)
    return abs(ua - ub) / ((ua + ub) / 2) if ua + ub > 0 else None


@dataclass
class ArmRun:
    scans: list[dict[str, Any]]
    seconds: float
    over_budget: bool


def run_arm(
    arm: Literal["multi", "single"],
    brands: Sequence[Brand],
    items: Sequence[str],
    area: str,
    home: tuple[float, float],
    search_llm: Any,
    extract_llm: Any,
    budget_s: float = BUDGET_S,
) -> ArmRun:
    t = time.perf_counter()
    if arm == "multi":
        scans = multi_agent_scan(brands, items, area, home, search_llm, extract_llm)
    else:
        scans = single_agent_scan(brands, items, area, search_llm, extract_llm)
    secs = time.perf_counter() - t
    return ArmRun(scans, secs, secs > budget_s)


def plan_usable(
    snap: Snapshot, list_id: str, items: list[str], scans: list[dict[str, Any]]
) -> tuple[bool, int]:
    """(usable, items planned): the exact solver plans ≥ USABLE_MIN_ITEM_SHARE of the list on these prices."""
    p = build_problem(
        list_id,
        items,
        snap.brands,
        scans,
        snap.home,
        snap.radius_miles,
        snap.captured_at.date(),
        datetime.now(UTC),
        max_stops=3,
    )
    if p.req is None:
        return False, 0
    plan = solve(p.req, p.ctx)
    if plan.status is not PlanStatus.OPTIMAL:
        return False, 0
    planned = len({ln.item_id for s in plan.stops for ln in s.lines})
    return planned >= USABLE_MIN_ITEM_SHARE * len(items), planned


def run_e2(
    snap: Snapshot,
    snapshot_path: Path,
    search_llm: Any,
    extract_llm: Any,
    out_root: Path,
    models: dict[str, str],
    repeats: int = 3,
    fault_rate: float = FAULT_RATE,
    seed: int = 7,
    budget_s: float = BUDGET_S,
    list_ids: Sequence[str] | None = None,
    log: Any = print,
) -> Path:
    lists = load_lists(LISTS)
    brands = snap.brands
    writer = RunWriter(
        experiment="e2_multi_agent",
        root=out_root,
        config={
            "snapshot": snapshot_path.name,
            "brands": [b.key for b in brands],
            "repeats": repeats,
            "fault_rate": fault_rate,
            "seed": seed,
            "budget_s": budget_s,
            "usable_min_item_share": USABLE_MIN_ITEM_SHARE,
            "area": snap.area,
            "cache": None,
            "kroger_api": False,
        },
        models=models,
        datasets=[
            DatasetRef(snap.snapshot_id, False, f"brands/stores from {snapshot_path.name} (OpenStreetMap)"),
            DatasetRef(lists["dataset_id"], True, "SYNTHETIC lists (invented, hand-written); scenario only"),
            DatasetRef("live-web-prices", False, "prices fetched live in this run from cited web pages"),
        ],
    )
    rng = random.Random(seed)
    ids = list(list_ids or snap.lists)
    n = 0
    for faults in (False, True):
        for list_id in ids:
            items = snap.lists[list_id]
            for r in range(repeats):
                order = ["multi", "single"] if n % 2 == 0 else ["single", "multi"]  # alternate who goes first
                n += 1
                for arm in order:
                    s_llm, e_llm = search_llm, extract_llm
                    flaky: list[FlakyRunnable] = []
                    if faults:
                        lock = threading.Lock()
                        frng = random.Random(rng.random())
                        flaky = [
                            FlakyRunnable(search_llm, fault_rate, frng, lock),
                            FlakyRunnable(extract_llm, fault_rate, frng, lock),
                        ]
                        s_llm, e_llm = flaky
                    run = run_arm(arm, brands, items, snap.area, snap.home, s_llm, e_llm, budget_s)  # type: ignore[arg-type]
                    scans = [] if run.over_budget else run.scans
                    pairs = priced_pairs(scans, items)
                    usable, planned = plan_usable(snap, list_id, items, scans)
                    row = {
                        "list_id": list_id,
                        "repeat": r,
                        "faults": faults,
                        "arm": arm,
                        "seconds": round(run.seconds, 2),
                        "over_budget": run.over_budget,
                        "n_brands": len(brands),
                        "n_items": len(items),
                        "priced_pairs": len(pairs),
                        "coverage": len(pairs) / (len(brands) * len(items)),
                        "items_priced_anywhere": len({i for _, i in pairs}),
                        "usable_plan": usable,
                        "items_planned": planned,
                        "model_calls": sum(f.calls for f in flaky) if faults else None,
                        "injected_failures": sum(f.failed for f in flaky) if faults else None,
                        "infra_error": infra_error(run.scans),
                        "errors": sorted({s["brand_key"] for s in run.scans if s.get("error")}),
                        "error_samples": sorted({str(s["error"])[:120] for s in run.scans if s.get("error")})[
                            :3
                        ],
                        "prices": {
                            f"{b}|{i}": {k: v for k, v in row_.items() if k != "item"}
                            for (b, i), row_ in pairs.items()
                        },
                        "synthetic_list": True,
                    }
                    writer.add(row)
                    log(
                        f"  {'fault' if faults else 'clean'} {list_id} r{r} {arm:<6} {run.seconds:6.1f}s "
                        f"coverage {row['coverage']:.0%} usable={usable}"
                    )
    return writer.write(summarize(writer._rows, snap))


INFRA_ERRORS = ("APIConnectionError", "OpenAIConnectionError", "RateLimitError", "AuthenticationError")


def infra_error(scans: Sequence[dict[str, Any]]) -> bool:
    """True when a scan failed for an infrastructure reason (network down, quota, auth), not the method.

    Such runs measure the provider's outage, not the architecture, so they are kept in results.jsonl but
    left out of every metric (and the count is reported). Injected faults and timeouts are NOT infra errors.
    """

    def kind(s: dict[str, Any]) -> str:  # "OpenAIRateLimitError: …" → "OpenAIRateLimitError"
        return str(s.get("error") or "").split(":", 1)[0]

    return any(kind(s).endswith(INFRA_ERRORS) for s in scans)


def agreement(rows: list[dict[str, Any]]) -> list[float]:
    """Relative price difference for every (list, repeat, brand, item) both clean arms priced."""
    by = {(r["list_id"], r["repeat"], r["arm"]): r for r in rows if not r["faults"]}
    diffs = []
    for (lid, rep, arm), r in by.items():
        if arm != "multi" or (lid, rep, "single") not in by:
            continue
        other = by[(lid, rep, "single")]["prices"]
        for key, a in r["prices"].items():
            if key in other:
                item = key.split("|", 1)[1]
                d = unit_price_diff({**a, "item": item}, {**other[key], "item": item})
                if d is not None:
                    diffs.append(d)
    return diffs


def summarize(rows: list[dict[str, Any]], snap: Snapshot) -> str:
    excluded = [r for r in rows if r.get("infra_error")]
    bad_keys = {(r["list_id"], r["repeat"], r["faults"]) for r in excluded}  # drop both arms of a pair
    rows = [r for r in rows if (r["list_id"], r["repeat"], r["faults"]) not in bad_keys]

    def sel(arm: str, faults: bool) -> list[dict[str, Any]]:
        return [r for r in rows if r["arm"] == arm and r["faults"] == faults]

    def paired(key: str, faults: bool) -> tuple[list[float], list[float]]:
        a = {(r["list_id"], r["repeat"]): r[key] for r in sel("multi", faults)}
        b = {(r["list_id"], r["repeat"]): r[key] for r in sel("single", faults)}
        ks = sorted(set(a) & set(b))
        return [float(a[k]) for k in ks], [float(b[k]) for k in ks]

    cov = {arm: bootstrap_ci([r["coverage"] for r in sel(arm, False)]) for arm in ("multi", "single")}
    cov_diff = bootstrap_diff_ci(*paired("coverage", False), paired=True)
    lat = {arm: [r["seconds"] for r in sel(arm, False)] for arm in ("multi", "single")}
    lat50 = {a: bootstrap_ci(x, stat=p50) for a, x in lat.items()}
    lat95 = {a: bootstrap_ci(x, stat=p95) for a, x in lat.items()}
    lat95_gain = bootstrap_diff_ci(lat["single"], lat["multi"], stat=p95)  # > 0: multi is faster
    use = {
        (arm, f): wilson_ci(sum(r["usable_plan"] for r in sel(arm, f)), len(sel(arm, f)))
        for arm in ("multi", "single")
        for f in (False, True)
    }
    fault_gain = bootstrap_diff_ci(*paired("usable_plan", True), paired=True)  # > 0: multi recovers more
    fcov = {arm: bootstrap_ci([r["coverage"] for r in sel(arm, True)]) for arm in ("multi", "single")}
    diffs = agreement(rows)
    agree = bootstrap_ci(diffs, stat=p50) if diffs else (float("nan"),) * 3
    within10 = wilson_ci(sum(d <= 0.10 for d in diffs), len(diffs))
    inj = sum(r["injected_failures"] or 0 for r in rows)
    calls = sum(r["model_calls"] or 0 for r in rows)

    no_worse = cov["multi"][0] >= cov["single"][0] or cov["multi"][2] >= cov["single"][1]
    fault_better = fault_gain[1] > 0
    latency_better = lat95_gain[1] > 0
    n_clean = len(sel("multi", False))
    adopt = no_worse and (fault_better or latency_better)
    has_data = n_clean > 0 and len(sel("multi", True)) > 0
    lines = [
        "# E2: multi-agent fan-out vs single agent (live web search)",
        "",
        f"Brands: {len(snap.brands)} from snapshot `{snap.snapshot_id}` (OpenStreetMap, Bellevue WA, 5 mi). "
        "Lists: **SYNTHETIC** (invented); prices fetched live in this run from cited pages (real). "
        f"Same models, same validation, no cache, per-request timeout {BUDGET_S:.0f}s.",
        "",
        "| Metric | Synthetic? | multi-agent (A) | single agent (B) | A − B [95% CI] |",
        "|---|---|---|---|---|",
        f"| coverage, clean (n={n_clean} each) | lists: yes | {fmt_ci(cov['multi'], pct=True, digits=1)} | "
        f"{fmt_ci(cov['single'], pct=True, digits=1)} | {fmt_ci(cov_diff, pct=True, digits=1)} (paired) |",
        f"| latency p50 s | lists: yes | {fmt_ci(lat50['multi'], digits=1)} | "
        f"{fmt_ci(lat50['single'], digits=1)} | |",
        f"| latency p95 s | lists: yes | {fmt_ci(lat95['multi'], digits=1)} | "
        f"{fmt_ci(lat95['single'], digits=1)} | "
        f"B − A = {fmt_ci(lat95_gain, digits=1)} |",
        f"| usable plans, clean | lists: yes | {fmt_ci(use[('multi', False)], pct=True, digits=0)} | "
        f"{fmt_ci(use[('single', False)], pct=True, digits=0)} | |",
        f"| usable plans, {FAULT_RATE:.0%} faults | lists: yes | "
        f"{fmt_ci(use[('multi', True)], pct=True, digits=0)} | "
        f"{fmt_ci(use[('single', True)], pct=True, digits=0)} | "
        f"{fmt_ci(fault_gain, pct=True, digits=0)} (paired) |",
        f"| coverage, {FAULT_RATE:.0%} faults | lists: yes | {fmt_ci(fcov['multi'], pct=True, digits=1)} | "
        f"{fmt_ci(fcov['single'], pct=True, digits=1)} | |",
        "",
        f"Price agreement where both arms priced the same (brand, item), clean runs: {len(diffs)} "
        f"pairs; median relative difference {fmt_ci(agree, pct=True, digits=1)}; "
        f"within 10%: {fmt_ci(within10, pct=True, digits=0)}.",
        f"Fault injection: {inj} of {calls} model calls failed (target {FAULT_RATE:.0%}). "
        f"Usable plan = exact solver plans ≥ {USABLE_MIN_ITEM_SHARE:.0%} of the list. "
        "CIs: bootstrap (means, quantiles, differences), "
        "Wilson (proportions).",
        f"Excluded for infrastructure errors (network/quota/auth; both arms of the pair dropped): "
        f"{len(excluded)} arm runs, {len(bad_keys)} pairs.",
        "",
        "## Pre-registered rule (PLAN §4)",
        "Adopt orchestrator + sub-agents only if price retrieval is no worse (CI overlaps or better) "
        "AND fault recovery or p95 latency improves beyond the 95% CI; otherwise ship the single agent. "
        "Retrieval has no ground truth here; validated coverage stands in for it.",
        "",
        f"- coverage no worse: {'yes' if no_worse else 'NO'}",
        f"- fault recovery better beyond CI: {'yes' if fault_better else 'no'}",
        f"- p95 latency better beyond CI: {'yes' if latency_better else 'no'}",
        "",
        "**Decision: "
        + (
            "none: no usable pairs after excluding infrastructure errors"
            if not has_data
            else "adopt the orchestrator + sub-agents (multi-agent)"
            if adopt
            else "ship the single agent"
        )
        + ".**",
        "",
    ]
    return "\n".join(lines)
