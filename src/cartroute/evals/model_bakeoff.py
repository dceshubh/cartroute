"""Model selection experiment: which OpenAI model to use for each LLM role, measured on our own tasks.

Tasks (hand-written, labelled SYNTHETIC datasets in evals/datasets/synthetic/):
  * router      — classify a chat message into one of six intents (accuracy, latency)
  * extraction  — onboarding fact extraction, including traps: an unstated discount %, a card whose network
                  is not in its name, an unsupported membership (field-level accuracy, latency)

Results go to a run folder like every other experiment; the chosen models are recorded in an ADR.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage

from cartroute.agents.onboarding import ProfileExtraction, extract
from cartroute.domain.models import Chain
from cartroute.evals.harness import DatasetRef, RunWriter
from cartroute.graph.chat_graph import ROUTER_PROMPT, parse_intent

DATASETS = Path(__file__).resolve().parents[3] / "evals" / "datasets" / "synthetic"


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


@dataclass
class Score:
    correct: float
    total: int
    latencies: list[float]
    errors: int = 0


def score_router(llm: BaseChatModel, cases: list[dict[str, Any]]) -> tuple[Score, list[dict[str, Any]]]:
    rows, lat, ok, errors = [], [], 0, 0
    for c in cases:
        t = time.perf_counter()
        try:
            got = parse_intent(llm.invoke([SystemMessage(ROUTER_PROMPT), HumanMessage(c["text"])]).text).value
        except Exception as e:  # count provider errors as wrong, but keep going
            got, errors = f"error: {type(e).__name__}", errors + 1
        lat.append(time.perf_counter() - t)
        ok += got == c["intent"]
        rows.append({"task": "router", "text": c["text"], "expected": c["intent"], "got": got})
    return Score(ok, len(cases), lat, errors), rows


def _extraction_checks(ext: ProfileExtraction, exp: dict[str, Any]) -> dict[str, bool]:
    cards = {c.name.lower(): c.network for c in ext.cards}
    checks: dict[str, bool] = {}
    want_cards = exp.get("cards", {})
    checks["cards"] = len(cards) == len(want_cards) and all(
        any(w in name for name in cards) for w in want_cards
    )
    checks["networks_not_invented"] = all(
        any(w in name and net == want for name, net in cards.items()) for w, want in want_cards.items()
    )
    checks["memberships"] = sorted(m.lower() for m in ext.memberships) == sorted(exp.get("memberships", []))
    perks = {(p.chain_id or ""): p.percent_off for p in ext.perks}
    want_perks = exp.get("perks", {})
    checks["perks"] = set(perks) == set(want_perks) and all(perks[k] == v for k, v in want_perks.items())
    if "home" in exp:
        checks["home"] = (ext.home or None) == exp["home"] or (
            exp["home"] and exp["home"] in (ext.home or "")
        )
    if "home_contains" in exp:
        checks["home"] = exp["home_contains"] in (ext.home or "").lower()
    for k in ("radius_miles", "max_stops"):
        if k in exp:
            checks[k] = getattr(ext, k) == exp[k]
    if exp.get("asks_question"):
        checks["asks_question"] = bool(ext.questions)
    return checks


def score_extraction(
    llm: BaseChatModel, cases: list[dict[str, Any]], chains: list[Chain]
) -> tuple[Score, list[dict[str, Any]]]:
    rows, lat, fields_ok, fields, errors = [], [], 0, 0, 0
    for c in cases:
        t = time.perf_counter()
        try:
            ext = extract(c["text"], chains, llm)
            checks = _extraction_checks(ext, c["expect"])
            got = ext.model_dump()
        except Exception as e:
            checks, got, errors = {"call": False}, {"error": f"{type(e).__name__}: {e}"[:200]}, errors + 1
        lat.append(time.perf_counter() - t)
        fields_ok += sum(checks.values())
        fields += len(checks)
        rows.append({"task": "extraction", "id": c["id"], "checks": checks, "got": got})
    return Score(fields_ok, fields, lat, errors), rows


def run_bakeoff(models: dict[str, BaseChatModel], chains: list[Chain], out_root: Path) -> Path:
    router_cases = _jsonl(DATASETS / "router_intents.jsonl")
    extraction_cases = _jsonl(DATASETS / "onboarding_extraction.jsonl")
    writer = RunWriter(
        "model_bakeoff",
        out_root,
        config={"n_router": len(router_cases), "n_extraction": len(extraction_cases)},
        models={f"candidate_{i}": name for i, name in enumerate(models)},
        datasets=[
            DatasetRef("router_intents", synthetic=True, source="hand-written, evals/datasets/synthetic"),
            DatasetRef(
                "onboarding_extraction", synthetic=True, source="hand-written, evals/datasets/synthetic"
            ),
        ],
    )
    table = []
    for name, llm in models.items():
        r, r_rows = score_router(llm, router_cases)
        e, e_rows = score_extraction(llm, extraction_cases, chains)
        for row in r_rows + e_rows:
            writer.add({"model": name, **row})
        table.append((name, r, e))
    lines = [
        "# Model bake-off (SYNTHETIC hand-written cases; for model selection, not a reported result)",
        "",
        "| Model | Router accuracy | Router median s | Extraction field accuracy | Extraction median s "
        "| Errors |",
        "|---|---|---|---|---|---|",
    ]
    for name, r, e in table:
        lines.append(
            f"| {name} | {r.correct}/{r.total} ({r.correct / r.total:.0%}) | {median(r.latencies):.2f} | "
            f"{e.correct}/{e.total} ({e.correct / max(e.total, 1):.0%}) | {median(e.latencies):.2f} | "
            f"{r.errors + e.errors} |"
        )
    lines += [
        "",
        f"Mean router latency across models: {mean(x for _, r, _ in table for x in r.latencies):.2f}s",
    ]
    return writer.write("\n".join(lines) + "\n")
