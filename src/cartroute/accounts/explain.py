"""Explain a card's offers: which the planner uses, which are on hold for this user, which are ignored.

Users see every researched feature of their cards. This module sorts them so the UI can say, e.g.
"5% at Whole Foods with Prime: used", "2% with Apple Pay: on hold, Walmart doesn't take Apple Pay",
"5% on gas at Costco: ignored, CartRoute plans grocery trips, not fuel".
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from cartroute.accounts.profile import UserProfile
from cartroute.domain.models import Card, CardBenefit, Chain, RewardRule

IGNORED_REASON = {
    "gas": "fuel isn't part of a grocery trip (yet)",
    "restaurants": "dining isn't part of a grocery trip",
    "travel": "travel isn't part of a grocery trip",
    "other": "doesn't apply at the grocery stores CartRoute plans",
}


@dataclass
class OfferLine:
    title: str
    detail: str
    source: str | None = None
    offer: bool = False  # limited-time / targeted


@dataclass
class CardExplanation:
    card: Card
    used: list[OfferLine] = field(default_factory=list)
    on_hold: list[OfferLine] = field(default_factory=list)  # usable for groceries, but not for you right now
    ignored: list[OfferLine] = field(default_factory=list)
    checked_on: date | None = None


def describe_rule(rule: RewardRule, card: Card, chains: dict[str, Chain]) -> str:
    rate = rule.points_per_dollar * card.cents_per_point
    where = (
        chains[rule.chain_id].name
        if rule.chain_id in chains
        else f"{rule.merchant_category} stores"
        if rule.merchant_category
        else "everything else"
    )
    parts = [f"{rate:g}% back at {where}"]
    if rule.exclude_chains:
        parts.append("except " + ", ".join(chains[c].name if c in chains else c for c in rule.exclude_chains))
    if rule.requires_membership:
        parts.append(f"with {rule.requires_membership.replace('_', ' ').title()}")
    if rule.payment_method == "apple_pay":
        parts.append("via Apple Pay")
    if rule.max_reward_usd:
        parts.append(f"up to ${rule.max_reward_usd:g} back")
    if rule.valid_until:
        parts.append(f"until {rule.valid_until:%b %-d}")
    return ", ".join(parts)


def hold_reason(rule: RewardRule, profile: UserProfile, chains: dict[str, Chain], today: date) -> str | None:
    """Why a grocery-relevant rule won't count for this user today (None = it counts)."""
    if rule.valid_from and today < rule.valid_from:
        return f"starts {rule.valid_from:%b %-d}"
    if rule.valid_until and today > rule.valid_until:
        return f"ended {rule.valid_until:%b %-d}"
    if rule.needs_activation and not rule.activated:
        return "needs activation in your card app; tell me in chat once it's activated"
    if rule.requires_membership and rule.requires_membership not in profile.memberships:
        return f"needs {rule.requires_membership.replace('_', ' ').title()}, which isn't in your profile"
    if rule.payment_method == "apple_pay":
        chain = chains.get(rule.chain_id or "")
        if chain is not None and chain.accepts_apple_pay is not True:
            return f"{chain.name} doesn't take Apple Pay (or it's unconfirmed)"
        if chain is None and not any(
            c.accepts_apple_pay is True
            and (rule.is_base or c.category == rule.merchant_category)
            and c.chain_id not in rule.exclude_chains
            for c in chains.values()
        ):
            return "counts only at stores confirmed to take Apple Pay"
    return None


_BASE_WORDS = re.compile(r"\b(all (other )?purchases|everything( else)?|everywhere|other purchases)\b", re.I)


def _covered_by_rules(b: CardBenefit, rules: Sequence[RewardRule]) -> bool:
    """Grocery/merchandise benefits, and the 'all other purchases' base rate, are shown via their rules."""
    if not rules:
        return False
    if b.applies_to == "groceries_or_merchandise":
        return True
    return any(r.is_base for r in rules) and bool(_BASE_WORDS.search(b.title))


def explain_card(
    profile: UserProfile, card: Card, chains: Sequence[Chain], today: date | None = None
) -> CardExplanation:
    today = today or date.today()
    by_id = {c.chain_id: c for c in chains}
    rules = [r for r in profile.reward_rules if r.card_id == card.card_id]
    out = CardExplanation(card=card, checked_on=card.rates_checked_on)
    for r in sorted(rules, key=lambda r: (-r.points_per_dollar, r.rule_id)):
        line = OfferLine(title=describe_rule(r, card, by_id), detail="", source=r.source, offer=r.offer)
        reason = hold_reason(r, profile, by_id, today)
        if reason:
            line.detail = reason
            out.on_hold.append(line)
        else:
            line.detail = "used when planning"
            out.used.append(line)
    for b in (b for b in profile.card_benefits if b.card_id == card.card_id):
        title = f"{b.title}: {b.rate}" + (f" ({b.condition})" if b.condition else "")
        if _covered_by_rules(b, rules):
            continue
        if b.eligibility == "new_accounts_only":
            out.ignored.append(OfferLine(title, "only for newly opened accounts", b.source, b.limited_time))
        elif b.eligibility == "targeted":
            out.ignored.append(
                OfferLine(
                    title, "shown only to some accounts; if it's in your card app, tell me", b.source, True
                )
            )
        elif b.channel == "online_only":
            out.ignored.append(
                OfferLine(title, "online orders only; trips are in-store", b.source, b.limited_time)
            )
        elif b.applies_to is None:
            out.ignored.append(
                OfferLine(title, "researched before categories were tracked; refresh rates", b.source)
            )
        elif b.applies_to != "groceries_or_merchandise":
            out.ignored.append(OfferLine(title, IGNORED_REASON[b.applies_to], b.source, b.limited_time))
        else:
            out.ignored.append(
                OfferLine(title, "no store rule could be confirmed from the sources", b.source)
            )
    return out
