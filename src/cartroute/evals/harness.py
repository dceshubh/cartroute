"""Run folders: every reported number must come from one (AGENTS.md → hard rules).

runs/<UTC timestamp>_<experiment>/
    meta.json       experiment, git sha + dirty flag, config, models, datasets (with synthetic flags)
    results.jsonl   one JSON object per evaluated case
    summary.md      human-readable table generated from results.jsonl
"""

from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FAKE_MODEL_MARKERS = ("fake",)
SYNTHETIC_SUBDIR = "synthetic"  # runs/synthetic/: committed runs on labelled synthetic data (not results)


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for a proportion k/n ((0, 1) when n == 0)."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return max(0.0, centre - half), min(1.0, centre + half)


def _git(args: list[str], cwd: Path) -> str | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


@dataclass
class DatasetRef:
    dataset_id: str
    synthetic: bool
    source: str


@dataclass
class RunWriter:
    experiment: str
    root: Path
    config: dict[str, Any] = field(default_factory=dict)
    models: dict[str, str] = field(default_factory=dict)  # role -> model id; {} for no-LLM experiments
    datasets: list[DatasetRef] = field(default_factory=list)
    repo_dir: Path = Path(".")
    _rows: list[dict[str, Any]] = field(default_factory=list)

    def add(self, row: dict[str, Any]) -> None:
        self._rows.append(row)

    def write(self, summary_md: str) -> Path:
        now = datetime.now(UTC)
        ts = now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond:06d}Z"  # unique even for back-to-back runs
        out = self.root / f"{ts}_{self.experiment}"
        out.mkdir(parents=True, exist_ok=False)
        meta = {
            "experiment": self.experiment,
            "created_at": ts,
            "git_sha": _git(["rev-parse", "HEAD"], self.repo_dir),
            "git_dirty": bool(_git(["status", "--porcelain"], self.repo_dir)),
            "config": self.config,
            "models": self.models,
            "datasets": [d.__dict__ for d in self.datasets],
            "any_synthetic": any(d.synthetic for d in self.datasets),
            "n_results": len(self._rows),
        }
        (out / "meta.json").write_text(json.dumps(meta, indent=2, default=str) + "\n")
        with (out / "results.jsonl").open("w") as f:
            for r in self._rows:
                f.write(json.dumps(r, default=str) + "\n")
        (out / "summary.md").write_text(summary_md)
        return out


def _meta(d: Path) -> dict[str, Any]:
    try:
        return json.loads((d / "meta.json").read_text())
    except (OSError, ValueError):
        return {}


def check_runs(root: Path, allow_synthetic: bool = False) -> list[str]:
    """Return reasons why run folders under `root` are not reportable.

    Not reportable: missing files, a fake model in any role, a missing synthetic flag, or (unless
    `allow_synthetic`) any synthetic dataset. Reported results live in `runs/`; demo runs go to
    `.cartroute/runs/` (git-ignored), so CI can run this strictly.

    `runs/synthetic/` holds committed runs on labelled synthetic data (the injection suite, the demo-world
    λ/μ sweep). They are checked as their own root with synthetic data allowed, but every other rule
    (real model, flags present) still applies, and nothing there may claim to be real data.
    """
    problems: list[str] = []
    if not root.exists():
        return problems
    synth = root / SYNTHETIC_SUBDIR
    if synth.is_dir() and root.name != SYNTHETIC_SUBDIR:
        problems += [f"{SYNTHETIC_SUBDIR}/{p}" for p in check_runs(synth, allow_synthetic=True)]
        problems += [
            f"{SYNTHETIC_SUBDIR}/{d.name}: under runs/synthetic/ but any_synthetic is false"
            for d in sorted(synth.iterdir())
            if _meta(d).get("any_synthetic") is False
        ]
    for d in sorted(p for p in root.iterdir() if p.is_dir() and p != synth):
        meta_path = d / "meta.json"
        if not meta_path.exists() or not (d / "results.jsonl").exists():
            problems.append(f"{d.name}: missing meta.json or results.jsonl")
            continue
        try:
            meta = json.loads(meta_path.read_text())
        except ValueError:
            problems.append(f"{d.name}: meta.json is not valid JSON")
            continue
        for role, model in (meta.get("models") or {}).items():
            if any(m in str(model).lower() for m in FAKE_MODEL_MARKERS):
                problems.append(f"{d.name}: model for '{role}' is a fake model ({model}); not reportable")
        if "any_synthetic" not in meta:
            problems.append(f"{d.name}: meta.json lacks the any_synthetic flag")
        elif meta["any_synthetic"] and not allow_synthetic:
            problems.append(f"{d.name}: uses synthetic data; not reportable")
    return problems
