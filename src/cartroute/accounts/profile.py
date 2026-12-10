"""A user's shopping profile: home, memberships, cards (+ reward rules), perks and preferences.

Every fact carries provenance through its own `source` field (rules, perks) or the profile's event
log, so the user can always see where a fact came from and change it.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cartroute.domain.models import Card, CardBenefit, ItemRequest, Perk, PlanRequest, RewardRule
from cartroute.security import CardNumberRefused, card_number_fields
from cartroute.solver.context import ShoppingContext


class ProfileEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    at: datetime
    action: str  # e.g. "add_card", "remove_perk"
    summary: str
    source: str  # e.g. "onboarding chat", "manual form"


class UserProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str
    display_name: str
    home_lat: float | None = Field(default=None, ge=-90, le=90)
    home_lon: float | None = Field(default=None, ge=-180, le=180)
    home_label: str | None = None  # e.g. "98004, Bellevue, WA" (what the user gave us)
    memberships: tuple[str, ...] = ()
    cards: tuple[Card, ...] = ()
    reward_rules: tuple[RewardRule, ...] = ()
    card_benefits: tuple[CardBenefit, ...] = ()  # every earning feature, for display (planner uses rules)
    perks: tuple[Perk, ...] = ()
    radius_miles: float = Field(default=10.0, gt=0)
    max_stops: int = Field(default=3, ge=1, le=4)
    stop_penalty_usd: float = Field(default=5.0, ge=0)
    mile_cost_usd: float = Field(default=0.67, ge=0)
    events: tuple[ProfileEvent, ...] = ()

    @model_validator(mode="after")
    def _no_card_numbers(self) -> UserProfile:
        """Card data is metadata only (AGENTS.md): refuse any text field holding a full card number."""
        # Human free text only: random hex ids, URLs and product codes legitimately hold long digit runs.
        free_text = {
            "display_name": self.display_name,
            "home_label": self.home_label,
            "cards": [c.name for c in self.cards],
            "perks": [p.name for p in self.perks],
            "benefits": [f"{b.title} {b.condition or ''}" for b in self.card_benefits],
            "events": [e.summary for e in self.events],
        }
        bad = card_number_fields(free_text)
        if bad:
            raise CardNumberRefused(
                "refusing to store what looks like a card number in: " + ", ".join(bad[:5])
            )
        return self

    @property
    def has_home(self) -> bool:
        return self.home_lat is not None and self.home_lon is not None

    def with_event(self, action: str, summary: str, source: str, **changes: Any) -> UserProfile:
        event = ProfileEvent(at=datetime.now(UTC), action=action, summary=summary, source=source)
        return self.model_copy(update={**changes, "events": (*self.events, event)})

    def personalise(self, ctx: ShoppingContext) -> ShoppingContext:
        """Planning context = the world's stores and prices + this user's cards, rules, perks, memberships."""
        return ShoppingContext(
            products=ctx.products,
            stores=ctx.stores,
            chains=ctx.chains,
            prices=ctx.prices,
            cards=self.cards,
            reward_rules=self.reward_rules,
            memberships=frozenset(self.memberships),
            perks=self.perks,
            distance=ctx.distance,
            radius_distance=ctx.radius_distance,
        )

    def plan_request(self, items: tuple[ItemRequest, ...], plan_date: date, **overrides: Any) -> PlanRequest:
        if not self.has_home:
            raise ValueError("set your home location before planning")
        fields: dict[str, Any] = dict(
            items=items,
            home_lat=self.home_lat,
            home_lon=self.home_lon,
            plan_date=plan_date,
            radius_miles=self.radius_miles,
            max_stops=self.max_stops,
            stop_penalty_usd=self.stop_penalty_usd,
            mile_cost_usd=self.mile_cost_usd,
        )
        fields.update(overrides)
        return PlanRequest(**fields)
