"""Retrieval ablation: which receipt-line → canonical-item retriever should CartRoute use?

Data: every line of the 13 real, redacted receipts, with gold labels drafted by an AI coding agent,
spot-checked by a maintainer and fully re-checked by a second agent. Lines still flagged
`needs_human_review: true` have not had a full human review.

Metrics per arm, over lines whose gold is a vocabulary item ("unknown" gold is used only for abstention):
    top-1      the arm's first answer is the gold item (or an also-acceptable one); abstaining counts as wrong
    recall@5   an acceptable item is in the first 5
    MRR        1 / rank of the first acceptable item (0 if absent)
    latency    wall-clock ms per line, end to end (embedding call, LLM call)
All with 95% bootstrap CIs over lines. LLM arms also get abstention quality.

Pre-registered rule (docs/PLAN.md §4): choose the simplest arm within 2 points of the best top-1.
"""

from __future__ import annotations

import json
import random
import statistics
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cartroute.agents.retrieval import (
    VOCAB,
    BM25Retriever,
    EmbeddingCache,
    EmbeddingRetriever,
    EmbedFn,
    ExactAliasRetriever,
    HistoryPriorRetriever,
    HybridRetriever,
    LLMRerankRetriever,
    Ranking,
    Retriever,
    load_vocab,
)
from cartroute.evals.harness import DatasetRef, RunWriter

LABELS = Path(__file__).resolve().parents[3] / "evals" / "datasets" / "real" / "receipt_line_labels.jsonl"
UNKNOWN = "unknown"
# Simplest first: the order the decision rule uses (docs/PLAN.md P2 task 4 lists the arms in this order).
ARM_ORDER = ["exact", "bm25", "embed", "hybrid", "history", "llm", "history_llm"]
ARM_DESC = {
    "exact": "exact / alias phrase match",
    "bm25": "BM25, words + char 3-grams",
    "embed": "embeddings (cosine)",
    "hybrid": "RRF(bm25, embed)",
    "history": "hybrid + history prior",
    "llm": "hybrid → LLM pick-or-abstain",
    "history_llm": "history → LLM pick-or-abstain",
}
PROVISIONAL = (
    "**Labels are AI-drafted (an AI coding agent), spot-checked by a maintainer and fully re-checked by a "
    "second agent; they are not a full human review.**"
)


def load_labels(path: Path = LABELS) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def acceptable(row: dict[str, Any]) -> set[str]:
    return {row["gold"], *row.get("also_acceptable", [])} - {UNKNOWN}


def score_line(row: dict[str, Any], r: Ranking) -> dict[str, Any]:
    ok = acceptable(row)
    rank = next((i for i, x in enumerate(r.items, start=1) if x in ok), None)
    return {
        "top1": r.top1 is not None and r.top1 in ok,
        "recall5": rank is not None and rank <= 5,
        "rr": 1.0 / rank if rank else 0.0,
        "rank": rank,
    }


def bootstrap_ci(
    values: Sequence[float],
    stat: Callable[[Sequence[float]], float] = statistics.fmean,
    n: int = 2000,
    seed: int = 0,
) -> tuple[float, float, float]:
    """(point, low, high): percentile bootstrap 95% CI, resampling lines with replacement."""
    if not values:
        return (float("nan"),) * 3
    rng = random.Random(seed)
    k = len(values)
    boots = sorted(stat([values[rng.randrange(k)] for _ in range(k)]) for _ in range(n))
    return stat(values), boots[int(0.025 * n)], boots[int(0.975 * n) - 1]


def p95(values: Sequence[float]) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))]


def abstention_quality(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """An abstention is correct when the gold is unknown or no acceptable item was among the candidates."""
    should = [r for r in rows if r["should_abstain"]]
    did = [r for r in rows if r["abstained"]]
    answered = [r for r in rows if not r["abstained"] and r["gold"] != UNKNOWN]
    return {
        "lines": len(rows),
        "abstained": len(did),
        "should_abstain": len(should),
        "abstain_precision": (sum(r["should_abstain"] for r in did) / len(did)) if did else None,
        "abstain_recall": (sum(r["abstained"] for r in should) / len(should)) if should else None,
        "answered_accuracy": (sum(r["top1"] for r in answered) / len(answered)) if answered else None,
        "wrong_picks": sum(not r["abstained"] and not r["top1"] for r in rows),
        "invalid_picks": sum(bool(r.get("invalid_pick")) for r in rows),
    }


def summarise(rows: list[dict[str, Any]], arms: Sequence[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for arm in arms:
        mine = [r for r in rows if r["arm"] == arm]
        known = [r for r in mine if r["gold"] != UNKNOWN]
        lat = [r["latency_ms"] for r in mine]
        s = {
            "n": len(known),
            "top1": bootstrap_ci([float(r["top1"]) for r in known]),
            "recall5": bootstrap_ci([float(r["recall5"]) for r in known]),
            "mrr": bootstrap_ci([r["rr"] for r in known]),
            "latency_mean_ms": bootstrap_ci(lat),
            "latency_p95_ms": p95(lat) if lat else None,
            "embed_tokens": sum(r.get("embed_tokens") or 0 for r in mine),
            "llm_input_tokens": sum(r.get("llm_input_tokens") or 0 for r in mine),
            "llm_output_tokens": sum(r.get("llm_output_tokens") or 0 for r in mine),
        }
        if any("abstained" in r for r in mine) and arm.endswith("llm"):
            s["abstention"] = abstention_quality(mine)
        out[arm] = s
    return out


def choose_arm(
    stats: dict[str, dict[str, Any]], order: Sequence[str] = ARM_ORDER, margin: float = 0.02
) -> str:
    """docs/PLAN.md §4: the simplest arm whose top-1 is within `margin` (2 points) of the best top-1."""
    present = [a for a in order if a in stats]
    best = max(stats[a]["top1"][0] for a in present)
    return next(a for a in present if stats[a]["top1"][0] >= best - margin - 1e-9)


@dataclass
class Arms:
    retrievers: dict[str, Retriever]
    history: list[HistoryPriorRetriever]  # retrievers whose history must be fed chronologically


def build_arms(
    vocab_path: Path,
    embed: EmbedFn | None,
    embed_model: str,
    llm: Any | None,
    cache_path: Path | None,
    top_k: int = 10,
) -> Arms:
    vocab = load_vocab(vocab_path)
    bm25 = BM25Retriever(vocab)
    r: dict[str, Retriever] = {"exact": ExactAliasRetriever(vocab), "bm25": bm25}
    hist: list[HistoryPriorRetriever] = []
    if embed is not None:
        # queries are embedded fresh (and then cached) so the latency column is a real API round trip
        emb = EmbeddingRetriever(vocab, embed, embed_model, EmbeddingCache(cache_path), cache_queries=False)
        hybrid = HybridRetriever([bm25, emb])
        history = HistoryPriorRetriever(hybrid)
        hist.append(history)
        r |= {"embed": emb, "hybrid": hybrid, "history": history}
        if llm is not None:
            r["llm"] = LLMRerankRetriever(hybrid, vocab, llm, top_k, name="llm")
            r["history_llm"] = LLMRerankRetriever(history, vocab, llm, top_k, name="history_llm")
    return Arms(r, hist)


def evaluate(labels: list[dict[str, Any]], arms: Arms, top_k: int = 10) -> list[dict[str, Any]]:
    """Run every arm on every line, receipt by receipt in purchase order.

    After a receipt is done its (AI-drafted gold) mappings are added to the history prior, standing in for the
    mappings the shopper confirms after each upload. A receipt never sees its own labels.
    """
    rows: list[dict[str, Any]] = []
    receipts: dict[str, list[dict[str, Any]]] = {}
    for lab in labels:
        receipts.setdefault(lab["receipt_id"], []).append(lab)
    for rid in sorted(receipts, key=lambda k: (receipts[k][0]["purchased_at"], k)):
        print(f"  {rid}: {len(receipts[rid])} lines", file=sys.stderr, flush=True)
        for lab in receipts[rid]:
            for arm, ret in arms.retrievers.items():
                t = time.perf_counter()
                r = ret.rank(lab["raw_text"])
                ms = (time.perf_counter() - t) * 1000
                row = {
                    "kind": "line",
                    "arm": arm,
                    "line_id": lab["line_id"],
                    "raw_text": lab["raw_text"],
                    "gold": lab["gold"],
                    "also_acceptable": lab.get("also_acceptable", []),
                    "label_confidence": lab.get("confidence"),
                    "top5": r.items[:5],
                    "latency_ms": round(ms, 2),
                    **score_line(lab, r),
                    **{k: v for k, v in r.info.items() if k != "candidates"},
                }
                if isinstance(ret, LLMRerankRetriever):
                    cands = r.info.get("candidates", [])
                    row["abstained"] = r.abstained
                    row["should_abstain"] = lab["gold"] == UNKNOWN or not (acceptable(lab) & set(cands))
                    row["invalid_pick"] = r.info.get("invalid_pick", False)
                rows.append(row)
        for lab in receipts[rid]:
            if lab["gold"] != UNKNOWN:
                for h in arms.history:
                    h.remember(lab["raw_text"], lab["gold"])
    return rows


def _pct(ci: tuple[float, float, float]) -> str:
    p, lo, hi = ci
    return f"{100 * p:.1f} [{100 * lo:.1f}, {100 * hi:.1f}]"


def summary_md(
    stats: dict[str, dict[str, Any]], chosen: str, labels: list[dict[str, Any]], cfg: dict[str, Any]
) -> str:
    n_unknown = sum(lab["gold"] == UNKNOWN for lab in labels)
    lines = [
        "# Retrieval ablation: receipt line → canonical item",
        "",
        PROVISIONAL,
        "",
        f"{len(labels)} lines from {len({lab['receipt_id'] for lab in labels})} real redacted receipts; "
        f"{len(labels) - n_unknown} with a vocabulary target (scored), {n_unknown} labelled unknown "
        f"(abstention only). Vocabulary: {cfg['vocab_size']} items. Repeated purchases count once per line. "
        "95% bootstrap CIs over lines (2000 resamples).",
        "",
        "| Arm | What | top-1 % | recall@5 % | MRR | mean latency ms | p95 ms |",
        "|---|---|---|---|---|---|---|",
    ]
    for arm in [a for a in ARM_ORDER if a in stats]:
        s = stats[arm]
        m = s["mrr"]
        lat = s["latency_mean_ms"]
        lines.append(
            f"| {arm}{' **(chosen)**' if arm == chosen else ''} | {ARM_DESC[arm]} | {_pct(s['top1'])} | "
            f"{_pct(s['recall5'])} | {m[0]:.3f} [{m[1]:.3f}, {m[2]:.3f}] | "
            f"{lat[0]:.1f} [{lat[1]:.1f}, {lat[2]:.1f}] | {s['latency_p95_ms']:.1f} |"
        )
    best = max(stats[a]["top1"][0] for a in stats)
    lines += [
        "",
        f"**Decision (pre-registered, docs/PLAN.md §4): simplest arm within 2 points of the best top-1 "
        f"({100 * best:.1f}%) → `{chosen}`.** Arm order, simplest first: "
        + " → ".join(a for a in ARM_ORDER if a in stats)
        + ".",
    ]
    ab = {a: s["abstention"] for a, s in stats.items() if "abstention" in s}
    if ab:
        lines += [
            "",
            "## Abstention (LLM arms)",
            "",
            "Abstaining is correct when the gold is unknown or no acceptable item is among the top-"
            f"{cfg['top_k']} candidates.",
            "",
            "| Arm | abstained | should abstain | precision | recall | accuracy if answered | wrong picks |",
            "|---|---|---|---|---|---|---|",
        ]

        def f(x: float | None) -> str:
            return "—" if x is None else f"{100 * x:.1f}%"

        for a, q in ab.items():
            lines.append(
                f"| {a} | {q['abstained']}/{q['lines']} | {q['should_abstain']} | "
                f"{f(q['abstain_precision'])} | {f(q['abstain_recall'])} | {f(q['answered_accuracy'])} | "
                f"{q['wrong_picks']} |"
            )
    lines += [
        "",
        "## Cost",
        "",
        "| Arm | embedding tokens | LLM input tokens | LLM output tokens |",
        "|---|---|---|---|",
    ]
    for arm in [a for a in ARM_ORDER if a in stats]:
        s = stats[arm]
        lines.append(f"| {arm} | {s['embed_tokens']} | {s['llm_input_tokens']} | {s['llm_output_tokens']} |")
    lines += [
        "",
        "Token counts are from the API responses (vocabulary embeddings excluded when served from the disk "
        "cache). Embedding tokens on composite arms repeat the embed arm's call. Dollar cost is not computed "
        "here.",
        "",
        f"Models: embeddings `{cfg.get('embed_model')}`, reranker `{cfg.get('rerank_model')}`. "
        "History prior: mappings from receipts dated strictly earlier (AI-drafted gold standing in for the "
        "shopper's confirmed mappings).",
    ]
    return "\n".join(lines) + "\n"


def run_ablation(
    out_root: Path,
    embed: EmbedFn | None,
    embed_model: str | None,
    llm: Any | None,
    rerank_model: str | None,
    cache_path: Path | None = None,
    labels_path: Path = LABELS,
    vocab_path: Path = VOCAB,
    top_k: int = 10,
) -> Path:
    labels = load_labels(labels_path)
    arms = build_arms(vocab_path, embed, embed_model or "", llm, cache_path, top_k)
    rows = evaluate(labels, arms, top_k)
    emb = arms.retrievers.get("embed")
    if isinstance(emb, EmbeddingRetriever):
        emb.cache.save()
    names = list(arms.retrievers)
    stats = summarise(rows, names)
    chosen = choose_arm(stats)
    n_review = sum(bool(lab.get("needs_human_review")) for lab in labels)
    cfg = {
        "arms": names,
        "top_k": top_k,
        "rrf_k": 60,
        "bm25": {"k1": 1.2, "b": 0.75, "char_ngram": 3},
        "bootstrap": {"resamples": 2000, "seed": 0},
        "decision_rule": "simplest arm within 2 points of the best top-1 (docs/PLAN.md §4)",
        "vocab_size": len(load_vocab(vocab_path)),
        "embed_model": embed_model,
        "rerank_model": rerank_model,
        "labels_ai_drafted": n_review > 0,
        "labels_needing_human_review": n_review,
        "labels_note": (
            "gold labels AI-drafted; maintainer spot-check + full pass by a second agent; "
            "not a full human review"
        ),
    }
    models = {k: v for k, v in {"embedding": embed_model, "reranker": rerank_model}.items() if v}
    run = RunWriter(
        "retrieval_ablation",
        out_root,
        config=cfg,
        models=models,
        datasets=[
            DatasetRef(
                "receipt_line_labels (AI-drafted, agent-verified, maintainer spot-checked)",
                False,
                _rel(labels_path),
            ),
            DatasetRef("canonical_items_2026-12-01", False, _rel(vocab_path)),
        ],
    )
    for r in rows:
        run.add(r)
    run.add({"kind": "summary", "chosen": chosen, "stats": stats})
    return run.write(summary_md(stats, chosen, labels, cfg))


def _rel(path: Path) -> str:
    """Repo-relative path for run metadata (never the local absolute path)."""
    try:
        return str(Path(path).resolve().relative_to(Path(__file__).resolve().parents[3]))
    except ValueError:
        return Path(path).name
