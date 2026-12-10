"""Conversational onboarding: free text → structured facts → validated proposals → user-confirmed profile.

    user text + current profile ──LLM (structured output)──▶ ProfileExtraction   (what the user said)
                                ──propose_changes (code)──▶ [Proposal]           (validated, geocoded)
                                ──user confirms in UI────▶ apply_proposals      (profile + audit event)

Works for first-time setup and for later updates ("I cancelled Costco", "my discount is now 15%").
The LLM never writes to the profile directly; every change, including removals, is a proposal the user
accepts.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field

from cartroute.accounts.profile import UserProfile
from cartroute.data.discovery import map_chain
from cartroute.domain.models import Card, CardNetwork, CardType, Chain, Perk, RewardRule
from cartroute.observability import traced
from cartroute.security import CARD_MASK, CARD_RE, contains_card_number, redact_text

KNOWN_MEMBERSHIPS: dict[str, str] = {
    "costco": "Costco membership",
    "prime": "Amazon Prime",
    "walmart_plus": "Walmart+",
    "target_circle": "Target Circle",
    "safeway_for_u": "Safeway for U",
    "kroger_plus": "Kroger Plus (QFC / Fred Meyer rewards)",
}


# --- what the LLM returns -------------------------------------------------------------------------


class CardMention(BaseModel):
    name: str = Field(description="Card name as the user said it, e.g. 'Costco Anywhere Visa'")
    issuer: str | None = Field(default=None, description="Bank, if stated or part of the card name")
    network: Literal["visa", "mastercard", "amex", "discover", "unknown"] = Field(
        description="Only if stated or part of the card's name (e.g. '... Visa'); otherwise 'unknown'"
    )
    card_type: Literal["credit", "debit"] = "credit"
    existing_card_id: str | None = Field(
        default=None, description="If this is a card already in the current profile, that card's id"
    )


class PerkMention(BaseModel):
    store: str = Field(description="Store or chain the discount applies at, as the user said it")
    chain_id: str | None = Field(default=None, description="Matching chain id from the provided list, if any")
    percent_off: float | None = Field(default=None, description="Only if the user stated the percentage")
    reason: str = Field(description="Why they get it, e.g. 'employee discount'")


class OfferMention(BaseModel):
    """A card offer the user tells us about, e.g. a targeted Chase Offer that web research can't see."""

    card: str = Field(description="Card name or id from the current profile")
    store: str = Field(description="Store or chain the offer is for")
    percent_back: float | None = Field(default=None, description="Percent back or off, only if stated")
    max_reward_usd: float | None = Field(default=None, description="Cap on the reward in dollars, if stated")
    valid_until: date | None = Field(default=None, description="End date, if stated (YYYY-MM-DD)")
    activated: bool = Field(default=True, description="False only if the user says it isn't activated yet")


class CardFeedback(BaseModel):
    card_id: str = Field(description="Card id from the current profile")
    feedback: str = Field(description="What the user says is wrong or missing, in their words")


class ProfileExtraction(BaseModel):
    cards: list[CardMention] = []
    memberships: list[str] = Field(default=[], description="Membership ids from the provided list")
    perks: list[PerkMention] = []
    home: str | None = Field(default=None, description="ZIP code or address of home, if given")
    radius_miles: float | None = None
    max_stops: int | None = None
    remove_cards: list[str] = Field(default=[], description="Card ids (from the current profile) to remove")
    remove_memberships: list[str] = Field(default=[], description="Membership ids the user no longer has")
    remove_perks: list[str] = Field(
        default=[], description="Chain ids whose store discount should be removed"
    )
    offers: list[OfferMention] = Field(
        default=[], description="Card offers the user reports (targeted offers, activated promotions)"
    )
    card_feedback: list[CardFeedback] = Field(
        default=[], description="Corrections the user gives about a saved card's reward rates"
    )
    questions: list[str] = Field(
        default=[], description="Short questions about anything ambiguous or missing"
    )


def profile_summary(profile: UserProfile | None) -> str:
    if profile is None:
        return "Current profile: empty."
    cards = ", ".join(f"{c.card_id} ({c.name})" for c in profile.cards) or "none"
    perks = ", ".join(f"{p.chain_id} {p.percent_off:g}% ({p.name})" for p in profile.perks) or "none"
    return (
        f"Current profile: cards: {cards}; memberships: {', '.join(profile.memberships) or 'none'}; "
        f"store discounts: {perks}; home: {profile.home_label or 'not set'}; "
        f"radius {profile.radius_miles:g} mi; max stops {profile.max_stops}."
    )


def system_prompt(chains: Sequence[Chain], profile: UserProfile | None = None) -> str:
    chain_list = ", ".join(f"{c.chain_id} ({c.name})" for c in chains)
    mem_list = ", ".join(f"{k} ({v})" for k, v in KNOWN_MEMBERSHIPS.items())
    return (
        "You help a shopper set up and update a grocery-planning profile. Extract ONLY facts the user states "
        "about their payment cards, memberships, store discounts, home location and trip preferences, "
        "including things to REMOVE (a cancelled card or membership) and CHANGES (a new discount percentage "
        "is simply the store discount again with the new number).\n"
        f"{profile_summary(profile)}\n"
        "Rules:\n"
        "- Never invent numbers. If a discount percentage or a card's network is not stated (and is not part "
        "of the card's name), leave it empty / 'unknown' and add a short question instead.\n"
        "- Do not describe card reward rates; those are researched separately with sources.\n"
        f"- Chain ids: {chain_list}.\n"
        f"- Membership ids: {mem_list}. Use these ids; skip memberships not in the list.\n"
        "- An employee discount is a perk (a store discount), not a membership.\n"
        "- For removals use the ids shown in the current profile; only remove what the user clearly asks.\n"
        "- If the user mentions a card, membership or discount that is already in the current profile, set "
        "existing_card_id for that card and do NOT ask questions about facts already in the profile.\n"
        "- If the user corrects a card's reward rates (e.g. 'the Costco card also gives 5% on gas'), put "
        "it in card_feedback with that card's id; rates are re-researched from the issuer's site.\n"
        "- If the user reports a card offer (e.g. 'my Chase app has 10% back at Safeway up to $5 until "
        "Dec 31'), put it in offers. Never invent percentages, caps or dates.\n"
        "- If the user says you missed something earlier, extract it from the earlier messages now."
    )


def _context(history: Sequence[tuple[str, str]], pending: Sequence[str]) -> str:
    lines = []
    if history:
        lines.append("Recent conversation (oldest first):")
        lines += [f"{role}: {content[:600]}" for role, content in history[-8:]]
    if pending:
        lines.append("Changes already proposed and awaiting the user's confirmation (do not repeat them):")
        lines += [f"- {p}" for p in pending]
    return "\n".join(lines)


@traced("onboarding.extract")
def extract(
    text: str,
    chains: Sequence[Chain],
    llm: BaseChatModel,
    profile: UserProfile | None = None,
    history: Sequence[tuple[str, str]] = (),
    pending: Sequence[str] = (),
) -> ProfileExtraction:
    """Extract facts from the newest message, using recent turns so follow-ups ("you forgot X") work."""
    system = system_prompt(chains, profile)
    ctx = _context(history, pending)
    if ctx:
        system += "\n\n" + ctx
    result = llm.with_structured_output(ProfileExtraction).invoke([SystemMessage(system), HumanMessage(text)])
    if not isinstance(result, ProfileExtraction):  # some providers return dicts
        result = ProfileExtraction.model_validate(result)
    return result


CHECK_PROMPT = (
    "You check another assistant's work. Compare the user's message with the extracted facts and return "
    "ONLY facts the user clearly stated that are MISSING from the extraction (cards, memberships, store "
    "discounts, home, trip preferences, removals). Return an empty result if nothing is missing. Never "
    "invent facts."
)


@traced("onboarding.completeness_check")
def find_missed(
    text: str, extraction: ProfileExtraction, chains: Sequence[Chain], llm: BaseChatModel
) -> ProfileExtraction:
    """Completeness check: a second pass that lists anything the first extraction left out."""
    system = CHECK_PROMPT + "\n" + system_prompt(chains).split("Rules:", 1)[1]
    extracted = extraction.model_dump_json(exclude_defaults=True)
    human = f"User message:\n{text}\n\nExtracted so far (JSON):\n{extracted}"
    result = llm.with_structured_output(ProfileExtraction).invoke(
        [SystemMessage(system), HumanMessage(human)]
    )
    return result if isinstance(result, ProfileExtraction) else ProfileExtraction.model_validate(result)


def merge_extractions(a: ProfileExtraction, b: ProfileExtraction) -> ProfileExtraction:
    """Union of two extractions; on conflicts the first (primary) extraction wins."""
    cards = list(a.cards) + [c for c in b.cards if slug(c.name) not in {slug(x.name) for x in a.cards}]
    have_perks = {(p.chain_id or slug(p.store)) for p in a.perks}
    perks = list(a.perks) + [p for p in b.perks if (p.chain_id or slug(p.store)) not in have_perks]

    def union(x: list[str], y: list[str]) -> list[str]:
        return list(dict.fromkeys([*x, *y]))

    return ProfileExtraction(
        cards=cards,
        memberships=union(a.memberships, b.memberships),
        perks=perks,
        home=a.home or b.home,
        radius_miles=a.radius_miles or b.radius_miles,
        max_stops=a.max_stops or b.max_stops,
        remove_cards=union(a.remove_cards, b.remove_cards),
        remove_memberships=union(a.remove_memberships, b.remove_memberships),
        remove_perks=union(a.remove_perks, b.remove_perks),
        offers=list(a.offers)
        + [
            o
            for o in b.offers
            if (slug(o.card), slug(o.store)) not in {(slug(x.card), slug(x.store)) for x in a.offers}
        ],
        card_feedback=list(a.card_feedback)
        + [f for f in b.card_feedback if f.card_id not in {x.card_id for x in a.card_feedback}],
        questions=union(a.questions, b.questions),
    )


# --- validated proposals (deterministic) ----------------------------------------------------------

ProposalKind = Literal[
    "add_card",
    "add_membership",
    "add_perk",
    "set_home",
    "set_preferences",
    "remove_card",
    "remove_membership",
    "remove_perk",
    "add_offer",
]


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: ProposalKind
    summary: str
    payload: dict[str, Any]
    needs: str | None = None  # what the user must still provide before this can be applied


Geocoder = Callable[[str], tuple[float, float, str] | None]  # query → (lat, lon, label)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48] or "item"


_CARD_STOPWORDS = {"card", "credit", "debit", "the", "my", "by", "from", "bank", "and", "rewards", "a", "an"}


def card_tokens(name: str) -> frozenset[str]:
    return frozenset(w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _CARD_STOPWORDS)


def find_existing_card(name: str, cards: Sequence[Card]) -> Card | None:
    """Same card under a different spelling? 'Amazon Prime visa card' = 'Amazon Prime Visa' = 'Prime Visa'.

    Matches when the meaningful words are equal, or one set contains the other and the smaller set has at
    least two words (so 'Visa' alone never matches every Visa card).
    """
    t = card_tokens(name)
    for c in cards:
        if same_card(t, card_tokens(c.name)):
            return c
    return None


# Issuer, network or co-brand filler words: leaving them out still names the same card.
_ISSUER_WORDS = {
    "amazon",
    "anywhere",
    "visa",
    "mastercard",
    "amex",
    "american",
    "express",
    "discover",
    "chase",
    "citi",
    "citibank",
    "capital",
    "one",
    "wells",
    "fargo",
    "bofa",
    "synchrony",
    "barclays",
    "us",
}


def same_card(t: frozenset[str], u: frozenset[str]) -> bool:
    """Same product words once issuer/network/co-brand words are removed.

    'Prime Visa' = 'Amazon Prime Visa'; 'Costco Citi card' = 'Costco Anywhere Visa';
    'Chase Freedom Flex' ≠ 'Chase Freedom'; 'Amazon Visa' and 'Capital One' are too generic to match.
    """
    core_t, core_u = t - _ISSUER_WORDS, u - _ISSUER_WORDS
    return t == u or (bool(core_t) and core_t == core_u)


def _mentions_known_fact(question: str, profile: UserProfile) -> bool:
    q = card_tokens(question)
    for c in profile.cards:
        u = card_tokens(c.name)
        # The saved card is named in the question, and no other product word follows it (e.g. "Flex").
        if len(u) >= 2 and u <= q and not _names_other_card(q, u):
            return True
    return False


def _names_other_card(q: frozenset[str], saved: frozenset[str]) -> bool:
    """Does the question name a longer card than the saved one ('Chase Freedom Flex' vs 'Chase Freedom')?"""
    longer = {
        "flex",
        "unlimited",
        "preferred",
        "reserve",
        "plus",
        "premier",
        "gold",
        "platinum",
        "blue",
        "cash",
        "savor",
        "venture",
        "quicksilver",
        "customized",
        "custom",
        "double",
        "active",
    }
    return bool((q & longer) - saved)


def strip_card_numbers(ext: ProfileExtraction) -> tuple[ProfileExtraction, list[str]]:
    """Card data is metadata only (AGENTS.md). A card mention that carries a card number is dropped (the user
    can add it again by name); a number anywhere else in the extraction is masked."""
    notes: list[str] = []
    cards = []
    for c in ext.cards:
        if contains_card_number(f"{c.name} {c.issuer or ''}"):
            notes.append(
                f"CartRoute never stores card numbers, so I left out '{redact_text(c.name)}'. "
                "Tell me the card by its name only (e.g. 'Chase Sapphire Preferred')."
            )
        else:
            cards.append(c)
    data = ext.model_copy(update={"cards": cards}).model_dump(mode="json")

    def mask(v: Any) -> Any:
        if isinstance(v, str):
            return CARD_RE.sub(CARD_MASK, v)
        if isinstance(v, list):
            return [mask(x) for x in v]
        if isinstance(v, dict):
            return {k: mask(x) for k, x in v.items()}
        return v

    return ProfileExtraction.model_validate(mask(data)), notes


def propose_changes(
    ext: ProfileExtraction,
    profile: UserProfile,
    chains: Sequence[Chain],
    geocode: Geocoder | None = None,
) -> tuple[list[Proposal], list[str], list[str]]:
    """Turn an extraction into proposals the user can accept.

    Returns (proposals, questions, notes): questions need an answer from the user; notes are FYI.
    """
    ext, notes = strip_card_numbers(ext)
    proposals: list[Proposal] = []
    questions: list[str] = [q for q in ext.questions if not _mentions_known_fact(q, profile)]
    chain_by_id = {c.chain_id: c for c in chains}

    for cm in ext.cards:
        card_id = slug(cm.name)
        known = {c.card_id: c for c in profile.cards}
        existing = (
            known.get(cm.existing_card_id or "")
            or known.get(card_id)
            or find_existing_card(cm.name, profile.cards)
        )
        if existing is not None:
            notes.append(f"{existing.name} is already in your profile.")
            continue
        already = [p.payload["name"] for p in proposals if p.kind == "add_card"]
        if any(card_tokens(cm.name) == card_tokens(n) for n in already):
            continue  # the same card mentioned twice in one message
        needs = (
            "choose the card network (Visa, Mastercard, Amex, Discover)" if cm.network == "unknown" else None
        )
        detail = "" if needs else f" ({cm.network.title()}, {cm.card_type})"
        proposals.append(
            Proposal(
                kind="add_card",
                summary=f"Add card: {cm.name}{detail}",
                payload={
                    "card_id": card_id,
                    "name": cm.name,
                    "network": None if needs else cm.network,
                    "card_type": cm.card_type,
                },
                needs=needs,
            )
        )

    for mid in (m.strip().lower() for m in ext.memberships):
        if mid not in KNOWN_MEMBERSHIPS:
            notes.append(f"Membership '{mid}' isn't one CartRoute uses yet; skipped.")
        elif mid in profile.memberships:
            notes.append(f"You already have {KNOWN_MEMBERSHIPS[mid]}.")
        else:
            proposals.append(
                Proposal(
                    kind="add_membership",
                    summary=f"Add membership: {KNOWN_MEMBERSHIPS[mid]}",
                    payload={"membership_id": mid},
                )
            )

    for pm in ext.perks:
        chain_id = pm.chain_id if pm.chain_id in chain_by_id else map_chain(pm.store, None, chains)
        if chain_id is None:
            if not any("discount" in q.lower() for q in questions):
                questions.append(f"Which store is your {pm.reason} discount for?")
            continue
        store = chain_by_id[chain_id].name
        pct = pm.percent_off
        if pct is not None and not 0 < pct <= 50:
            notes.append(f"A {pct:g}% discount at {store} looks wrong; please re-check it.")
            continue
        existing = next((x for x in profile.perks if x.chain_id == chain_id), None)
        if existing is not None and pct is not None and abs(existing.percent_off - pct) < 1e-9:
            notes.append(f"You already have {pct:g}% off at {store}.")
            continue
        label = f"{pct:g}% off" if pct is not None else "a discount (percentage needed)"
        summary = (
            f"Change discount at {store}: {existing.percent_off:g}% → {label}"
            if existing
            else f"Add discount: {label} at {store}"
        ) + f" ({pm.reason})"
        proposals.append(
            Proposal(
                kind="add_perk",
                summary=summary,
                payload={"chain_id": chain_id, "percent_off": pct, "reason": pm.reason},
                needs="enter the discount percentage" if pct is None else None,
            )
        )

    if ext.home:
        located = geocode(ext.home) if geocode else None
        if located is None:
            notes.append(f"I couldn't locate '{ext.home}'. Try a ZIP code, or set it on the Profile page.")
        else:
            lat, lon, label = located
            proposals.append(
                Proposal(
                    kind="set_home",
                    summary=f"Set home: {label}",
                    payload={"lat": lat, "lon": lon, "label": label},
                )
            )

    prefs: dict[str, float | int] = {}
    if ext.radius_miles:
        prefs["radius_miles"] = ext.radius_miles
    if ext.max_stops:
        if 1 <= ext.max_stops <= 4:
            prefs["max_stops"] = ext.max_stops
        else:
            notes.append("Max stops must be between 1 and 4.")
    if prefs:
        desc = ", ".join(f"{k.replace('_', ' ')} = {v:g}" for k, v in prefs.items())
        proposals.append(Proposal(kind="set_preferences", summary=f"Set {desc}", payload=prefs))

    for cid in ext.remove_cards:
        card = next((c for c in profile.cards if c.card_id in (cid, slug(cid))), None)
        if card is None:
            notes.append(f"I couldn't find a card '{cid}' in your profile to remove.")
        else:
            proposals.append(
                Proposal(
                    kind="remove_card", summary=f"Remove card: {card.name}", payload={"card_id": card.card_id}
                )
            )
    for mid in (m.strip().lower() for m in ext.remove_memberships):
        if mid in profile.memberships:
            proposals.append(
                Proposal(
                    kind="remove_membership",
                    summary=f"Remove membership: {KNOWN_MEMBERSHIPS.get(mid, mid)}",
                    payload={"membership_id": mid},
                )
            )
        else:
            notes.append(f"'{mid}' isn't in your memberships, so there's nothing to remove.")
    for chain in ext.remove_perks:
        cid = chain if chain in chain_by_id else map_chain(chain, None, chains)
        perk = next((x for x in profile.perks if x.chain_id == cid), None)
        if perk is None or cid is None:
            notes.append(f"You don't have a saved discount at '{chain}'.")
        else:
            proposals.append(
                Proposal(
                    kind="remove_perk",
                    summary=f"Remove discount: {perk.percent_off:g}% at {chain_by_id[cid].name}",
                    payload={"chain_id": cid},
                )
            )
    for om in ext.offers:
        card = next((c for c in profile.cards if c.card_id == om.card), None) or find_existing_card(
            om.card, profile.cards
        )
        chain_id = map_chain(om.store, None, chains) if om.store not in chain_by_id else om.store
        if card is None:
            questions.append(f"Which of your cards is the {om.store} offer on?")
            continue
        if chain_id is None:
            notes.append(f"I don't know the store '{om.store}', so that offer was skipped.")
            continue
        if om.percent_back is None:
            questions.append(f"How much back is the {card.name} offer at {chain_by_id[chain_id].name}?")
            continue
        if not 0 < om.percent_back <= 15:
            notes.append(f"{om.percent_back:g}% back looks wrong for a card offer; please re-check it.")
            continue
        if om.valid_until and om.valid_until < datetime.now(UTC).date():
            notes.append(f"The {card.name} offer at {chain_by_id[chain_id].name} has already ended.")
            continue
        bits = [f"{om.percent_back:g}% back at {chain_by_id[chain_id].name} on {card.name}"]
        if om.max_reward_usd:
            bits.append(f"up to ${om.max_reward_usd:g}")
        if om.valid_until:
            bits.append(f"until {om.valid_until:%b %-d}")
        if not om.activated:
            bits.append("not activated yet")
        proposals.append(
            Proposal(
                kind="add_offer",
                summary="Add offer: " + ", ".join(bits),
                payload={
                    "card_id": card.card_id,
                    "chain_id": chain_id,
                    "percent_back": om.percent_back,
                    "max_reward_usd": om.max_reward_usd,
                    "valid_until": om.valid_until.isoformat() if om.valid_until else None,
                    "activated": om.activated,
                },
            )
        )
    return proposals, questions, notes


def apply_proposals(profile: UserProfile, proposals: Sequence[Proposal], source: str) -> UserProfile:
    """Apply user-accepted proposals. Proposals that still need input raise ValueError."""
    for p in proposals:
        if p.needs:
            raise ValueError(f"'{p.summary}' still needs input: {p.needs}")
        d = p.payload
        if p.kind == "add_card":
            card = Card(
                card_id=d["card_id"],
                name=d["name"],
                network=CardNetwork(d["network"]),
                card_type=CardType(d.get("card_type", "credit")),
            )
            cards = tuple(c for c in profile.cards if c.card_id != card.card_id) + (card,)
            profile = profile.with_event("add_card", p.summary, source, cards=cards)
        elif p.kind == "add_membership":
            mems = tuple(sorted({*profile.memberships, d["membership_id"]}))
            profile = profile.with_event("add_membership", p.summary, source, memberships=mems)
        elif p.kind == "add_perk":
            perk = Perk(
                perk_id=f"{d['chain_id']}-{slug(d['reason'])}",
                name=d["reason"],
                chain_id=d["chain_id"],
                percent_off=float(d["percent_off"]),
                source=f"{source}, {datetime.now(UTC).date().isoformat()}",
            )
            perks = tuple(x for x in profile.perks if x.chain_id != perk.chain_id) + (perk,)  # one per chain
            profile = profile.with_event("add_perk", p.summary, source, perks=perks)
        elif p.kind == "set_home":
            profile = profile.with_event(
                "set_home", p.summary, source, home_lat=d["lat"], home_lon=d["lon"], home_label=d["label"]
            )
        elif p.kind == "set_preferences":
            profile = profile.with_event("set_preferences", p.summary, source, **d)
        elif p.kind == "remove_card":
            profile = profile.with_event(
                "remove_card",
                p.summary,
                source,
                cards=tuple(c for c in profile.cards if c.card_id != d["card_id"]),
                reward_rules=tuple(r for r in profile.reward_rules if r.card_id != d["card_id"]),
                card_benefits=tuple(b for b in profile.card_benefits if b.card_id != d["card_id"]),
            )
        elif p.kind == "remove_membership":
            mems = tuple(m for m in profile.memberships if m != d["membership_id"])
            profile = profile.with_event("remove_membership", p.summary, source, memberships=mems)
        elif p.kind == "remove_perk":
            perks = tuple(x for x in profile.perks if x.chain_id != d["chain_id"])
            profile = profile.with_event("remove_perk", p.summary, source, perks=perks)
        elif p.kind == "add_offer":
            card = next((c for c in profile.cards if c.card_id == d["card_id"]), None)
            if card is None:
                raise ValueError(f"'{p.summary}': that card is no longer in your profile")
            until = date.fromisoformat(d["valid_until"]) if d.get("valid_until") else None
            rule = RewardRule(
                rule_id=f"user-offer-{d['card_id']}-{d['chain_id']}"
                + (f"-{until.isoformat()}" if until else ""),
                card_id=d["card_id"],
                points_per_dollar=float(d["percent_back"]) / card.cents_per_point,
                chain_id=d["chain_id"],
                offer=True,
                needs_activation=True,
                activated=bool(d.get("activated", True)),
                max_reward_usd=d.get("max_reward_usd") or None,
                valid_until=until,
                source=f"{source}, {datetime.now(UTC).date().isoformat()} (reported by the cardholder)",
            )
            rules = tuple(r for r in profile.reward_rules if r.rule_id != rule.rule_id) + (rule,)
            profile = profile.with_event("add_offer", p.summary, source, reward_rules=rules)
    return UserProfile.model_validate(profile.model_dump())  # re-validate the whole profile


def _proposal_key(p: Proposal) -> tuple[str, str]:
    d = p.payload
    ident = d.get("card_id") or d.get("membership_id") or d.get("chain_id") or ""
    if p.kind == "add_offer":
        ident = f"{d['card_id']}@{d['chain_id']}"
    if p.kind in ("set_home", "set_preferences"):
        ident = p.kind
    return (p.kind.replace("remove_", "").replace("add_", ""), str(ident))


def merge_proposals(pending: Sequence[Proposal], new: Sequence[Proposal]) -> list[Proposal]:
    """Keep earlier unconfirmed proposals when a new message arrives; a newer proposal about the same thing
    (same card, membership, store, home or preferences) replaces the older one."""
    merged: dict[tuple[str, str], Proposal] = {_proposal_key(p): p for p in pending}
    for p in new:
        merged[_proposal_key(p)] = p
    return list(merged.values())
