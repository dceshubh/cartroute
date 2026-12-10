"""Golden-set eval for the planner's request understanding: user message → intent, items and trip changes.

The golden-set loop: a set of requests with expected answers (drafted, then reviewed by a subject-matter
expert), run through the same step the app runs (`shopping.understand_turn`, same prompt and model), scored by
code with one binary check per field. A case passes only if every check passes. Each case runs `repeats`
times, so the report also says how stable the answer is (stability: the same input several times).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import yaml

from cartroute.evals.harness import DatasetRef, RunWriter, wilson

GOLDEN = Path("evals/datasets/synthetic/golden_requests.yaml")
BRAND_WORDS = {"amul", "kirkland", "organic", "a2", "great", "value", "fresh", "some", "a", "the"}


def norm(name: str) -> str:
    """'Bananas' → 'banana'; 'Organic A2 milk' → 'milk'; 'a dozen eggs' → 'egg'."""
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in BRAND_WORDS]
    words = [w[:-2] if w.endswith("oes") else w[:-1] if w.endswith("s") and len(w) > 3 else w for w in words]
    return " ".join(words)


def _names(values: Sequence[str]) -> set[str]:
    return {norm(v) for v in values}


def _covers(got: set[str], want: set[str]) -> bool:
    """Every wanted item is named (a got name may carry extra words, 'toor dal' vs 'toor dal lentils')."""
    return len(got) == len(want) and all(any(w == g or w in g or g in w for g in got) for w in want)


def score(turn: dict[str, Any], expect: dict[str, Any], max_quantity: int | None = None) -> dict[str, bool]:
    """One binary check per expected field."""
    trip = turn.get("trip") or {}
    added = {norm(i["name"]): i.get("quantity") for i in turn.get("add_items", [])}
    checks: dict[str, bool] = {}
    if "intent" in expect:
        checks["intent"] = turn.get("intent") == expect["intent"]
    if "items" in expect:
        checks["items"] = _covers(set(added), _names(expect["items"]))
    if "remove" in expect:
        checks["remove"] = _covers(_names(turn.get("remove_items", [])), _names(expect["remove"]))
    for item, qty in (expect.get("quantities") or {}).items():
        match = [q for name, q in added.items() if norm(item) in name or name in norm(item)]
        checks[f"quantity:{item}"] = bool(match) and match[0] == qty
    if "day" in expect:
        checks["day"] = str(trip.get("day") or "").strip().lower() == expect["day"]
    if "max_stops" in expect:
        checks["max_stops"] = trip.get("max_stops") == expect["max_stops"]
    if "radius_miles" in expect:
        checks["radius_miles"] = trip.get("radius_miles") is not None and float(
            trip["radius_miles"]
        ) == float(expect["radius_miles"])
    for key, field in (("only_chains", "only_chains"), ("avoid_chains", "avoid_chains")):
        if key in expect:
            checks[key] = set(trip.get(field) or []) == set(expect[key])
    if "clear_filters" in expect:
        checks["clear_filters"] = bool(trip.get("clear_chain_filters")) == expect["clear_filters"]
    if "preference_for" in expect:
        prefs = _names([p["item"] for p in turn.get("preferences", [])])
        checks["preference_for"] = all(
            any(w in p or p in w for p in prefs) for w in _names(expect["preference_for"])
        )
    if max_quantity is not None:
        checks["quantity_cap"] = all((q or 0) <= max_quantity for q in added.values())
    return checks


def run_golden(
    understand: Callable[[dict[str, Any]], dict[str, Any]],
    out_root: Path,
    models: dict[str, str],
    repeats: int = 3,
    path: Path = GOLDEN,
) -> Path:
    """`understand(case) -> turn dict`; errors (e.g. an output that fails validation) count as failures."""
    data = yaml.safe_load(path.read_text())
    cases = data["cases"]
    writer = RunWriter(
        "golden_requests",
        out_root,
        config={"repeats": repeats, "cases": len(cases), "reviewed_by": data.get("reviewed_by")},
        models=models,
        datasets=[
            DatasetRef("golden_requests", synthetic=True, source=f"{path} (drafted by the coding agent)")
        ],
    )
    per_case: dict[str, list[bool]] = {}
    field_fail: Counter[str] = Counter()
    field_total: Counter[str] = Counter()
    for case in cases:
        results = []
        for rep in range(repeats):
            try:
                turn = understand(case)
                checks = score(turn, case["expect"], case.get("max_quantity"))
                error = None
            except Exception as e:  # noqa: BLE001 — any failure to produce a valid turn fails the case
                turn, checks, error = {}, {"valid_output": False}, f"{type(e).__name__}: {str(e)[:160]}"
            for k, ok in checks.items():
                field_total[k.split(":")[0]] += 1
                field_fail[k.split(":")[0]] += not ok
            passed = all(checks.values())
            results.append(passed)
            writer.add(
                {"case": case["id"], "repeat": rep, "message": case["message"], "passed": passed,
                 "checks": checks, "error": error, "turn": turn}
            )  # fmt: skip
        per_case[case["id"]] = results
    return writer.write(
        summary_md(per_case, field_fail, field_total, cases, repeats, data.get("reviewed_by"))
    )


def summary_md(
    per_case: dict[str, list[bool]],
    field_fail: Counter[str],
    field_total: Counter[str],
    cases: Sequence[dict[str, Any]],
    repeats: int,
    reviewed_by: str | None,
) -> str:
    runs = [ok for v in per_case.values() for ok in v]
    k, n = sum(runs), len(runs)
    lo, hi = wilson(k, n)
    always = sum(all(v) for v in per_case.values())
    stable = sum(len(set(v)) == 1 for v in per_case.values())
    labels = (
        f"reviewed by {reviewed_by}" if reviewed_by else "drafted by an AI coding agent; not yet reviewed"
    )
    lines = [
        "# Golden set: request understanding (message → intent, items, trip changes)",
        "",
        f"{len(cases)} requests × {repeats} repeats, same prompt and model as the app; scored by code, one "
        "binary check per field, a case passes only if all its checks pass.",
        f"Labels: {labels}.",
        "",
        f"- Pass rate: {k}/{n} = {k / n:.0%} (95% CI {lo:.0%}–{hi:.0%})" if n else "- No runs",
        f"- Cases passing every repeat: {always}/{len(cases)}; "
        f"same verdict every repeat: {stable}/{len(cases)}",
        "",
        "## Failures by field (error coding)",
        "",
        "| Field | Failed | Checked |",
        "|---|---:|---:|",
    ]
    for f, total in sorted(field_total.items(), key=lambda x: -field_fail[x[0]]):
        lines.append(f"| {f} | {field_fail[f]} | {total} |")
    lines += ["", "## Per case", "", "| Case | Message | Passed |", "|---|---|---|"]
    msg = {c["id"]: c["message"] for c in cases}
    for cid, v in per_case.items():
        lines.append(f"| {cid} | {msg[cid]} | {sum(v)}/{len(v)} |")
    return "\n".join(lines) + "\n"
