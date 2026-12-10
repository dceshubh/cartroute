"""Card-offers research agents: every published earning feature of each card, with sources, in parallel.

    cards ──(one agent per card, run concurrently)──▶
        search LLM (web search tool) ──▶ research notes + cited URLs
        extract LLM (structured)     ──▶ benefits (ALL categories, for the user)
                                         + rules (planner-usable: chains / categories / base, with conditions)
        validate (code)              ──▶ grounded proposals; the user saves all, or unticks / corrects by chat

Grounding guardrails (code, not prompt): anything whose source URL the search did not actually cite is
dropped; rules must use known chain ids / categories / memberships; implausible rates are rejected.
Research text and web pages never reach the planner, only validated rows.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal
from urllib.parse import urlsplit

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import Runnable
from pydantic import BaseModel, Field, ValidationError

from cartroute.accounts.profile import UserProfile
from cartroute.agents.onboarding import KNOWN_MEMBERSHIPS, slug
from cartroute.domain.models import Card, CardBenefit, CardNetwork, Chain, RewardRule
from cartroute.observability import in_current_context, traced
from cartroute.solver.rules import MAX_PLAUSIBLE_REWARD_RATE


class BenefitCandidate(BaseModel):
    title: str = Field(
        description="What the rate applies to, e.g. 'Gas at Costco', 'Restaurants', 'Apple Pay'"
    )
    rate: str = Field(description="As published, e.g. '5% cash back', '3x points'")
    condition: str | None = Field(
        default=None, description="Caps, required payment method, membership, dates"
    )
    applies_to: Literal["groceries_or_merchandise", "gas", "restaurants", "travel", "other"] = Field(
        default="other",
        description="Kind of purchase: 'Gas at Costco' is 'gas'; groceries/stores are merchandise",
    )
    limited_time: bool = Field(
        default=False, description="True for promotions / rotating quarterly categories"
    )
    channel: Literal["in_store", "online_only", "any"] = Field(
        default="any", description="online_only for e.g. 'online grocery' (pickup/delivery)"
    )
    eligibility: Literal["all_cardholders", "new_accounts_only", "targeted"] = Field(
        default="all_cardholders",
        description="new_accounts_only for new-cardmember promotions; targeted for per-account offers",
    )
    valid_until: date | None = Field(default=None, description="End date of a limited-time offer, if stated")
    source_url: str = Field(description="URL (from the provided list) that states this")


class RuleCandidate(BaseModel):
    scope: Literal["chain", "category", "base"]
    applies_to: Literal["groceries_or_merchandise", "gas", "restaurants", "travel", "other"] = Field(
        description="What kind of purchase earns this rate. 'Gas at Costco' is 'gas', not merchandise."
    )
    chain_id: str | None = Field(default=None, description="Chain id from the list, when scope='chain'")
    category: str | None = Field(
        default=None, description="Merchant category from the list, when scope='category'"
    )
    points_per_dollar: float = Field(ge=0, description="Points or percent cash back per $1, e.g. 2 for 2%")
    exclude_chains: list[str] = Field(
        default=[], description="Chain ids the issuer excludes from this category"
    )
    requires_membership: str | None = Field(default=None, description="Membership id required, e.g. 'prime'")
    requires_apple_pay: bool = Field(
        default=False, description="True if the rate needs payment via Apple Pay"
    )
    limited_time: bool = Field(default=False, description="True for a promotion or rotating category")
    channel: Literal["in_store", "online_only", "any"] = Field(
        default="any",
        description="online_only if the rate is only for online/app orders (e.g. 'online grocery')",
    )
    eligibility: Literal["all_cardholders", "new_accounts_only", "targeted"] = Field(
        default="all_cardholders",
        description="new_accounts_only: new-cardmember promotions; targeted: shown to some accounts",
    )
    needs_activation: bool = Field(default=False, description="True if the cardholder must activate/enroll")
    max_reward_usd: float | None = Field(default=None, description="Cap on rewards from this offer, if any")
    valid_from: date | None = Field(default=None, description="Start date of a limited-time offer")
    valid_until: date | None = Field(default=None, description="End date if the rate is a limited-time offer")
    source_url: str = Field(description="URL (from the provided list) that states this rate")
    evidence: str = Field(description="Short quote or paraphrase from that page")


class CardResearch(BaseModel):
    network: Literal["visa", "mastercard", "amex", "discover", "unknown"] = "unknown"
    cents_per_point: float | None = Field(
        default=None, description="Only if the card earns points, not cash back"
    )
    benefits: list[BenefitCandidate] = Field(default=[], description="EVERY earning feature, any category")
    rules: list[RuleCandidate] = Field(
        default=[], description="Only rates usable at the listed grocery chains"
    )
    notes: str = ""


# Published point values sit around 0.5-2 cents; a page claiming more (e.g. "10 cents a point") would inflate
# every rule of the card. Out-of-range values are ignored and the card keeps its current point value.
PLAUSIBLE_CENTS_PER_POINT = (0.2, 2.5)
USER_OFFER_PREFIX = "user-offer-"  # offers the cardholder told us about (not findable by web research)
STALE_AFTER_DAYS = 7  # offers rotate monthly/quarterly; re-check rates at least weekly


def stale_cards(profile: UserProfile, today: date | None = None) -> list[Card]:
    """Cards whose rates were never researched or were checked more than STALE_AFTER_DAYS ago."""
    today = today or date.today()
    return [
        c
        for c in profile.cards
        if c.rates_checked_on is None or (today - c.rates_checked_on).days > STALE_AFTER_DAYS
    ]


@dataclass
class RuleProposal:
    rule: RewardRule
    evidence: str


@dataclass
class ResearchResult:
    card_id: str
    proposals: list[RuleProposal] = field(default_factory=list)
    benefits: list[CardBenefit] = field(default_factory=list)
    network: CardNetwork | None = None
    cents_per_point: float | None = None
    citations: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)  # human-readable reasons candidates were rejected
    error: str | None = None
    research_text: str = ""


def citations_from(message: BaseMessage) -> list[str]:
    """Collect URLs from citation annotations in a (Responses API) message, whatever the block format."""
    urls: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for ann in node.get("annotations", []) or []:
                if isinstance(ann, dict) and isinstance(ann.get("url"), str):
                    urls.append(ann["url"])
            for v in node.values():
                if isinstance(v, list | dict):
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(message.content)
    return list(dict.fromkeys(urls))  # de-duplicate, keep order


def _key(url: str) -> str:
    parts = urlsplit(url.strip())
    return f"{parts.netloc.lower().removeprefix('www.')}{parts.path.rstrip('/')}"


def research_prompt(
    card: Card, chains: Sequence[Chain], feedback: str | None = None, today: date | None = None
) -> str:
    names = ", ".join(c.name for c in chains)
    today = today or date.today()
    prompt = (
        f"List EVERY currently published rewards-earning feature of the US card '{card.name}': the base rate "
        "and every bonus category (groceries, gas, dining, travel, online, specific merchants), including "
        "conditions such as spending caps, required payment method (e.g. Apple Pay), required membership "
        "(e.g. Amazon Prime), or store-specific rates (e.g. gas at Costco). Also say whether warehouse clubs "
        f"and superstores count as grocery, and give any rate at these stores: {names}. State the card "
        "network and, if it earns points, the typical cash value per point. Prefer the issuer's own pages. "
        f"Today is {today.isoformat()}. ALSO list offers that are live now or start within 60 days: rotating "
        "quarterly bonus categories (and the current quarter's categories), limited-time issuer promotions, "
        "and publicly advertised merchant offers, each with start and end dates, any spending cap, and "
        "whether the cardholder must activate or enroll. Cite every rate and offer."
    )
    if feedback:
        prompt += (
            f"\nThe cardholder says the previous summary was wrong or incomplete: “{feedback}”. Check this."
        )
    return prompt


def extraction_prompt(chains: Sequence[Chain]) -> str:
    cats = sorted({c.category for c in chains})
    chain_list = ", ".join(f"{c.chain_id} ({c.name}, category {c.category})" for c in chains)
    mems = ", ".join(KNOWN_MEMBERSHIPS)
    return (
        "Convert the research notes into structured data. Use ONLY facts stated in the notes, and for each "
        "item give the source_url exactly as it appears in the provided URL list. Do not guess.\n"
        "benefits: every earning feature of the card, in any category, with its condition.\n"
        "rules: only rates for buying groceries/merchandise at these chains, as chain / category / base "
        "rules. "
        "Never turn gas, fuel, restaurant or travel rates into store rules (e.g. 'gas at Costco' is NOT a "
        "Costco rule).\n"
        f"Chain ids: {chain_list}.\nMerchant categories: {', '.join(cats)}.\nMembership ids: {mems}.\n"
        "A grocery bonus that excludes warehouse clubs and superstores is scope='category', "
        "category='grocery', with those chain ids in exclude_chains. A rate that requires paying with Apple "
        "Pay sets requires_apple_pay=true; a rate that requires Prime sets requires_membership='prime'.\n"
        "Every benefit gets applies_to (what kind of purchase earns it); a base rate on all other purchases "
        "is groceries_or_merchandise. Rules are for IN-STORE grocery trips: a rate only for online "
        "orders (e.g. "
        "'online grocery' pickup/delivery) is channel=online_only, never an in-store grocery rule. "
        "Promotions "
        "only for newly opened accounts are eligibility=new_accounts_only; offers shown only to some "
        "accounts "
        "(e.g. Chase Offers examples) are eligibility=targeted. Limited-time offers and rotating "
        "categories set limited_time=true with valid_from / valid_until when stated, needs_activation when "
        "the cardholder must activate, and max_reward_usd for a reward cap (convert a spend cap: 5% on up "
        "to $1,500 = max_reward_usd 75). Never invent dates or caps."
    )


@traced("research.card_agent")
def research_card(
    card: Card,
    chains: Sequence[Chain],
    search_llm: Runnable,
    extract_llm: BaseChatModel,
    feedback: str | None = None,
    today: date | None = None,
) -> ResearchResult:
    today = today or date.today()
    reply = search_llm.invoke([HumanMessage(research_prompt(card, chains, feedback, today))])
    text = getattr(reply, "text", "") or ""
    cites = citations_from(reply)
    result = ResearchResult(card_id=card.card_id, citations=cites, research_text=text)
    if not cites:
        result.dropped.append("the search returned no cited sources, so nothing can be verified")
        return result
    url_list = "\n".join(f"- {u}" for u in cites)
    raw = extract_llm.with_structured_output(CardResearch).invoke(
        [
            SystemMessage(extraction_prompt(chains)),
            HumanMessage(f"Card: {card.name}\n\nResearch notes:\n{text}\n\nCited URLs:\n{url_list}"),
        ]
    )
    research = raw if isinstance(raw, CardResearch) else CardResearch.model_validate(raw)
    result.network = None if research.network == "unknown" else CardNetwork(research.network)
    research, cpp_note = checked_point_value(research)
    result.cents_per_point = research.cents_per_point
    result.proposals, result.dropped = validate_candidates(card, research, cites, chains, today)
    result.dropped += cpp_note
    benefits, dropped_benefits = validate_benefits(card, research, cites, today, research.cents_per_point)
    result.benefits = benefits
    result.dropped += dropped_benefits
    return result


@traced("research.all_cards_parallel")
def research_cards(
    cards: Sequence[Card],
    chains: Sequence[Chain],
    search_llm: Runnable,
    extract_llm: BaseChatModel,
    feedback: dict[str, str] | None = None,
    max_workers: int = 6,
) -> dict[str, ResearchResult]:
    """Research several cards concurrently (one agent per card). A failure affects only that card."""
    feedback = feedback or {}

    def one(card: Card) -> ResearchResult:
        try:
            return research_card(card, chains, search_llm, extract_llm, feedback.get(card.card_id))
        except Exception as e:  # network / provider errors are reported per card
            return ResearchResult(card_id=card.card_id, error=f"{type(e).__name__}: {e}"[:300])

    if not cards:
        return {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(cards))) as pool:
        return {r.card_id: r for r in pool.map(in_current_context(one), cards)}


def checked_point_value(research: CardResearch) -> tuple[CardResearch, list[str]]:
    """Drop an implausible cents-per-point value (injection or extraction error); say why."""
    cpp = research.cents_per_point
    lo, hi = PLAUSIBLE_CENTS_PER_POINT
    if cpp is None or lo <= cpp <= hi:
        return research, []
    note = (
        f"point value {cpp:g}¢ is outside the plausible {lo:g}-{hi:g}¢ range; kept the card's current value"
    )
    return research.model_copy(update={"cents_per_point": None}), [note]


_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_MULTIPLIER = re.compile(r"(\d+(?:\.\d+)?)\s*(?:x|×|points?\b|pts?\b|miles?\b)", re.IGNORECASE)


def benefit_rate_percent(rate: str, cents_per_point: float = 1.0) -> float | None:
    """Cash-equivalent % a benefit's published rate states ('5% cash back' → 5, '4X points' at 1¢ → 4)."""
    pct = [float(x) for x in _PERCENT.findall(rate)]
    if pct:
        return max(pct)
    mult = [float(x) for x in _MULTIPLIER.findall(rate)]
    return max(mult) * cents_per_point if mult else None


def validate_benefits(
    card: Card,
    research: CardResearch,
    citations: Iterable[str],
    today: date | None = None,
    cents_per_point: float | None = None,
) -> tuple[list[CardBenefit], list[str]]:
    """Benefits are display-only, but they are saved to the profile and shown as facts: same grounding and
    plausibility cap as planner rules."""
    today = today or date.today()
    cpp = cents_per_point or card.cents_per_point
    cited = {_key(u): u for u in citations}
    out: list[CardBenefit] = []
    dropped: list[str] = []
    seen: set[tuple[str, str]] = set()
    for b in research.benefits:
        if _key(b.source_url) not in cited:
            dropped.append(f"benefit '{b.title}: {b.rate}': source was not among the cited pages")
            continue
        if b.valid_until and b.valid_until < today:
            dropped.append(f"benefit '{b.title}: {b.rate}': offer ended {b.valid_until.isoformat()}")
            continue
        pct = benefit_rate_percent(b.rate, cpp)
        if pct is not None and pct / 100 > MAX_PLAUSIBLE_REWARD_RATE:
            dropped.append(f"benefit '{b.title}: {b.rate}': implausible rate ({pct:.1f}%)")
            continue
        k = (b.title.strip().lower(), b.rate.strip().lower())
        if k in seen:
            continue
        seen.add(k)
        out.append(
            CardBenefit(
                card_id=card.card_id,
                title=b.title.strip(),
                rate=b.rate.strip(),
                condition=b.condition or None,
                applies_to=b.applies_to,
                limited_time=b.limited_time,
                valid_until=b.valid_until,
                channel=b.channel,
                eligibility=b.eligibility,
                source=cited[_key(b.source_url)],
            )
        )
    return out, dropped


def validate_candidates(
    card: Card,
    research: CardResearch,
    citations: Iterable[str],
    chains: Sequence[Chain],
    today: date | None = None,
) -> tuple[list[RuleProposal], list[str]]:
    today = today or date.today()
    cited = {_key(u): u for u in citations}
    chain_ids = {c.chain_id for c in chains}
    categories = {c.category for c in chains}
    cpp = research.cents_per_point or card.cents_per_point
    out: list[RuleProposal] = []
    dropped: list[str] = []
    seen: set[str] = set()
    for i, c in enumerate(research.rules):
        where = c.chain_id if c.scope == "chain" else c.category if c.scope == "category" else "base"
        label = f"{c.points_per_dollar:g}x at {where}"
        if _key(c.source_url) not in cited:
            dropped.append(f"{label}: source {c.source_url} was not among the cited pages")
            continue
        if c.scope == "chain" and c.chain_id not in chain_ids:
            dropped.append(f"{label}: unknown chain")
            continue
        if c.scope == "category" and c.category not in categories:
            dropped.append(f"{label}: category not used by any supported chain")
            continue
        if c.requires_membership and c.requires_membership not in KNOWN_MEMBERSHIPS:
            dropped.append(f"{label}: unknown membership '{c.requires_membership}'")
            continue
        if c.channel == "online_only":
            dropped.append(f"{label}: online orders only; trips are planned for in-store shopping")
            continue
        if c.eligibility == "new_accounts_only":
            dropped.append(f"{label}: only for newly opened accounts")
            continue
        if c.applies_to != "groceries_or_merchandise":
            dropped.append(f"{label}: applies to {c.applies_to.replace('_', ' ')}, not the grocery basket")
            continue
        if c.valid_until and c.valid_until < today:
            dropped.append(f"{label}: offer ended {c.valid_until.isoformat()}")
            continue
        if c.points_per_dollar * cpp / 100 > MAX_PLAUSIBLE_REWARD_RATE:
            dropped.append(f"{label}: implausible rate ({c.points_per_dollar * cpp:.1f}%)")
            continue
        suffix = (
            ("-applepay" if c.requires_apple_pay else "")
            + (f"-with-{c.requires_membership}" if c.requires_membership else "")
            # Any dated rate gets its own id, so it can never replace (and outlive) the standing rate.
            + (f"-until-{c.valid_until.isoformat()}" if c.valid_until else "")
            + ("-offer" if c.limited_time else "")
        )
        rule_id = f"{card.card_id}-{c.scope}-{slug(where or 'base')}{suffix}"
        if rule_id in seen:
            dropped.append(f"{label}: duplicate of an earlier rule")
            continue
        try:
            rule = RewardRule(
                rule_id=rule_id,
                card_id=card.card_id,
                points_per_dollar=c.points_per_dollar,
                chain_id=c.chain_id if c.scope == "chain" else None,
                merchant_category=c.category if c.scope == "category" else None,
                is_base=c.scope == "base",
                exclude_chains=tuple(x for x in c.exclude_chains if x in chain_ids),
                requires_membership=c.requires_membership or None,
                payment_method="apple_pay" if c.requires_apple_pay else None,
                offer=c.limited_time or c.eligibility == "targeted",
                needs_activation=c.needs_activation or c.eligibility == "targeted",
                max_reward_usd=c.max_reward_usd if c.max_reward_usd and c.max_reward_usd > 0 else None,
                valid_from=c.valid_from,
                valid_until=c.valid_until,
                source=cited[_key(c.source_url)],
            )
        except ValidationError as e:
            dropped.append(f"{label}: {e.errors()[0]['msg']} (candidate {i})")
            continue
        seen.add(rule_id)
        out.append(RuleProposal(rule=rule, evidence=c.evidence[:300]))
    return out, dropped


def apply_rules(
    profile: UserProfile,
    card_id: str,
    rules: Sequence[RewardRule],
    source: str,
    network: CardNetwork | None = None,
    cents_per_point: float | None = None,
    benefits: Sequence[CardBenefit] = (),
    today: date | None = None,
) -> UserProfile:
    """Replace a card's researched rules and benefits with the user-confirmed set.

    Offers the user added themselves (rule ids starting with USER_OFFER_PREFIX, e.g. a targeted Chase Offer)
    are kept: research can't see those. Records when the card's rates were checked.
    """
    if card_id not in {c.card_id for c in profile.cards}:
        raise ValueError(f"unknown card {card_id}")
    update: dict[str, Any] = {"rates_checked_on": today or date.today()}
    update |= {k: v for k, v in (("network", network), ("cents_per_point", cents_per_point)) if v}
    cards = tuple(c.model_copy(update=update) if c.card_id == card_id else c for c in profile.cards)
    old = next(c for c in profile.cards if c.card_id == card_id)
    scale = old.cents_per_point / update.get("cents_per_point", old.cents_per_point)
    # User offers are percentages stored as points: keep their cash value if the point value changes.
    kept_rules = tuple(
        r if r.card_id != card_id else r.model_copy(update={"points_per_dollar": r.points_per_dollar * scale})
        for r in profile.reward_rules
        if r.card_id != card_id or r.rule_id.startswith(USER_OFFER_PREFIX)
    )
    kept_benefits = tuple(b for b in profile.card_benefits if b.card_id != card_id)
    summary = f"Set {len(rules)} reward rule(s) and {len(benefits)} benefit(s) for {card_id}"
    return profile.with_event(
        "set_reward_rules",
        summary,
        source,
        cards=cards,
        reward_rules=kept_rules + tuple(rules),
        card_benefits=kept_benefits + tuple(benefits),
    )


def research_to_json(r: ResearchResult) -> str:
    """Serialise a research result so it can wait (e.g. from the scheduler) for the user's review."""
    return json.dumps(
        {
            "card_id": r.card_id,
            "proposals": [
                {"rule": p.rule.model_dump(mode="json"), "evidence": p.evidence} for p in r.proposals
            ],
            "benefits": [b.model_dump(mode="json") for b in r.benefits],
            "network": r.network.value if r.network else None,
            "cents_per_point": r.cents_per_point,
            "citations": r.citations,
            "dropped": r.dropped,
            "error": r.error,
        }
    )


def research_from_json(text: str) -> ResearchResult:
    d = json.loads(text)
    return ResearchResult(
        card_id=d["card_id"],
        proposals=[RuleProposal(RewardRule(**p["rule"]), p["evidence"]) for p in d["proposals"]],
        benefits=[CardBenefit(**b) for b in d["benefits"]],
        network=CardNetwork(d["network"]) if d["network"] else None,
        cents_per_point=d["cents_per_point"],
        citations=d["citations"],
        dropped=d["dropped"],
        error=d["error"],
    )
