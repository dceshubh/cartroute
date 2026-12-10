# Solver

The exact multi-store planner and its rules engine live in `src/cartroute/solver/`. No LLM is involved: prices, totals, savings and card choice all come from here (ADR-001). Back to the [LLD index](../LLD.md). The HLD view is [architecture/solver.md](../architecture/solver.md). Edge-case semantics are set in ADR-008, and verification in ADR-007 and ADR-009 ([DECISIONS](../DECISIONS.md)).

| File | Responsibility |
|---|---|
| `context.py` | `ShoppingContext` (everything but the request) and `select_observations` (which price to trust) |
| `rules.py` | Card acceptance, reward rates, offer caps, perks, effective pack price, membership gates |
| `travel.py` | Haversine distance, road estimate (×1.3), exact shortest round trip |
| `solver.py` | `eligible_stores`, `cheapest_purchase`, `solve` |
| `verify.py` | Independent `brute_force_objective` and `milp_objective` |

## Inputs

`solve(req: PlanRequest, ctx: ShoppingContext) -> Plan`

| `ShoppingContext` field | Meaning |
|---|---|
| `products`, `stores`, `chains` | Catalog and places (each store's chain must exist). |
| `prices` | `PriceObservation`s; the live market builds these in `build_view` ([price pipeline](price-pipeline.md)). |
| `cards`, `reward_rules`, `memberships`, `perks` | The shopper's, added by `UserProfile.personalise`. |
| `distance` | Travel cost function: haversine × `DEFAULT_ROAD_FACTOR` 1.3 (`road_estimate`). |
| `radius_distance` | "Within N miles" test: straight-line haversine, as users mean it. |

## The objective

```text
S'      = eligible stores: in radius (straight line), not banned, chain allowed, membership held
c(i,s)  = cheapest way to buy item i at store s (pack covering, below); ∞ if impossible
d(s)    = best perk at the store's chain (fraction)
r(s)    = reward rate of the best card the store accepts
g(i,s)  = c(i,s) · (1 − d(s)) · (1 − r(s))

minimise over T ⊆ S', |T| ≤ max_stops, required ⊆ T:
    Σ_i min( min_{s∈T} g(i,s), skip_penalty )
  + λ · |stores used|                      λ = stop_penalty_usd, default $5.00
  + μ · shortest round trip(home, used)    μ = mile_cost_usd,   default $0.67/mi
```

- **λ** prices the inconvenience of one more stop. **μ** prices driving per mile, so gas and wear are in the same dollars as groceries. Both are per-user settings on the profile.
- `skip_penalty_usd=None` (the default) means every available item must be bought. With a value, skipping is chosen only when it's strictly cheaper.
- Items no eligible store sells are reported in `unavailable_item_ids` and left out up front.

## Algorithm: `solve`

```mermaid
flowchart TB
    A[check item sizes] --> B[eligible_stores: radius, bans, chain filter, membership]
    B --> C{required stores eligible<br/>and ≤ max_stops?}
    C -- no --> X[Plan INFEASIBLE + note]
    C -- yes --> D[select_observations]
    D --> E[per store: best card rate r, best perk d]
    E --> F[per item × store: cheapest_purchase → c, g]
    F --> G[unavailable items removed]
    G --> H[enumerate T = required + combo of free stores, size ≤ max_stops]
    H --> I[assign each item to its cheapest store in T, or skip]
    I --> J[used stores → best_round_trip → objective]
    J --> K{better key?<br/>objective, #stores, ids}
    K --> H
    K --> L[build stops bottom-up: lines → subtotal → discount → capped_payout]
    L --> M[Plan OPTIMAL]
```

| Step | Function | Detail |
|---|---|---|
| Size check | `_check_item_sizes` | Acceptable products of one item must share `(size, unit)`, since quantities count units. |
| Eligibility | `eligible_stores` | Sorted by id. Membership failures produce a note ("requires membership 'costco'"). |
| Trusted prices | `context.py` `select_observations` | Per `(product, store, pack_qty)`: in-store beats online-only, then newest `captured_at`, ties on lower price then `source_ref`. Deterministic whatever the input order. |
| Pack covering | `cheapest_purchase` | Unbounded knapsack over units `0..U`, `U = quantity` (exact) or `quantity + largest pack − 1` (`bulk_ok`). One cheapest offer per pack size. Ties prefer fewer units, then fewer packs. Prices via `rules.effective_pack_price` (shelf, valid promo, or member price if held). |
| Subset search | `solve` loop | `itertools.combinations` over free stores for each size up to `max_stops − |required|`. The empty trip is a candidate only when skipping is allowed. Stores that sell nothing are dropped from `used` unless required. |
| Route | `travel.py` `best_round_trip` | Brute force over permutations (≤ 4 stops = ≤ 24 orders); ties break on stop ids. |
| Tie-break | `key = (round(objective, 9), len(used), used)` | Fewer stores, then lexicographic ids. |
| Money | build stops | Rounded lines → `subtotal` → `discount` → rewards via `capped_payout`, so displayed totals reconcile to the cent. |

Exact enumeration is fast at this size: 25 eligible stores with `max_stops=3` takes well under 0.1 s, and `max_stops=4` about 1 s.

## Rules engine: `rules.py`

| Function | Rule |
|---|---|
| `card_accepted(card, chain)` | Debit needs `accepts_debit`; credit needs the network in `accepted_credit_networks` (None = all). Costco takes only Visa credit. |
| `applicable_rates(card, chain, rules, on, memberships)` | A rule applies if valid on the date (inclusive), activated when it needs activation, its membership is held, Apple Pay is confirmed at the chain when required, and it names this chain, the chain's merchant category (not excluded), or is the card's base rule. Raises `ImplausibleRewardRate` above `MAX_PLAUSIBLE_REWARD_RATE` (15%). |
| `reward_detail` | The best applicable rate (issuers pay the best matching category). On equal rates an uncapped rule wins. |
| `best_card`, `best_card_detail` | Highest-earning accepted card at a chain; ties break on `card_id`. Used to rank stores. |
| `capped_payout(chain, cards, rules, on, memberships, spend, used_caps)` | The card for a known spend at one stop, honouring `max_reward_usd` across the whole trip (`used_caps` is updated in place). Used when building stops. |
| `effective_pack_price(obs, memberships, on)` | Lowest of shelf, promo (if `promo_valid_until` is not before `on`) and member price (if the membership is held). |
| `can_shop_at(chain, memberships)` | `membership_required` is held, or none is needed. |
| `best_perk(chain, perks, memberships, on)` | Largest valid perk at the chain; perks don't stack. |

**Known approximation:** store choice ranks with full (uncapped) rates; the cap is applied when the stop's reward is computed, and a note is added ("offer X is capped at $Y"). [ROADMAP](../ROADMAP.md) item 4 tracks cap-aware ranking (ADR-013).

## Verifiers: `verify.py`

Two independent checks share only the pure rules and `select_observations` with the solver:

| Verifier | Method | Scope |
|---|---|---|
| `brute_force_objective` | Enumerates every assignment of items to (eligible store or skip). Prices each (item, store) by enumerating every vector of pack counts (`_min_pack_cost`), not the knapsack. Includes travel via `best_round_trip`. | Small instances (exponential). |
| `milp_objective` | PuLP + HiGHS MILP: binary `y_s` (store used), `x_is` (item i at s), `skip_i`; minimise Σ cost·x + λ Σ y + skip penalties; each item assigned once; `x_is ≤ y_s`; Σ y ≤ max_stops; required stores forced. | Travel-free model only (`mile_cost_usd` must be 0). |

`make verify` runs the solver against both on the synthetic demo world. `make verify-snapshot` does it on the newest real-price market snapshot for every list and stop limit. CI runs both (`cartroute verify`, `cartroute verify-snapshot`) on every push (ADR-026).

## Change guide

| To… | Edit | Then update tests |
|---|---|---|
| Add an objective term | `solve` (the `obj` line), `brute_force_objective`, `milp_objective`; a new `PlanRequest` field with a default | `tests/test_solver.py`; `make verify` and `make verify-snapshot` must still agree |
| Change a reward condition | `rules.py` `applicable_rates` | `tests/test_rules_and_travel.py`; `make verify` |
| Make ranking cap-aware | `solve` (use `capped_payout` inside the search) | `tests/test_solver.py` cap cases; ADR-008 |
| Change travel cost | `travel.py` `DEFAULT_ROAD_FACTOR`, or pass another `distance` function in `ShoppingContext` | `tests/test_rules_and_travel.py` |
| Raise the stop limit above 4 | `PlanRequest.max_stops` and `UserProfile.max_stops` bounds; check enumeration time and `best_round_trip` permutations | `tests/test_solver.py`; `make sweep` |
