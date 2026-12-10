"""Human review of the AI-drafted receipt-line labels via a spreadsheet round trip.

    cartroute review-labels export --out labels_review.csv     # open in Numbers / Excel / Sheets
    (`ok` = y confirms the draft; or put the right item id in `correct_to`; leave both blank to skip)
    cartroute review-labels import labels_review.csv --reviewer <your-name>

Import rewrites evals/datasets/real/receipt_line_labels.jsonl: reviewed rows get `labelled_by: <reviewer>`,
`reviewed_at`, `needs_human_review: false`, and keep the AI draft in `draft_gold` when corrected. Rows the
reviewer skipped keep their AI-draft provenance
(`claude-draft`). Corrections must be a vocabulary id or "unknown".
"""

from __future__ import annotations

import csv
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cartroute.agents.retrieval import VOCAB, load_vocab
from cartroute.evals.retrieval_ablation import LABELS, UNKNOWN, load_labels

COLUMNS = ["line_id", "raw_text", "draft_gold", "draft_name", "also_acceptable", "confidence", "note", "ok",
           "correct_to", "also_acceptable_new"]  # fmt: skip


def export_csv(
    out: Path, labels_path: Path = LABELS, vocab_path: Path = VOCAB, only_pending: bool = True
) -> int:
    names = {v.item_id: v.name for v in load_vocab(vocab_path)}
    rows = [r for r in load_labels(labels_path) if r.get("needs_human_review") or not only_pending]
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow(
                {
                    "line_id": r["line_id"],
                    "raw_text": r["raw_text"],
                    "draft_gold": r["gold"],
                    "draft_name": names.get(r["gold"], r["gold"]),
                    "also_acceptable": ";".join(r.get("also_acceptable", [])),
                    "confidence": r.get("confidence", ""),
                    "note": r.get("note", ""),
                    "ok": "",
                    "correct_to": "",
                    "also_acceptable_new": "",
                }
            )
    # a second sheet-friendly file with the valid ids, so corrections can be copied from it
    (out.with_name(out.stem + "_vocab.csv")).write_text(
        "item_id,name\n" + "".join(f"{k},{v}\n" for k, v in names.items()) + f"{UNKNOWN},(cannot tell)\n"
    )
    return len(rows)


def import_csv(
    src: Path,
    reviewer: str,
    labels_path: Path = LABELS,
    vocab_path: Path = VOCAB,
    now: datetime | None = None,
) -> dict[str, int]:
    if not reviewer.strip() or reviewer.strip().lower().startswith("claude"):
        raise ValueError("--reviewer must name the human reviewer")
    valid = {v.item_id for v in load_vocab(vocab_path)} | {UNKNOWN}
    labels = load_labels(labels_path)
    by_id = {r["line_id"]: r for r in labels}
    stamp = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    counts = {"confirmed": 0, "corrected": 0, "skipped": 0}
    with src.open(newline="") as f:
        for i, row in enumerate(csv.DictReader(f), start=2):
            lab = by_id.get(row.get("line_id", ""))
            if lab is None:
                raise ValueError(f"{src}:{i}: unknown line_id {row.get('line_id')!r}")
            fix = (row.get("correct_to") or "").strip()
            ok = (row.get("ok") or "").strip().lower() in {"y", "yes", "1", "true", "x"}
            alts_raw = (row.get("also_acceptable_new") or "").strip()
            alts = [a.strip() for a in alts_raw.split(";") if a.strip()]
            for x in [fix, *alts]:
                if x and x not in valid:
                    raise ValueError(f"{src}:{i}: {x!r} is not a vocabulary id (see the _vocab.csv file)")
            if not fix and not ok:
                counts["skipped"] += 1
                continue
            if fix and fix != lab["gold"]:
                lab["draft_gold"] = lab["gold"]
                lab["gold"] = fix
                counts["corrected"] += 1
            else:
                counts["confirmed"] += 1
            if alts_raw:
                lab["also_acceptable"] = [a for a in alts if a != lab["gold"]]
            lab["labelled_by"] = reviewer.strip()
            lab["reviewed_at"] = stamp
            lab["needs_human_review"] = False
    labels_path.write_text("".join(json.dumps(r) + "\n" for r in labels))
    return counts


def review_status(labels: list[dict[str, Any]]) -> dict[str, int]:
    pending = sum(bool(r.get("needs_human_review")) for r in labels)
    return {"total": len(labels), "pending": pending, "reviewed": len(labels) - pending}
