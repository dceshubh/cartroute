# E2: multi-agent fan-out vs single agent (live web search)

Brands: 10 from snapshot `bellevue_2026-12-01T2020Z` (OpenStreetMap, Bellevue WA, 5 mi). Lists: **SYNTHETIC** (invented); prices fetched live in this run from cited pages (real). Same models, same validation, no cache, per-request timeout 600s.

| Metric | Synthetic? | multi-agent (A) | single agent (B) | A − B [95% CI] |
|---|---|---|---|---|
| coverage, clean (n=9 each) | lists: yes | 48.3% [44.4, 52.5] | 19.7% [16.0, 24.2] | 28.6% [21.8, 34.3] (paired) |
| latency p50 s | lists: yes | 79.6 [74.6, 97.0] | 149.8 [128.9, 175.5] | |
| latency p95 s | lists: yes | 109.1 [82.0, 117.2] | 233.3 [154.1, 271.8] | B − A = 124.2 [48.0, 187.4] |
| usable plans, clean | lists: yes | 100% [70, 100] | 56% [27, 81] | |
| usable plans, 20% faults | lists: yes | 100% [65, 100] | 57% [25, 84] | 43% [14, 86] (paired) |
| coverage, 20% faults | lists: yes | 29.5% [23.2, 34.6] | 22.5% [12.3, 33.8] | |

Price agreement where both arms priced the same (brand, item), clean runs: 131 pairs; median relative difference 0.0% [0.0, 6.5]; within 10%: 65% [56, 73].
Fault injection: 31 of 139 model calls failed (target 20%). Usable plan = exact solver plans ≥ 75% of the list. CIs: bootstrap (means, quantiles, differences), Wilson (proportions).
Excluded for infrastructure errors (network/quota/auth; both arms of the pair dropped): 2 arm runs, 2 pairs.

## Pre-registered rule (PLAN §4)
Adopt orchestrator + sub-agents only if price retrieval is no worse (CI overlaps or better) AND fault recovery or p95 latency improves beyond the 95% CI; otherwise ship the single agent. Retrieval has no ground truth here; validated coverage stands in for it.

- coverage no worse: yes
- fault recovery better beyond CI: yes
- p95 latency better beyond CI: yes

**Decision: adopt the orchestrator + sub-agents (multi-agent).**
