# Onboarding and card research

[← Architecture index](README.md)

The shopper's profile (home, cards, memberships, discounts) is edited by chat, typed or spoken, or by forms. The onboarding agent extracts what the user said with structured output, runs a completeness pass with a second model to catch anything missed, and turns it into proposals that code validates and geocodes. The LLM never writes the profile: the user confirms each proposal, and every change is an audited event. New cards start the card research agents, one per card in parallel. Each searches the web with citations, extracts every earning feature and the rules the planner can use, and checks grounding, plausibility, channel and eligibility. Researched rates wait for the user's review. Rates older than 7 days are re-researched by the scheduler.

```mermaid
flowchart LR
    MSG[/"text or voice<br/>'I have the Costco Visa;<br/>employer discount 10%'"/] --> EX["extract · gpt-6.2-sol<br/>ProfileExtraction"]
    EX --> FM["find_missed · gpt-6-luna<br/>completeness pass"]
    FM --> MG[merge_extractions]
    MG --> SC[strip_card_numbers]
    SC --> PC["propose_changes<br/>validate · geocode · dedupe cards"]
    PC --> UC{{user confirms}}
    UC --> AP["apply_proposals<br/>profile + audit event"]
    AP -->|new cards| RC
    subgraph RC["research_cards · one agent per card, in parallel"]
        S1["search · gpt-6-luna<br/>hosted web_search"] --> E1["extract · gpt-6.2-sol<br/>benefits + rules"] --> V1["validate_candidates<br/>grounded · plausible · channel"]
    end
    RC --> REV{{user reviews rates}}
    REV --> SAVE[apply_rules]
    SCH[scheduler<br/>stale_cards > 7 days] --> RC
```

![Onboarding by chat](../images/onboarding.png)
![Card research results waiting for review](../images/card-research.png)
![Cards page: offers used, on hold or ignored](../images/cards.png)

## Components

| Name | File | Responsibility |
|---|---|---|
| `extract`, `find_missed`, `merge_extractions` | `src/cartroute/agents/onboarding.py` | Structured extraction and the completeness pass |
| `strip_card_numbers` | `src/cartroute/agents/onboarding.py` | Removes any card number before proposals are built |
| `propose_changes`, `Proposal`, `apply_proposals` | `src/cartroute/agents/onboarding.py` | Validated proposals; confirmed changes applied with an audit event |
| `research_card`, `research_cards` | `src/cartroute/agents/offers.py` | One research agent per card, concurrent |
| `validate_benefits`, `validate_candidates`, `checked_point_value` | `src/cartroute/agents/offers.py` | Citations, quoted rates, point values within 0.2–2.5¢ |
| `stale_cards`, `STALE_AFTER_DAYS = 7` | `src/cartroute/agents/offers.py` | Weekly re-research |
| `UserProfile`, `ProfileEvent` | `src/cartroute/accounts/profile.py` | Profile with provenance and event log |
| `explain_card` | `src/cartroute/accounts/explain.py` | Used / on hold / ignored, with the reason |
| `transcribe` | `src/cartroute/voice.py` | gpt-4o-transcribe; the transcript takes the same path as typed text |
| Research review UI | `src/cartroute/ui/research.py`, `ui/views/profile.py` | Tick, untick or correct researched rates |

## Decisions

- ADR-010: accounts and onboarding; the LLM proposes, code validates, the user confirms.
- ADR-013: card offers change; rules are dated, activatable, capped and refreshed weekly.
- ADR-011: model per role.

## Failure modes

| Failure | Handling |
|---|---|
| The extractor misses a fact | Completeness pass with a second model |
| The user types a card number | `strip_card_numbers` and `CardNumberRefused`; the gateways refuse it too |
| The same card is added twice | `find_existing_card` matches by name tokens; `merge_duplicate_cards` cleans up |
| Research returns an ungrounded or implausible rate | Rejected by validation; never saved without review |
| An offer needs a wallet, activation or a channel the store lacks | Saved with the condition; `hold_reason` explains why it is not used |
| Rates go stale | Scheduler re-researches after 7 days and parks results for review at next sign-in |

## How to verify

| Command | What it shows |
|---|---|
| `uv run pytest tests/test_accounts_onboarding.py tests/test_offers_and_profile_data.py tests/test_research_and_multiturn.py tests/test_voice_and_tracing.py` | Extraction, proposals, validation, research parsing, voice path |
| `make eval-cards` | LIVE: card research vs the issuer gold set (33/33) |
| `make scheduler` | LIVE: one scheduler pass, including stale card re-research |
