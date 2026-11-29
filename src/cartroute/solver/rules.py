"""Deterministic rules: which cards a store accepts, what they earn there, and the effective shelf price.

The LLM never computes any of this (AGENTS.md → "The LLM never does the arithmetic").
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from cartroute.domain.models import Card, CardType, Chain, PriceObservation, RewardRule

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


def reward_rate(card: Card, chain: Chain, rules: Iterable[RewardRule], on: date) -> float:
    """Cash-equivalent reward rate (fraction of spend) for `card` at `chain` on date `on`.

    A rule applies if it is valid on `on` and either names this chain, names the chain's
    merchant category (and does not exclude this chain), or is the card's base rule.
    When several apply, the highest value wins (issuers pay the best matching category).
    Validity dates are inclusive. Raises ImplausibleRewardRate above MAX_PLAUSIBLE_REWARD_RATE.
    """
    best = 0.0
    for r in rules:
        if r.card_id != card.card_id or not r.is_valid_on(on):
            continue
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
            best = max(best, rate)
    return best


def best_card(
    chain: Chain, cards: Iterable[Card], rules: Iterable[RewardRule], on: date
) -> tuple[str | None, float]:
    """Highest-earning accepted card at `chain` (ties break on card_id); (None, 0.0) if none is accepted."""
    rules = list(rules)
    best_id: str | None = None
    best_rate = -1.0
    for card in sorted(cards, key=lambda c: c.card_id):
        if not card_accepted(card, chain):
            continue
        rate = reward_rate(card, chain, rules, on)
        if rate > best_rate + 1e-12:
            best_id, best_rate = card.card_id, rate
    return (best_id, best_rate) if best_id is not None else (None, 0.0)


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
