# Solver verification on a real-price market snapshot (no LLM)

> **Prices are REAL** (`bellevue_2026-12-01T2020Z.json`); **the lists are SYNTHETIC** (invented). Run in `runs/synthetic/`.

Agreement = |solver − verifier| < 0.0001, or both infeasible. Brute force includes travel (solver defaults λ=5, μ=0.67, plus the sweep-grid corners λ∈{0,40} × μ∈{0,12}); MILP is travel-free (μ = 0) at each λ on the grid. Cases share the same 3 lists, so the Wilson CI treats correlated checks as independent: read it as a rough bound only.

| Check | Cases | Agree | Agreement [95% Wilson CI] | Max |diff| | Both infeasible |
|---|---|---|---|---|---|
| brute_force | 45 | 45 | 100.0% [92.1, 100.0] | 4.46e-07 | 5 |
| milp_travel_free | 63 | 63 | 100.0% [94.3, 100.0] | 1.42e-14 | 7 |

## Brute force (with travel) at the solver defaults (λ=5, μ=0.67), per list × max_stops

| List | max_stops | Solver $ | Brute force $ | Agree | Brute-force seconds |
|---|---|---|---|---|---|
| weekly-staples | 1 | 28.2329 | 28.2329 | yes | 0.3 |
| weekly-staples | 2 | 27.2269 | 27.2269 | yes | 0.3 |
| weekly-staples | 3 | 27.2269 | 27.2269 | yes | 1.0 |
| indian-veg-pantry | 1 | infeasible | infeasible | yes | 0.0 |
| indian-veg-pantry | 2 | 31.1085 | 31.1085 | yes | 0.0 |
| indian-veg-pantry | 3 | 31.1085 | 31.1085 | yes | 0.0 |
| family-mixed | 1 | 45.6962 | 45.6962 | yes | 1.2 |
| family-mixed | 2 | 26.9929 | 26.9929 | yes | 1.2 |
| family-mixed | 3 | 26.9929 | 26.9929 | yes | 2.4 |

Disagreements: 0.
