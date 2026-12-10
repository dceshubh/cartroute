"""Core domain models.

Every record that carries a *fact about the world* (a price, a reward rule, a store)
also carries provenance (`source`, `captured_at` / `valid_until`) so that evaluation
data can be audited. See AGENTS.md → "Never fabricate evaluation data".
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


ExternalIds = tuple[tuple[str, str], ...]


def _ext_ids_from_mapping(v: Any) -> Any:
    """Accept {"kroger": "123"} in files; store as sorted pairs so frozen models stay truly immutable."""
    if isinstance(v, dict):
        return tuple(sorted((str(k), str(val)) for k, val in v.items()))
    return v


def _as_utc(v: datetime) -> datetime:
    """Treat naive timestamps as UTC so observations from different sources stay comparable."""
    return v.replace(tzinfo=UTC) if v.tzinfo is None else v.astimezone(UTC)


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


class Unit(StrEnum):
    EACH = "each"
    COUNT = "count"
    GALLON = "gal"
    FL_OZ = "fl_oz"
    OZ = "oz"
    LB = "lb"
    G = "g"
    KG = "kg"
    L = "l"
    ML = "ml"


class Product(_Model):
    """A canonical product the user buys (e.g. 'A2 Milk Whole, 0.5 gal')."""

    product_id: str = Field(min_length=1)
    name: str
    brand: str | None = None
    category: str
    size: float = Field(gt=0, description="Amount of `unit` in ONE unit of this product")
    unit: Unit
    upc: str | None = None
    aliases: tuple[str, ...] = ()
    external_ids: ExternalIds = Field(default=(), description='files may write {"kroger": "0001111041700"}')

    _ext = field_validator("external_ids", mode="before")(_ext_ids_from_mapping)

    def external_id(self, system: str) -> str | None:
        return dict(self.external_ids).get(system)


# ---------------------------------------------------------------------------
# Stores, chains, memberships, cards
# ---------------------------------------------------------------------------


class CardNetwork(StrEnum):
    VISA = "visa"
    MASTERCARD = "mastercard"
    AMEX = "amex"
    DISCOVER = "discover"


class CardType(StrEnum):
    CREDIT = "credit"
    DEBIT = "debit"


class Chain(_Model):
    """Chain-level policy. Prices may still differ per store."""

    chain_id: str
    name: str
    category: str = "grocery"  # merchant category used by card reward rules, e.g. "grocery", "warehouse_club"
    membership_required: str | None = None  # membership_id the shopper must hold to buy here
    name_patterns: tuple[
        str, ...
    ] = ()  # substrings (case-insensitive) mapping discovered stores to this chain
    exclude_patterns: tuple[str, ...] = ()  # substrings that veto a match, e.g. "business center"
    accepted_credit_networks: tuple[CardNetwork, ...] | None = None  # None = all networks accepted
    accepts_debit: bool = True
    accepts_apple_pay: bool | None = None  # None = unknown; rules that need Apple Pay are not applied here
    websites: tuple[str, ...] = ()  # the chain's own domains (e.g. "safeway.com"): price search tier 1
    website_prices_online: bool = False  # its site shows online/delivery prices, not in-store (Costco)

    @field_validator("websites")
    @classmethod
    def _domains(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        """'https://www.Safeway.com/' → 'safeway.com', so a config typo can't silently drop every price."""
        out = []
        for d in v:
            d = d.strip().lower().split("//")[-1].split("/")[0].rstrip(".").removeprefix("www.")
            if d:
                out.append(d)
        return tuple(out)

    @field_validator("name_patterns", "exclude_patterns")
    @classmethod
    def _lowercase(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(p.lower() for p in v)


class Store(_Model):
    store_id: str
    chain_id: str
    name: str
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    address: str | None = None
    source: str = "manual"  # e.g. "osm:node/123", "kroger:locations", "manual"
    external_ids: ExternalIds = Field(default=(), description='files may write {"kroger": "70100123"}')

    _ext = field_validator("external_ids", mode="before")(_ext_ids_from_mapping)

    def external_id(self, system: str) -> str | None:
        return dict(self.external_ids).get(system)


class Membership(_Model):
    membership_id: str  # e.g. "costco", "prime"
    name: str


class Card(_Model):
    """Payment card METADATA only. Never store card numbers (see AGENTS.md)."""

    card_id: str
    name: str
    network: CardNetwork
    card_type: CardType = CardType.CREDIT
    cents_per_point: float = Field(default=1.0, gt=0, description="Cash value of one point, in cents")
    rates_checked_on: date | None = None  # when reward rates were last researched (offers change)


class RewardRule(_Model):
    """Earning rule for a card.

    Exactly one of `chain_id`, `merchant_category` or `is_base` selects where it applies.
    Value earned per dollar = `points_per_dollar * card.cents_per_point / 100`.
    For cash-back cards use cents_per_point=1 and points_per_dollar = percent (e.g. 2.0 → 2%).
    """

    rule_id: str
    card_id: str
    points_per_dollar: float = Field(ge=0)
    chain_id: str | None = None
    merchant_category: str | None = None
    exclude_chains: tuple[str, ...] = ()
    is_base: bool = False
    requires_membership: str | None = None  # e.g. "prime" for the Prime Visa's 5% at Whole Foods
    payment_method: Literal["apple_pay"] | None = None  # e.g. Apple Card's 2% only via Apple Pay
    offer: bool = False  # a limited-time, rotating or targeted offer rather than the card's standing rate
    needs_activation: bool = False  # e.g. Chase Offers / rotating 5% categories: counts only once activated
    activated: bool = False
    max_reward_usd: float | None = Field(default=None, gt=0, description="Cap on rewards from this offer")
    valid_from: date | None = None
    valid_until: date | None = None
    source: str = Field(min_length=1)

    @model_validator(mode="after")
    def _exactly_one_scope(self) -> RewardRule:
        scopes = [self.chain_id is not None, self.merchant_category is not None, self.is_base]
        if sum(scopes) != 1:
            raise ValueError("RewardRule needs exactly one of chain_id, merchant_category, is_base")
        return self

    def is_valid_on(self, day: date) -> bool:
        if self.valid_from and day < self.valid_from:
            return False
        return not (self.valid_until and day > self.valid_until)


class CardBenefit(_Model):
    """One earning feature of a card, for display: every category, not only grocery-relevant ones.

    The planner uses RewardRules; benefits tell the user everything the card does (e.g. "5% on gas at
    Costco", "3% at Apple and select merchants via Apple Pay"), each with its cited source.
    """

    card_id: str
    title: str  # e.g. "Gas at Costco"
    rate: str  # e.g. "5% cash back", "3x points"
    condition: str | None = None  # e.g. "up to $7,000/year, then 1%", "when paid with Apple Pay"
    applies_to: Literal["groceries_or_merchandise", "gas", "restaurants", "travel", "other"] | None = None
    limited_time: bool = False
    valid_until: date | None = None
    channel: Literal["in_store", "online_only", "any"] = "any"  # e.g. "online grocery" is online_only
    eligibility: Literal["all_cardholders", "new_accounts_only", "targeted"] = "all_cardholders"
    source: str = Field(min_length=1)


class Perk(_Model):
    """A percentage discount the shopper gets at a chain, e.g. an employee discount at Whole Foods.

    Applied to the whole basket at that chain before card rewards (you pay the discounted amount
    with the card). When several perks apply at one chain, only the largest counts: discounts are
    not assumed to stack.
    """

    perk_id: str
    name: str
    chain_id: str
    percent_off: float = Field(gt=0, le=50, description="e.g. 20 for 20% off")
    requires_membership: str | None = None  # perk only applies while this membership is held
    valid_from: date | None = None
    valid_until: date | None = None
    source: str = Field(min_length=1, description="e.g. 'user statement in onboarding chat, 2026-11-29'")

    def is_valid_on(self, day: date) -> bool:
        if self.valid_from and day < self.valid_from:
            return False
        return not (self.valid_until and day > self.valid_until)


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


class PriceSource(StrEnum):
    KROGER_API = "kroger_api"
    RECEIPT = "receipt"
    WEEKLY_AD = "weekly_ad"
    WEBSITE = "website"
    STORE_BROWSER = "store_browser"  # read in a browser on the chain's site, with the store selected
    DELIVERY_APP = "delivery_app"  # Instacart, DoorDash…: may differ from the shelf price
    MANUAL = "manual"
    SYNTHETIC = "synthetic"  # only allowed in tests/fixtures and clearly-marked demos


class PriceObservation(_Model):
    """One observed price for `pack_qty` units of a product at a store."""

    product_id: str
    store_id: str
    pack_qty: int = Field(default=1, ge=1, description="How many units of the product this price buys")
    price: float = Field(gt=0, description="Shelf price for the whole pack, USD")
    promo_price: float | None = Field(default=None, gt=0)
    promo_valid_until: date | None = (
        None  # promo ignored for plans dated after this day (None = no known end)
    )
    member_price: float | None = Field(default=None, gt=0)
    member_program: str | None = None  # membership_id that unlocks member_price, e.g. "prime"
    source: PriceSource
    source_ref: str | None = None  # receipt id, URL, API request id …
    captured_at: datetime
    online_only: bool = False  # e.g. Costco.com prices that may differ from in-warehouse
    confidence: float = Field(default=1.0, ge=0, le=1)

    _utc = field_validator("captured_at")(_as_utc)

    @model_validator(mode="after")
    def _member_fields_together(self) -> PriceObservation:
        if (self.member_price is None) != (self.member_program is None):
            raise ValueError("member_price and member_program must be set together")
        return self


# ---------------------------------------------------------------------------
# Shopping list and planning
# ---------------------------------------------------------------------------


class ItemRequest(_Model):
    """One line of a shopping list after resolution to acceptable products."""

    item_id: str
    label: str  # what the user typed, e.g. "milk"
    acceptable_product_ids: tuple[str, ...] = Field(min_length=1)
    quantity: int = Field(default=1, ge=1, description="Units of the product needed")
    bulk_ok: bool = False  # may we buy a pack larger than `quantity`?


class PlanRequest(_Model):
    items: tuple[ItemRequest, ...] = Field(min_length=1)
    home_lat: float
    home_lon: float
    plan_date: date
    radius_miles: float = Field(default=10.0, gt=0)
    max_stops: int = Field(default=3, ge=1, le=4)
    banned_store_ids: tuple[str, ...] = ()
    required_store_ids: tuple[str, ...] = ()
    allowed_chain_ids: tuple[str, ...] | None = None  # e.g. "only Costco and Walmart"
    stop_penalty_usd: float = Field(default=5.0, ge=0, description="λ: $ cost per extra stop")
    mile_cost_usd: float = Field(default=0.67, ge=0, description="μ: $ cost per mile driven")
    skip_penalty_usd: float | None = Field(
        default=None,
        ge=0,
        description="If set, an item may be left unbought at this $ penalty instead of forcing a store",
    )

    @field_validator("items")
    @classmethod
    def _unique_item_ids(cls, v: tuple[ItemRequest, ...]) -> tuple[ItemRequest, ...]:
        ids = [i.item_id for i in v]
        if len(ids) != len(set(ids)):
            raise ValueError("item_id values must be unique")
        return v

    @field_validator("banned_store_ids", "required_store_ids")
    @classmethod
    def _dedupe(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted(set(v)))

    @field_validator("allowed_chain_ids")
    @classmethod
    def _non_empty_filter(cls, v: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if v is not None and not v:
            raise ValueError("allowed_chain_ids must be None (no filter) or name at least one chain")
        return v

    @model_validator(mode="after")
    def _no_conflicts(self) -> PlanRequest:
        both = set(self.banned_store_ids) & set(self.required_store_ids)
        if both:
            raise ValueError(f"store(s) both banned and required: {', '.join(sorted(both))}")
        return self


class LineChoice(_Model):
    """One purchase line. An item may need several lines (e.g. a 2-pack plus a single)."""

    item_id: str
    label: str
    product_id: str
    packs: int
    pack_qty: int
    unit_price_paid: float  # price per pack actually used (after promo/member), rounded to cents
    line_cost: float  # packs × unit_price_paid, before card rewards
    price_source: PriceSource
    online_only: bool


class PlanStop(_Model):
    store_id: str
    chain_id: str
    store_name: str
    order: int
    lines: tuple[LineChoice, ...]
    subtotal: float  # Σ line_cost (shelf/promo/member prices)
    discount_rate: float = 0.0  # best perk at this chain, fraction
    discount: float = 0.0  # subtotal × discount_rate, rounded
    card_id: str | None
    reward_rate: float  # fraction, e.g. 0.02
    rewards: float  # (subtotal − discount) × reward_rate, rounded; limited by the rule's cap if it has one
    reward_rule_id: str | None = None  # the rule that earned reward_rate (explains "why this card")
    reward_capped: bool = False


class PlanStatus(StrEnum):
    OPTIMAL = "optimal"
    INFEASIBLE = "infeasible"


class Plan(_Model):
    """Displayed money fields reconcile exactly: item_cost = Σ subtotal = Σ line_cost, discounts = Σ stop
    discount, rewards = Σ stop rewards, net_cost = item_cost − discounts − rewards. `objective` is the
    optimiser's exact (unrounded) value."""

    status: PlanStatus
    stops: tuple[PlanStop, ...] = ()
    unavailable_item_ids: tuple[str, ...] = ()  # no eligible store sells it at all
    skipped_item_ids: tuple[str, ...] = ()  # skipped at skip_penalty_usd
    item_cost: float = 0.0
    discounts: float = 0.0
    rewards: float = 0.0
    net_cost: float = 0.0  # item_cost - discounts - rewards
    travel_miles: float = 0.0
    objective: float = 0.0
    eligible_store_ids: tuple[str, ...] = ()
    subsets_evaluated: int = 0
    notes: tuple[str, ...] = ()
