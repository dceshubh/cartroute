"""LLM-as-judge (PLAN P5): is each extracted price faithful to the research notes it came from?

Primary criterion, binary: SUPPORTED if the notes state that price for that product at that store, else
NOT_SUPPORTED. The judge is a different model from the extractor and writes its reasoning before the verdict.

Dataset (`build_dataset`): real (notes, extracted row) pairs from a live market scan, balanced with corrupted
copies (price changed, product swapped) that are labelled `perturbed: true` (synthetic negatives). Two human
labellers label a CSV export; `agreement` reports human–human and judge–human Cohen's κ
with bootstrap 95% CIs. Until human labels exist, only accuracy on the known perturbations is reportable.
"""

from __future__ import annotations

import csv
import json
import random
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

JUDGE_PROMPT = (
    "You check a data-extraction step. Given research notes about a store and one extracted price "
    "row, decide "
    "whether the notes support that exact price for that product at that store. First explain briefly, then "
    "give the verdict. A price for a different size or product is NOT supported. When the row states a "
    "claimed location, judge it against that claim: a price from another store of the chain is supported if "
    "the row says so; a row claiming the target store is NOT supported if the notes give another location."
)


SCOPE_CLAIMS = {
    "store": "the target store itself",
    "city": "another store of this chain in the same city",
    "nearby": "a store of this chain elsewhere in the search area",
    "unknown": "not stated (the page names no store location)",
}


class Verdict(BaseModel):
    reasoning: str = Field(description="One or two sentences, written BEFORE deciding")
    verdict: Literal["SUPPORTED", "NOT_SUPPORTED"]


def perturb(row: dict[str, Any], rnd: random.Random) -> dict[str, Any]:
    if rnd.random() < 0.5:
        factor = rnd.choice([0.6, 0.75, 1.3, 1.5])
        return {**row, "price": round(row["price"] * factor + 0.01, 2), "perturbation": f"price x{factor}"}
    return {
        **row,
        "product_name": f"{row['product_name']} (family size, 3-pack)",
        "perturbation": "product swapped",
    }


def build_dataset(scans: Sequence[dict[str, Any]], n: int = 50, seed: int = 0) -> list[dict[str, Any]]:
    """Half real extracted rows, half perturbed copies of real rows (synthetic negatives), shuffled."""
    rnd = random.Random(seed)
    real = [
        {"brand": s["brand_key"], "notes": s["notes"], "row": r, "perturbed": False}
        for s in scans
        if s.get("notes")
        for r in s["prices"]
        if r.get("source_kind") != "receipt"
    ]
    rnd.shuffle(real)
    half = min(n // 2, len(real))
    items = real[:half] + [
        {**x, "row": perturb(x["row"], rnd), "perturbed": True} for x in real[half : 2 * half]
    ]
    rnd.shuffle(items)
    return [{"id": f"j{i:03d}", **x} for i, x in enumerate(items)]


def judge(llm: BaseChatModel, item: dict[str, Any]) -> Verdict:
    r = item["row"]
    claim = (
        f"Store: {item['brand']}\nItem: {r['item']}\nProduct: {r['product_name']}\n"
        f"Price: ${r['price']} ({r['per']})"
    )
    if r.get("location_scope"):  # rows since Dec 8 say which store location the price is for
        claim += f"\nClaimed location: {SCOPE_CLAIMS[r['location_scope']]}"
        claim += f" ({r['location']})" if r.get("location") else ""
    raw = llm.with_structured_output(Verdict).invoke(
        [
            SystemMessage(JUDGE_PROMPT),
            HumanMessage(f"Research notes:\n{item['notes']}\n\nExtracted row:\n{claim}"),
        ]
    )
    return raw if isinstance(raw, Verdict) else Verdict.model_validate(raw)


def export_for_labelling(items: Sequence[dict[str, Any]], path: Path) -> None:
    """CSV for human labellers: fill `label_owner` / `label_second` with SUPPORTED or NOT_SUPPORTED."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "store", "item", "product", "price", "notes", "label_owner", "label_second"])
        for x in items:
            r = x["row"]
            w.writerow(
                [x["id"], x["brand"], r["item"], r["product_name"], r["price"], x["notes"][:3000], "", ""]
            )


def cohen_kappa(a: Sequence[str], b: Sequence[str]) -> float:
    n = len(a)
    if n == 0:
        return float("nan")
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    labels = set(a) | set(b)
    pe = sum((a.count(c) / n) * (b.count(c) / n) for c in labels)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def kappa_ci(a: Sequence[str], b: Sequence[str], n: int = 2000, seed: int = 0) -> tuple[float, float, float]:
    rnd = random.Random(seed)
    idx = list(range(len(a)))
    ks = []
    for _ in range(n):
        s = [rnd.choice(idx) for _ in idx]
        k = cohen_kappa([a[i] for i in s], [b[i] for i in s])
        if k == k:  # skip NaN resamples
            ks.append(k)
    if not ks:  # no data, or every resample undefined: no interval
        return cohen_kappa(a, b), float("nan"), float("nan")
    ks.sort()
    return cohen_kappa(a, b), ks[int(0.025 * len(ks))], ks[max(0, int(0.975 * len(ks)) - 1)]


def load_labels(path: Path) -> dict[str, dict[str, str]]:
    with path.open() as f:
        return {r["id"]: r for r in csv.DictReader(f)}


def agreement(judged: dict[str, str], labels: dict[str, dict[str, str]]) -> dict[str, Any]:
    """κ with 95% CIs: labeller 1 vs labeller 2, judge vs each human, on items both humans labelled.

    When the CSV has a `label_agent` column (a coding agent's labels), `judge_agent` adds judge-vs-agent
    accuracy and κ on every item the agent labelled. That labeller is an AI, not a human: it is reported
    separately and never counts as a human label.
    """
    ids = [i for i, r in labels.items() if r.get("label_owner") and r.get("label_second") and i in judged]
    own = [labels[i]["label_owner"].strip().upper() for i in ids]
    sec = [labels[i]["label_second"].strip().upper() for i in ids]
    jud = [judged[i] for i in ids]
    out: dict[str, Any] = (
        {
            "n": len(ids),
            "human_human": kappa_ci(own, sec),
            "judge_owner": kappa_ci(jud, own),
            "judge_second": kappa_ci(jud, sec),
        }
        if ids
        else {"n": 0, "note": "no items carry both human labels yet"}
    )
    aids = [i for i, r in labels.items() if (r.get("label_agent") or "").strip() and i in judged]
    if aids:
        agent = [labels[i]["label_agent"].strip().upper() for i in aids]
        jud_a = [judged[i] for i in aids]
        out["judge_agent"] = {
            "labeller": "AI labeller (coding agent), not human",
            "n": len(aids),
            "accuracy": sum(x == y for x, y in zip(jud_a, agent, strict=True)) / len(aids),
            "kappa": kappa_ci(jud_a, agent),
        }
    return out


def dump(items: Sequence[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) for x in items) + "\n")


JUDGE_LIST = ["milk", "eggs", "bread", "rice", "onions", "tomatoes", "bananas", "paneer"]  # synthetic list


def run_judge_eval(
    market: Any, judge_llm: BaseChatModel, out_root: Path, labels_dir: Path, models: dict[str, str]
) -> Path:
    """Live: fresh scan (no cache, so notes exist) → balanced set → judge → run folder + labelling CSV."""
    from cartroute.evals.harness import DatasetRef, RunWriter

    view = market(JUDGE_LIST)
    items = build_dataset(view.scans, n=50)
    run = RunWriter(
        "judge_price_faithfulness",
        out_root,
        config={"list": JUDGE_LIST, "n": len(items)},
        models=models,
        datasets=[
            DatasetRef("live_scan_rows", synthetic=False, source="live market scan (real notes and rows)"),
            DatasetRef(
                "perturbed_negatives", synthetic=True, source="copies of real rows with a corrupted field"
            ),
        ],
    )
    verdicts: dict[str, str] = {}
    for x in items:
        v = judge(judge_llm, x)
        verdicts[x["id"]] = v.verdict
        run.add(
            {
                "id": x["id"],
                "perturbed": x["perturbed"],
                "verdict": v.verdict,
                "reasoning": v.reasoning,
                "row": x["row"],
                "brand": x["brand"],
            }
        )
    neg = [x for x in items if x["perturbed"]]
    pos = [x for x in items if not x["perturbed"]]
    caught = sum(verdicts[x["id"]] == "NOT_SUPPORTED" for x in neg)
    supported = sum(verdicts[x["id"]] == "SUPPORTED" for x in pos)
    dump(items, labels_dir / "judge_items.jsonl")
    export_for_labelling(items, labels_dir / "judge_labelling.csv")
    summary = "\n".join(
        [
            "# Judge: price faithfulness (binary)",
            "",
            f"Items: {len(items)} ({len(pos)} real extracted rows, {len(neg)} perturbed copies).",
            f"- Perturbed rows the judge rejected: {caught}/{len(neg)}",
            f"- Real rows the judge accepted: {supported}/{len(pos)}"
            " (true labels AI-drafted; human agreement not measured)",
            "",
            "Human labels: fill data/labels/judge_labelling.csv (two independent labellers), then run "
            "`cartroute judge-kappa` for human–human and judge–human κ with 95% CIs.",
        ]
    )
    return run.write(summary + "\n")
