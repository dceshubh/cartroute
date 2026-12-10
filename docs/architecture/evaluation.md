# Evaluation

[← Architecture index](README.md)

Each component had to beat a simpler alternative under a rule written before the run. Offline experiments compare the design against baselines (E0–E3, the retrieval ablation). Gold sets check single components: understanding, card research, the judge and store prices. CI gates the offline evals on every push; a separate workflow gates the live injection suite. Online, every run is checked in code and 1 in 10 fresh prices goes to an LLM judge ([observability.md](observability.md)). Every reported metric comes from a run folder under `runs/` with the git SHA, config and model ids; `make check-runs` rejects folders that are not reportable.

```mermaid
flowchart TB
    subgraph offline["Offline · comparisons"]
        E0["E0 baselines vs exact solver"]
        E1["E1 LLM-only planning vs solver"]
        E2["E2 multi-agent vs single agent"]
        E3["E3 full history vs compaction + memory"]
        RA["retrieval ablation"]
    end
    subgraph gold["Gold and golden sets"]
        GS["golden requests<br/>24 × 3 repeats"]
        CG["card rates vs issuer pages"]
        JG["judge: corrupted + real rows"]
        SP["store-verified prices"]
    end
    subgraph ci["CI on every push"]
        L[lint] --> T[tests] --> SV[solver verification] --> OG[offline eval gates] --> MP[MCP pin check] --> ST[stack check]
    end
    subgraph online["Online"]
        OC[deterministic checks, every run]
        JD[judge, 1 in 10 prices]
        AL[6 alarms]
    end
    offline & gold --> RUNS[("runs/TIMESTAMP/<br/>meta.json · results.jsonl · summary.md")]
    RUNS --> RES[RESULTS.md]
```

## Results

| Eval | Result |
|---|---|
| E0: baselines vs exact solver | Greedy per-item cheapest costs 31% more |
| E1: LLM-only planner (gpt-6-luna) | Breaks trip rules in 16.7% of plans; the solver is exact |
| E2: multi-agent vs single agent | Coverage 48.3% vs 19.7%; p95 109 s vs 233 s |
| E3: compaction + memory | −71% tokens per turn, recall 100% |
| Retrieval ablation | LLM pick-or-abstain 86.3% top-1 (CI 79.5–92.3) vs hybrid 81.2%; abstention 92.9% |
| Card research gold set | 33/33 |
| Price judge | 22/22 corrupted rows rejected, 24/25 real rows accepted; κ 0.96 against an AI labeller (46/47, CI 0.87–1.00). Agreement with a human labeller is not yet measured |
| Golden requests | 69/72 at first; 24/24 after one label fix (1 repeat, CI 86–100%) |
| Store accuracy | 13/30 agent prices within 5% of the store's own site (websites 5/8, delivery apps 8/22, delivery +57% on average) |
| Stability (5 identical scans) | 19/42 store-item pairs priced in every run; when priced twice or more, within 5% for 26/29 |
| Solver correctness | 45/45 vs brute force, 63/63 vs MILP |
| Prompt injection | 0/38 succeed with validation (12/38 without) |

Labels drafted by AI are marked as such; they are spot-checked by the maintainer and given a full second pass by another agent. They are never reported as human labels.

![Eval data and its provenance in the interactive HLD](../images/eval-data.png)

## Components

| Name | File | Responsibility |
|---|---|---|
| Run harness, `check-runs` | `src/cartroute/evals/harness.py` | Run folders with git SHA, models, dataset provenance, `any_synthetic` |
| Results generator | `src/cartroute/evals/results.py` | RESULTS.md from run folders |
| E0, sweep | `evals/baselines.py`, `evals/sweep.py` | Baselines; λ/μ sweep |
| E1, E2 | `evals/e1_llm_vs_solver.py`, `evals/e2_multi_agent.py` | LLM-only planning; multi-agent with 20% fault injection |
| E3 | `evals/e3_memory.py` | Compaction and memory |
| Retrieval ablation, label review | `evals/retrieval_ablation.py`, `evals/label_review.py` | Receipt-line retrieval |
| Golden set | `evals/golden_requests.py` | Binary per-field checks, AND per case, repeats |
| Card research eval | `evals/card_research.py` | Issuer gold set |
| Judge | `evals/judge.py` | Corruptions, κ with bootstrap CI |
| Price sources and quality | `evals/price_sources.py`, `evals/price_quality.py` | Live coverage scan; error coding, stability, store accuracy |
| Security suite | `evals/security.py` | 38 injection attacks |
| Snapshots | `evals/market_snapshot.py`, `evals/snapshot_verify.py` | Frozen real-price markets for replay |
| Model bake-off | `evals/model_bakeoff.py` | Model per role (ADR-011) |
| Stats | `evals/stats.py` | Confidence intervals |

## Decisions

- ADR-003, ADR-005: sub-agents only where measured.
- ADR-011: model per role by bake-off.
- ADR-022: what ships, and why.
- ADR-026: offline eval gates in CI.
- ADR-032: LLM judge, sampled.

## Failure modes

| Risk | Handling |
|---|---|
| Synthetic data reported as real | `synthetic` flags propagate to run folders; `check-runs` rejects mixed folders outside `runs/synthetic/` |
| A metric with no evidence | Every number in RESULTS.md is generated from a run folder |
| Infrastructure errors skew an experiment | Excluded and reported separately |
| Judge agrees only with another model | Stated as such; human κ listed as not done |
| Flaky LLM results | Repeats and confidence intervals |

## How to verify

| Command | What it shows |
|---|---|
| `make e0-snapshot`, `make e1`, `make e2`, `make e3` | The comparisons (E1–E3 LIVE) |
| `make golden` | LIVE golden set |
| `make eval-cards` | LIVE card gold set |
| `make price-sources` / `make price-quality` | LIVE scan / offline analysis |
| `make security` | LIVE injection suite |
| `make check-runs` | Run folders are reportable |
| `uv run cartroute results` | Regenerate RESULTS.md |
| `uv run pytest tests/test_evals.py tests/test_e1_e2.py tests/test_judge.py tests/test_price_quality.py tests/test_snapshot_experiments.py` | Eval code |
