# Domain models

All core models live in `src/cartroute/domain/models.py`. The shopper's profile is in `src/cartroute/accounts/profile.py`. Back to the [LLD index](../LLD.md).

## Conventions shared by every model

- **Immutable and strict.** Every model extends `_Model`: `ConfigDict(extra="forbid", frozen=True)`. An unknown field is an error, and an instance can't be changed after it's built. Use `model_copy(update=...)` to make a changed copy.
- **Provenance on facts.** Any record that states a fact about the world (a price, a reward rule, a perk) carries `source` and a time (`captured_at`, or `valid_from` / `valid_until`). This is the "never fabricate evaluation data" rule in [AGENTS.md](../../AGENTS.md).
- **Times are UTC.** `PriceObservation.captured_at` passes through `_as_utc`, so a naive timestamp is read as UTC.
- **External ids are sorted pairs.** `Product.external_ids` and `Store.external_ids` accept `{"kroger": "0001111041700"}` in files and store `(("kroger", "0001111041700"),)`, so frozen models stay hashable. Read one with `.external_id("kroger")`.

## Class diagram

```mermaid
classDiagram
    direction LR
    class Product {
      product_id: str
      name: str
      brand: str?
      category: str
      size: float >0
      unit: Unit
      upc: str?
      aliases: tuple
      external_ids: pairs
    }
    class Chain {
      chain_id: str
      name: str
      category: str
      membership_required: str?
      accepted_credit_networks: tuple?
      accepts_debit: bool
      accepts_apple_pay: bool?
      websites: tuple
      website_prices_online: bool
    }
    class Store {
      store_id: str
      chain_id: str
      name: str
      lat, lon: float
      address: str?
      source: str
    }
    class Card {
      card_id: str
      name: str
      network: CardNetwork
      card_type: CardType
      cents_per_point: float >0
      rates_checked_on: date?
    }
    class RewardRule {
      rule_id, card_id: str
      points_per_dollar: float ≥0
      chain_id | merchant_category | is_base
      requires_membership: str?
      payment_method: apple_pay?
      offer, needs_activation, activated: bool
      max_reward_usd: float?
      valid_from, valid_until: date?
      source: str
    }
    class Perk {
      perk_id, name, chain_id: str
      percent_off: 0<x≤50
      requires_membership: str?
      valid_from, valid_until: date?
      source: str
    }
    class PriceObservation {
      product_id, store_id: str
      pack_qty: int ≥1
      price: float >0
      promo_price, member_price: float?
      member_program: str?
      source: PriceSource
      source_ref: str?
      captured_at: datetime UTC
      online_only: bool
      confidence: 0..1
    }
    class PlanRequest {
      items: ItemRequest[1..]
      home_lat, home_lon: float
      plan_date: date
      radius_miles = 10
      max_stops = 3 (1..4)
      stop_penalty_usd λ = 5.0
      mile_cost_usd μ = 0.67
      skip_penalty_usd: float?
    }
    class ItemRequest {
      item_id, label: str
      acceptable_product_ids: tuple[1..]
      quantity: int ≥1
      bulk_ok: bool
    }
    class Plan {
      status: PlanStatus
      stops: PlanStop[]
      item_cost, discounts, rewards, net_cost
      travel_miles, objective
      unavailable_item_ids, skipped_item_ids
    }
    class PlanStop {
      store_id, chain_id, store_name
      order: int
      subtotal, discount, rewards
      card_id: str?
      reward_rate: float
      reward_rule_id: str?
    }
    class LineChoice {
      item_id, product_id
      packs, pack_qty: int
      unit_price_paid, line_cost
      price_source: PriceSource
    }
    Store --> Chain : chain_id
    RewardRule --> Card : card_id
    Perk --> Chain : chain_id
    PriceObservation --> Product : product_id
    PriceObservation --> Store : store_id
    PlanRequest *-- ItemRequest
    ItemRequest --> Product : acceptable_product_ids
    Plan *-- PlanStop
    PlanStop *-- LineChoice
```

## Catalog and places

| Model | Key fields | Validation and invariants |
|---|---|---|
| `Product` | `product_id`, `name`, `category`, `size`, `unit` (`Unit`), `brand`, `upc`, `aliases`, `external_ids` | `product_id` is non-empty; `size > 0` is the amount of `unit` in one unit of the product. In the live market every product is built by `build_view` with `size=1` and `unit` `each` or `lb`. |
| `Unit` | `each`, `count`, `gal`, `fl_oz`, `oz`, `lb`, `g`, `kg`, `l`, `ml` | Quantities in `ItemRequest` count product units, so the solver refuses an item whose acceptable products differ in size (`solver.py` `_check_item_sizes`). |
| `Chain` | `chain_id`, `name`, `category`, `membership_required`, `name_patterns`, `exclude_patterns`, `accepted_credit_networks`, `accepts_debit`, `accepts_apple_pay`, `websites`, `website_prices_online` | `websites` is normalised by `_domains` (`https://www.Safeway.com/` → `safeway.com`). Patterns are lower-cased. `accepted_credit_networks=None` means every network. `accepts_apple_pay=None` means unknown, and Apple-Pay-only rewards are then not counted. |
| `Store` | `store_id`, `chain_id`, `name`, `lat` (−90..90), `lon` (−180..180), `address`, `source` | A store must reference a known chain: `ShoppingContext.__post_init__` raises otherwise. OSM stores get `store_id = "osm-node-123"` and `source = "osm:node/123"`. |

## Cards, rewards and perks

| Model | Key fields | Validation and invariants |
|---|---|---|
| `Card` | `card_id`, `name`, `network` (`visa`, `mastercard`, `amex`, `discover`), `card_type` (`credit`, `debit`), `cents_per_point`, `rates_checked_on` | Metadata only, never a card number. `UserProfile._no_card_numbers` refuses any free-text field that looks like one. `rates_checked_on` drives the weekly re-research ([card research](../architecture/card-research.md)). |
| `RewardRule` | `points_per_dollar`; scope: exactly one of `chain_id`, `merchant_category`, `is_base`; `exclude_chains`; conditions: `requires_membership`, `payment_method="apple_pay"`, `needs_activation` + `activated`; offer data: `offer`, `max_reward_usd`, `valid_from`, `valid_until`; `source` | `_exactly_one_scope` enforces one scope. Value per dollar = `points_per_dollar × cents_per_point / 100`; a cash-back card uses `cents_per_point=1` and `points_per_dollar` = percent. `is_valid_on(day)` is inclusive at both ends. A rate above 15% raises `ImplausibleRewardRate` in `solver/rules.py`. |
| `CardBenefit` | `title`, `rate`, `condition`, `applies_to`, `limited_time`, `valid_until`, `channel`, `eligibility`, `source` | For display only (every category a card earns in). The planner uses `RewardRule`s, never benefits. |
| `Perk` | `chain_id`, `percent_off` (0 < x ≤ 50), `requires_membership`, `valid_from`, `valid_until`, `source` | Applied to the whole basket at the chain before card rewards. Perks don't stack: only the largest valid one counts (`rules.py` `best_perk`). |

## Prices

| Model | Key fields | Validation and invariants |
|---|---|---|
| `PriceSource` | `kroger_api`, `receipt`, `weekly_ad`, `website`, `store_browser`, `delivery_app`, `manual`, `synthetic` | `synthetic` is allowed only in tests and `examples/demo_world/`. `build_view` maps the price agents' `source_kind` strings to these values (`SOURCE_KINDS`). |
| `PriceObservation` | `product_id`, `store_id`, `pack_qty` (≥1), `price` (>0, whole pack), `promo_price`, `promo_valid_until`, `member_price` + `member_program`, `source`, `source_ref`, `captured_at`, `online_only`, `confidence` (0..1) | `member_price` and `member_program` must be set together (`_member_fields_together`). The solver pays the lowest of shelf, still-valid promo and held-membership price (`rules.py` `effective_pack_price`). When several observations exist for one product, store and pack size, `solver/context.py` `select_observations` keeps in-store over online-only, then the newest. |

## Requests and plans

| Model | Key fields | Validation and invariants |
|---|---|---|
| `ItemRequest` | `item_id`, `label` (what the user typed), `acceptable_product_ids` (≥1), `quantity` (≥1), `bulk_ok` | The planner sets `bulk_ok=True`, so the solver may buy a bigger pack when it's cheaper. |
| `PlanRequest` | `items` (≥1, unique `item_id`), `home_lat`, `home_lon`, `plan_date`, `radius_miles` (default 10), `max_stops` (default 3, range 1–4), `banned_store_ids`, `required_store_ids`, `allowed_chain_ids`, `stop_penalty_usd` λ (default 5.0), `mile_cost_usd` μ (default 0.67), `skip_penalty_usd` | Banned and required ids are de-duplicated and sorted. A store can't be both banned and required. `allowed_chain_ids` is `None` (no filter) or names at least one chain. |
| `LineChoice` | `item_id`, `label`, `product_id`, `packs`, `pack_qty`, `unit_price_paid` (rounded to cents), `line_cost` = `packs × unit_price_paid`, `price_source`, `online_only` | One purchase line. An item can take several lines, e.g. a 2-pack plus a single. |
| `PlanStop` | `store_id`, `chain_id`, `store_name`, `order`, `lines`, `subtotal`, `discount_rate`, `discount`, `card_id`, `reward_rate`, `rewards`, `reward_rule_id`, `reward_capped` | `subtotal = Σ line_cost`; `discount = subtotal × discount_rate`; `rewards = (subtotal − discount) × reward_rate`, limited by the rule's cap across the trip. |
| `Plan` | `status` (`optimal`, `infeasible`), `stops`, `unavailable_item_ids`, `skipped_item_ids`, `item_cost`, `discounts`, `rewards`, `net_cost`, `travel_miles`, `objective`, `eligible_store_ids`, `subsets_evaluated`, `notes` | **Money reconciles to the cent:** `item_cost = Σ subtotal = Σ line_cost`, `discounts = Σ stop discount`, `rewards = Σ stop rewards`, `net_cost = item_cost − discounts − rewards`. `objective` is the optimiser's unrounded value. The online check `plan_reconciles` re-verifies this on every run ([monitoring](monitoring.md)). |

## The shopper's profile

`accounts/profile.py` `UserProfile` is a Pydantic model stored as JSON in `accounts.sqlite` (`profiles.doc`, see [persistence](persistence.md)).

| Field | Type and default | Notes |
|---|---|---|
| `user_id`, `display_name` | `str` | |
| `home_lat`, `home_lon`, `home_label` | `float \| None`, `str \| None` | `has_home` is true when both coordinates are set. Planning without a home raises. |
| `memberships` | `tuple[str, ...]` | e.g. `("costco", "prime")` |
| `cards`, `reward_rules`, `card_benefits`, `perks` | tuples of the models above | Added through onboarding or the profile page; new research results wait for the user to confirm them. |
| `radius_miles` | `10.0` | Default search radius. |
| `max_stops` | `3` (1–4) | Default stop limit. |
| `stop_penalty_usd`, `mile_cost_usd` | `5.0`, `0.67` | λ and μ passed into every `PlanRequest`. |
| `events` | `tuple[ProfileEvent, ...]` | Audit trail: `at`, `action`, `summary`, `source`. Added by `with_event`. |

Methods that matter:

- `personalise(ctx)` returns a `ShoppingContext` with the world's stores and prices plus this user's cards, rules, perks and memberships.
- `plan_request(items, plan_date, **overrides)` builds a `PlanRequest` from the profile's defaults, with chat constraints as overrides.

## Change guide

| To… | Edit | Then update tests |
|---|---|---|
| Add a field to a model | `domain/models.py`; it's `extra="forbid"`, so every loader and fixture that builds the model must agree | `tests/test_data.py`, `tests/test_solver.py`; fixtures under `tests/fixtures/` and `examples/demo_world/` |
| Add a price source | `PriceSource` enum, `agents/market.py` `SOURCE_KINDS` and `SOURCE_CONFIDENCE`, `agents/shopping.py` `SOURCE_LABELS` | `tests/test_market.py`, `tests/test_price_sources.py` |
| Add a reward condition (e.g. a new payment method) | `RewardRule` field + `solver/rules.py` `applicable_rates` | `tests/test_rules_and_travel.py`; run `make verify` |
| Change a profile default (radius, stops, λ, μ) | `UserProfile` defaults; keep `PlanRequest` defaults in step | `tests/test_accounts_onboarding.py`, `tests/test_shopping_planner.py`; update this page and [config](config.md) |
| Store a new kind of user data | `UserProfile` (it's one JSON document per user) | `tests/test_accounts_onboarding.py`, `tests/test_offers_and_profile_data.py`; check `_no_card_numbers` covers any new free-text field |
