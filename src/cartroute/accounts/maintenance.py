"""Profile housekeeping: clear one section, start over, or merge cards that were saved twice.

Every change goes through `UserProfile.with_event`, so the audit log records what was cleared and when.
"""

from __future__ import annotations

from typing import Literal

from cartroute.accounts.profile import UserProfile
from cartroute.domain.models import Card

Section = Literal["cards", "memberships", "discounts", "home", "preferences"]

SECTION_LABELS: dict[Section, str] = {
    "cards": "cards, their reward rates and offers",
    "memberships": "memberships",
    "discounts": "store discounts",
    "home": "home location",
    "preferences": "trip preferences (radius, stops)",
}


def clear_section(profile: UserProfile, section: Section, source: str) -> UserProfile:
    defaults = UserProfile(user_id=profile.user_id, display_name=profile.display_name)
    changes: dict[str, object]
    if section == "cards":
        changes = {"cards": (), "reward_rules": (), "card_benefits": ()}
    elif section == "memberships":
        changes = {"memberships": ()}
    elif section == "discounts":
        changes = {"perks": ()}
    elif section == "home":
        changes = {"home_lat": None, "home_lon": None, "home_label": None}
    else:
        changes = {
            k: getattr(defaults, k)
            for k in ("radius_miles", "max_stops", "stop_penalty_usd", "mile_cost_usd")
        }
    return profile.with_event("clear_" + section, f"Cleared {SECTION_LABELS[section]}", source, **changes)


def start_over(profile: UserProfile, source: str) -> UserProfile:
    """Everything back to a fresh profile; the account, name and the audit log are kept."""
    fresh = UserProfile(user_id=profile.user_id, display_name=profile.display_name, events=profile.events)
    return fresh.with_event("start_over", "Cleared the whole profile", source)


def _richness(profile: UserProfile, card: Card) -> tuple[int, int, int]:
    rules = sum(r.card_id == card.card_id for r in profile.reward_rules)
    benefits = sum(b.card_id == card.card_id for b in profile.card_benefits)
    return (benefits + rules, int(card.rates_checked_on is not None), int(card.name != card.name.lower()))


def merge_duplicate_cards(profile: UserProfile, source: str) -> tuple[UserProfile, list[str]]:
    """Cards saved twice under different spellings collapse into the one with the most research.

    Returns the cleaned profile and one line per merge, e.g. "Amazon Prime visa card → Amazon Prime Visa".
    Lower-case names ("apple card") are tidied to title case.
    """
    from cartroute.agents.onboarding import card_tokens, same_card  # local: avoid an import cycle

    groups: list[list[Card]] = []
    for c in profile.cards:
        for g in groups:
            if same_card(card_tokens(c.name), card_tokens(g[0].name)):
                g.append(c)
                break
        else:
            groups.append([c])
    keep_ids: set[str] = set()
    merged: list[str] = []
    renamed: dict[str, str] = {}
    for g in groups:
        best = max(g, key=lambda c: _richness(profile, c))
        keep_ids.add(best.card_id)
        merged += [f"{c.name} → {best.name}" for c in g if c is not best]
        if best.name == best.name.lower():
            renamed[best.card_id] = best.name.title()
    if not merged and not renamed:
        return profile, []
    cards = tuple(
        c.model_copy(update={"name": renamed.get(c.card_id, c.name)})
        for c in profile.cards
        if c.card_id in keep_ids
    )
    # Offers the user reported on a duplicate move to the card that is kept (research rules are redone).
    kept_for = {c.card_id: max(g, key=lambda x: _richness(profile, x)).card_id for g in groups for c in g}
    rules, seen = [], set()
    for r in profile.reward_rules:
        if r.card_id in keep_ids or r.rule_id.startswith("user-offer-"):
            moved = r if r.card_id in keep_ids else r.model_copy(update={"card_id": kept_for[r.card_id]})
            if moved.rule_id not in seen:
                seen.add(moved.rule_id)
                rules.append(moved)
    summary = "; ".join(merged) or "Tidied card names"
    cleaned = profile.with_event(
        "merge_duplicate_cards",
        summary,
        source,
        cards=cards,
        reward_rules=tuple(rules),
        card_benefits=tuple(b for b in profile.card_benefits if b.card_id in keep_ids),
    )
    return cleaned, merged + [f"renamed '{k}' → {v}" for k, v in renamed.items()]
