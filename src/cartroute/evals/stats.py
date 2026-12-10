"""Small, dependency-free statistics for experiment reports: bootstrap and Wilson confidence intervals."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence

Stat = Callable[[Sequence[float]], float]


def mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else math.nan


def quantile(xs: Sequence[float], q: float) -> float:
    """Linear-interpolation quantile (numpy's default method)."""
    if not xs:
        return math.nan
    s = sorted(xs)
    pos = (len(s) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def p50(xs: Sequence[float]) -> float:
    return quantile(xs, 0.5)


def p95(xs: Sequence[float]) -> float:
    return quantile(xs, 0.95)


def bootstrap_ci(
    xs: Sequence[float], stat: Stat = mean, n_boot: int = 5000, alpha: float = 0.05, seed: int = 0
) -> tuple[float, float, float]:
    """(point estimate, low, high) by the percentile bootstrap. NaN bounds when there is no data."""
    xs = list(xs)
    if not xs:
        return math.nan, math.nan, math.nan
    rng = random.Random(seed)
    boots = sorted(stat([rng.choice(xs) for _ in xs]) for _ in range(n_boot))
    return stat(xs), quantile(boots, alpha / 2), quantile(boots, 1 - alpha / 2)


def bootstrap_diff_ci(
    a: Sequence[float],
    b: Sequence[float],
    stat: Stat = mean,
    n_boot: int = 5000,
    alpha: float = 0.05,
    seed: int = 0,
    paired: bool = False,
) -> tuple[float, float, float]:
    """CI of stat(a) − stat(b). `paired` resamples index pairs (a[i], b[i]) together."""
    a, b = list(a), list(b)
    if not a or not b:
        return math.nan, math.nan, math.nan
    if paired and len(a) != len(b):
        raise ValueError("paired bootstrap needs equal-length samples")
    rng = random.Random(seed)
    diffs = []
    for _ in range(n_boot):
        if paired:
            idx = [rng.randrange(len(a)) for _ in a]
            diffs.append(stat([a[i] for i in idx]) - stat([b[i] for i in idx]))
        else:
            diffs.append(stat([rng.choice(a) for _ in a]) - stat([rng.choice(b) for _ in b]))
    diffs.sort()
    return stat(a) - stat(b), quantile(diffs, alpha / 2), quantile(diffs, 1 - alpha / 2)


def wilson_ci(k: int, n: int, z: float = 1.959964) -> tuple[float, float, float]:
    """(proportion, low, high) Wilson score interval for k successes in n trials."""
    if n == 0:
        return math.nan, math.nan, math.nan
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return p, max(0.0, centre - half), min(1.0, centre + half)


def fmt_ci(t: tuple[float, float, float], pct: bool = False, digits: int = 2) -> str:
    est, lo, hi = t
    if math.isnan(est):
        return "n/a"
    if pct:
        return f"{est * 100:.{digits}f}% [{lo * 100:.{digits}f}, {hi * 100:.{digits}f}]"
    return f"{est:.{digits}f} [{lo:.{digits}f}, {hi:.{digits}f}]"
