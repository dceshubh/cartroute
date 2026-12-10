# Solver and rules engine

[← Architecture index](README.md)

The solver decides where to buy each item, which card to pay with at each stop, and the order of stops. It is plain Python with no LLM: prices, totals, savings and card choice all come from here, and the planner's reply quotes them. It enumerates every store subset up to `max_stops`, so the answer is exact, and two independent verifiers check it.

## Objective

For eligible stores S′ (within the radius, not banned, chain allowed, membership held):

- c(i, s): cheapest way to buy item i at store s, an unbounded min-cost pack covering over every acceptable product and pack size (shelf, valid promo, or member price).
- g(i, s) = c(i, s) · (1 − d(s)) · (1 − r(s)), where d(s) is the best perk (for example an employer discount) and r(s) the reward rate of the best card the store accepts.
- Minimise over T ⊆ S′, |T| ≤ k, required ⊆ T:
  Σᵢ min(minₛ∈T g(i, s), skip_penalty) + λ·|stores used| + μ·shortest round trip(home, stores used).

```mermaid
flowchart LR
    REQ[PlanRequest<br/>items, max_stops, radius,<br/>λ stop penalty, μ per mile] --> EL[eligible_stores]
    CTX[ShoppingContext<br/>prices, chains, cards, perks] --> SEL[select_observations<br/>price policy]
    EL --> CP[cheapest_purchase<br/>pack covering per item × store]
    SEL --> CP
    CP --> RULES["rules.py<br/>card_accepted · applicable_rates<br/>capped_payout · best_perk"]
    RULES --> ENUM["enumerate subsets T<br/>|T| ≤ max_stops"]
    ENUM --> TR["travel.best_round_trip<br/>haversine × 1.3 road factor"]
    TR --> PLAN[[Plan<br/>stops, card per stop,<br/>net cost, savings]]
    PLAN -.checked by.-> V["verify.py<br/>brute force · MILP"]
```

With ≤ 15 brands and `max_stops` ≤ 4, there are at most 1,940 subsets. The module notes 25 stores with k = 3 take under 0.1 s; k = 4 about 1 s.

![Itinerary with card per stop and savings](../images/itinerary.png)
![Cards page: which offers the planner uses, which are on hold](../images/cards.png)

## Components

| Name | File | Responsibility |
|---|---|---|
| `solve`, `eligible_stores`, `cheapest_purchase` | `src/cartroute/solver/solver.py` | Exact optimisation over store subsets |
| `ShoppingContext`, `select_observations` | `src/cartroute/solver/context.py` | Inputs besides the request; which observation counts as the price (fresh over stale, in-store over online) |
| `card_accepted`, `applicable_rates`, `capped_payout`, `best_card_detail`, `effective_pack_price`, `best_perk`, `can_shop_at` | `src/cartroute/solver/rules.py` | Card acceptance, conditions, caps, member prices, perks; rates above 15% are refused as implausible |
| `haversine_miles`, `road_estimate`, `best_round_trip` | `src/cartroute/solver/travel.py` | Distances and the shortest visiting order |
| `brute_force_objective`, `milp_objective` | `src/cartroute/solver/verify.py` | Independent checks: full assignment enumeration; PuLP with HiGHS |
| `explain_card`, `hold_reason` | `src/cartroute/accounts/explain.py` | Why an offer is used, on hold or ignored |
| Baselines | `src/cartroute/evals/baselines.py` | Best single store, nearest store, greedy per-item cheapest |

## Decisions

- ADR-001: deterministic solver for store and card selection.
- ADR-007: MILP cross-check with PuLP 2.9 and HiGHS.
- ADR-008: edge-case semantics (bulk packs, unavailable items, required stores, caps).
- ADR-009: verification through independent checks and mutation testing.
- ADR-013: card offers are dated, activatable and capped.

## Failure modes

| Failure | Handling |
|---|---|
| No store sells an item | Reported as unavailable and excluded up front |
| An item has an impossible size | `_check_item_sizes` raises before solving |
| A card's researched rate is implausible | `ImplausibleRewardRate`; the rule is not used |
| An offer has a cap or condition (activation, wallet, dates) | `capped_payout` and `hold_reason` apply it; the UI says why |
| The membership required by a store is missing | `can_shop_at` drops the store |
| A solver bug | Brute force and MILP disagree; CI fails |

## How to verify

| Command | What it shows |
|---|---|
| `make verify` | Solver vs brute force vs MILP on the demo world |
| `make verify-snapshot` | Same on the latest real-price snapshot (45/45 vs brute force, 63/63 vs MILP) |
| `make demo-plan` | Trips on the synthetic demo world with optimality checks |
| `make e0-snapshot` | Baselines vs the exact solver (greedy +31%) |
| `make sweep` | λ (stop penalty) and μ (mile cost) sweep |
| `uv run pytest tests/test_solver.py tests/test_rules_and_travel.py` | Unit and randomised tests |
