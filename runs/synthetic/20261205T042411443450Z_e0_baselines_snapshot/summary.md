# E0 on a real-price market snapshot — baselines vs the exact solver (no LLM)

> **Prices are REAL** (`bellevue_2026-12-01T2020Z.json`, captured 2026-12-01T20:20:40.900372+00:00, cited URLs). **The shopping lists are SYNTHETIC** (invented, hand-written), so this run lives in `runs/synthetic/`. Stores: nearest store of each brand. Cards: 4 real cards (issuer rates).

Cost formula (E1's `score_plan`): net basket $ after perks and the best accepted card + λ·stops + μ·round-trip miles, with λ = $5.0/stop and μ = $0.67/mi (the solver defaults).

Cell = stops / round-trip miles / net basket $ / **objective $**.

| List | Priced items | Optimal (k=3) | Optimal (k=2) | Best single store | Nearest store | Greedy per-item cheapest |
|---|---|---|---|---|---|---|
| weekly-staples | 8/8 | 2 / 3.2 / $15.11 / **27.23** (Target, QFC) | 2 / 3.2 / $15.11 / **27.23** | 1 / 1.6 / $22.17 / **28.23** | 1 / 0.5 / $37.65 / **43.01** (Safeway) | 4 / 3.3 / $14.65 / **36.85** ⚠ too_many_stops:4>3 |
| indian-veg-pantry | 7/8 | 2 / 2.3 / $19.56 / **31.11** (Safeway, Trader Joe's) | 2 / 2.3 / $19.56 / **31.11** | infeasible | infeasible, stocks 4 items (Safeway) | 5 / 3.3 / $16.78 / **43.99** ⚠ too_many_stops:5>3 |
| family-mixed | 8/8 | 2 / 2.2 / $15.49 / **26.99** (Safeway, Target) | 2 / 2.2 / $15.49 / **26.99** | 1 / 0.7 / $40.21 / **45.70** | infeasible, stocks 7 items (Safeway) | 3 / 2.3 / $15.03 / **31.54** |

## Objective gap of each baseline over the optimal plan (k=3)

Mean over lists with a feasible baseline; 95% percentile-bootstrap CI over lists. With n ≤ 3 lists the CI only shows the spread of 3 numbers: descriptive, not inferential.

| Baseline | n feasible / lists | Gap per list $ | Mean gap $ [95% CI] | Mean gap % of optimal |
|---|---|---|---|---|
| optimal_k2 | 3/3 | 0.00, 0.00, 0.00 | 0.00 [0.00, 0.00] | 0.0% |
| single_cheapest | 2/3 | 1.01, 18.70 | 9.85 [1.01, 18.70] | 36.5% |
| nearest_store | 1/3 | 15.78 | 15.78 [15.78, 15.78] | 58.0% |
| greedy_cheapest | 3/3 | 9.63, 12.88, 4.55 | 9.02 [4.55, 12.88] | 31.2% |

Greedy per-item cheapest breaks the 3-stop limit on: weekly-staples, indian-veg-pantry (costed anyway, with all its stops and miles).

Deterministic: re-running on the same commit and snapshot gives identical numbers.
