"""Deterministic rules: which cards a store accepts, what they earn there, and the effective shelf price.

The LLM never computes any of this (AGENTS.md → "The LLM never does the arithmetic").
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from cartroute.domain.models import Card, CardType, Chain, Perk, PriceObservation, RewardRule

# Above this a configured rate is almost certainly a data-entry error (e.g. 80 pts/$ instead of 8).
MAX_PLAUSIBLE_REWARD_RATE = 0.15


class ImplausibleRewardRate(ValueError):
    pass


def card_accepted(card: Card, chain: Chain) -> bool:
    if card.card_type is CardType.DEBIT:
        return chain.accepts_debit
    if chain.accepted_credit_networks is None:
        return True
    return card.network in chain.accepted_credit_networks


def reward_rate(
    card: Card, chain: Chain, rules: Iterable[RewardRule], on: date, memberships: frozenset[str] = frozenset()
) -> float:
    return reward_detail(card, chain, rules, on, memberships)[0]


def applicable_rates(
    card: Card, chain: Chain, rules: Iterable[RewardRule], on: date, memberships: frozenset[str] = frozenset()
) -> list[tuple[float, RewardRule]]:
    """Every rule of `card` that pays at `chain` on `on`, as (cash-equivalent rate, rule).

    A rule applies if it is valid on `on` (inclusive dates), is activated when it needs activation, its
    membership is held, Apple Pay is confirmed when required, and it names this chain, the chain's merchant
    category (without excluding the chain), or is the card's base rule. Raises ImplausibleRewardRate above
    MAX_PLAUSIBLE_REWARD_RATE.
    """
    out: list[tuple[float, RewardRule]] = []
    for r in rules:
        if r.card_id != card.card_id or not r.is_valid_on(on):
            continue
        if r.needs_activation and not r.activated:
            continue  # e.g. a Chase Offer the user hasn't activated
        if r.requires_membership is not None and r.requires_membership not in memberships:
            continue
        if r.payment_method == "apple_pay" and chain.accepts_apple_pay is not True:
            continue  # unknown or no Apple Pay at this chain: don't count on the bonus
        applies = (
            (r.chain_id is not None and r.chain_id == chain.chain_id)
            or (
                r.merchant_category is not None
                and r.merchant_category == chain.category
                and chain.chain_id not in r.exclude_chains
            )
            or r.is_base
        )
        if applies:
            rate = r.points_per_dollar * card.cents_per_point / 100.0
            if rate > MAX_PLAUSIBLE_REWARD_RATE:
                raise ImplausibleRewardRate(
                    f"rule {r.rule_id} gives {rate:.1%} back on card {card.card_id}; "
                    "check points_per_dollar and cents_per_point"
                )
            out.append((rate, r))
    return out


def reward_detail(
    card: Card, chain: Chain, rules: Iterable[RewardRule], on: date, memberships: frozenset[str] = frozenset()
) -> tuple[float, RewardRule | None]:
    """Highest reward rate for `card` at `chain` and the rule that pays it (issuers pay the best matching
    category). On equal rates an uncapped rule wins over a capped one."""
    found = applicable_rates(card, chain, rules, on, memberships)
    if not found:
        return 0.0, None
    rate, rule = max(found, key=lambda x: (round(x[0], 12), x[1].max_reward_usd is None))
    return rate, rule


def capped_payout(
    chain: Chain,
    cards: Iterable[Card],
    rules: Iterable[RewardRule],
    on: date,
    memberships: frozenset[str],
    spend: float,
    used_caps: dict[str, float],
) -> tuple[str | None, float, RewardRule | None, float]:
    """Best card for a known `spend` at one stop, honouring offer caps across the whole trip.

    `used_caps` (rule_id → rewards already paid by that capped rule on earlier stops) is updated in place.
    Returns (card_id, rate, rule, reward in dollars, rounded to cents). Without caps this picks the same card
    as best_card.
    """
    rules = list(rules)
    best: tuple[str | None, float, RewardRule | None, float] = (None, 0.0, None, -1.0)
    for card in sorted(cards, key=lambda c: c.card_id):
        if not card_accepted(card, chain):
            continue
        options = applicable_rates(card, chain, rules, on, memberships) or [(0.0, None)]
        for rate, rule in options:
            value = round(spend * rate, 2)
            if rule is not None and rule.max_reward_usd is not None:
                value = min(value, round(max(0.0, rule.max_reward_usd - used_caps.get(rule.rule_id, 0.0)), 2))
            if value > best[3] + 1e-9:
                best = (card.card_id, rate, rule, value)
    card_id, rate, rule, value = best
    if card_id is None:
        return None, 0.0, None, 0.0
    if rule is not None and rule.max_reward_usd is not None:
        used_caps[rule.rule_id] = used_caps.get(rule.rule_id, 0.0) + value
    return card_id, rate, rule, value


def best_card(
    chain: Chain,
    cards: Iterable[Card],
    rules: Iterable[RewardRule],
    on: date,
    memberships: frozenset[str] = frozenset(),
) -> tuple[str | None, float]:
    """Highest-earning accepted card at `chain` (ties break on card_id); (None, 0.0) if none is accepted."""
    card_id, rate, _ = best_card_detail(chain, cards, rules, on, memberships)
    return card_id, rate


def best_card_detail(
    chain: Chain,
    cards: Iterable[Card],
    rules: Iterable[RewardRule],
    on: date,
    memberships: frozenset[str] = frozenset(),
) -> tuple[str | None, float, RewardRule | None]:
    """best_card plus the rule that earns its rate (None for a card with no matching rule)."""
    rules = list(rules)
    best_id: str | None = None
    best_rate = -1.0
    best_rule: RewardRule | None = None
    for card in sorted(cards, key=lambda c: c.card_id):
        if not card_accepted(card, chain):
            continue
        rate, rule = reward_detail(card, chain, rules, on, memberships)
        if rate > best_rate + 1e-12:
            best_id, best_rate, best_rule = card.card_id, rate, rule
    return (best_id, best_rate, best_rule) if best_id is not None else (None, 0.0, None)


def effective_pack_price(obs: PriceObservation, memberships: frozenset[str], on: date | None = None) -> float:
    """Lowest price the shopper can actually pay for this pack: shelf, promo (if still valid on `on`),
    or member price (if the membership is held)."""
    candidates = [obs.price]
    if obs.promo_price is not None and (
        on is None or obs.promo_valid_until is None or on <= obs.promo_valid_until
    ):
        candidates.append(obs.promo_price)
    if obs.member_price is not None and obs.member_program in memberships:
        candidates.append(obs.member_price)
    return min(candidates)


def can_shop_at(chain: Chain, memberships: frozenset[str]) -> bool:
    return chain.membership_required is None or chain.membership_required in memberships


def best_perk(
    chain: Chain, perks: Iterable[Perk], memberships: frozenset[str], on: date
) -> tuple[str | None, float]:
    """Largest valid perk at `chain` as (perk_id, fraction). Perks do not stack (see Perk docstring)."""
    best_id: str | None = None
    best = 0.0
    for p in sorted(perks, key=lambda p: p.perk_id):
        if p.chain_id != chain.chain_id or not p.is_valid_on(on):
            continue
        if p.requires_membership is not None and p.requires_membership not in memberships:
            continue
        if p.percent_off / 100.0 > best + 1e-12:
            best_id, best = p.perk_id, p.percent_off / 100.0
    return best_id, best
