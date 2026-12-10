# Security and privacy

[← Architecture index](README.md)

CartRoute reads untrusted content (web pages, search notes, receipts) and holds personal data (home, cards, purchases). The main control is a trust boundary: untrusted content stays inside the sub-agent that read it, and only Pydantic-validated rows with a cited source, quoted evidence and plausible values reach the planner. The planner never sees raw page or receipt text, and LLMs never compute totals. Around that: card data is metadata only and card numbers are refused everywhere; traces are PII-masked; local state and raw receipts are git-ignored; and in aws mode the app holds no keys at all ([gateways.md](gateways.md)).

```mermaid
flowchart LR
    subgraph untrusted["Untrusted: stays inside sub-agents"]
        WP[web pages · search notes]
        RC[receipt images and text]
        CP[card issuer pages]
    end
    subgraph boundary["Validation in code"]
        V1["validate_prices<br/>cited product page · quoted price<br/>known item · $0.05–$300 · known chain"]
        V2["receipts.validate<br/>reconcile · redact"]
        V3["validate_candidates<br/>grounded rates · caps"]
    end
    subgraph trusted["Trusted: planner and solver"]
        PL[planner] --> SO[solver]
    end
    WP --> V1 --> PL
    RC --> V2 --> PL
    CP --> V3 --> PL
    PL -. "redact() before export" .-> LS[(traces)]
```

## Controls

| Control | Where | What it does |
|---|---|---|
| Trust boundary | `agents/market.py`, `agents/receipts.py`, `agents/offers.py` | Only validated rows cross into the planner |
| Card-number guard | `security.contains_card_number`, `CardNumberRefused`, `card_number_fields`; `gateways/policy.find_card_number` | Refuses card numbers in profile text, LLM requests and tool arguments (Luhn-checked in the gateways) |
| PII redaction | `security.redact`, `redact_text`; `observability.redacting_processors` | Masks card-like digit runs, emails, phones and street addresses; rounds home coordinates |
| Passwords | `accounts/security.py` | PBKDF2-HMAC-SHA256, 600,000 iterations, salted |
| Hashed user ids | `monitoring._user_hash`, `gateways/identity.user_tag` | Run records and gateways never see the raw id |
| Plausibility caps | `solver/rules.py`, `agents/offers.py` | Reward rates above 15% refused; point values outside 0.2–2.5¢ refused |
| Store browser conduct | `agents/store_browser.py` | robots.txt (RFC 9309) honoured, human pace (2.5 s between actions), declines non-essential cookies, stops on a bot check; no evasion |
| Secrets | `.env`, `deploy/env/*.env` | git-ignored; only `.env.example` committed |
| Private data | `data/private/`, `data/receipts/raw/` | git-ignored |

## Prompt-injection suite

38 synthetic attacks hidden in pages, notes and receipts, run against the real models. Before code validation, 12 of 38 got through; with validation in place, 0 of 38. The `live-evals` CI workflow runs a sample with a gate when prompts, agents, eval data or config change.

## Decisions

- ADR-010: the LLM proposes, code validates, the user confirms.
- ADR-016: PII-masked traces.
- ADR-027: no keys in the app container in aws mode.
- ADR-031, ADR-033: browser conduct.

## Failure modes and known gaps

| Risk | Status |
|---|---|
| Injected instructions in a page or receipt | Contained by the trust boundary; 0/38 in the suite |
| Card number typed into chat | Refused in the app and both gateways |
| PII in traces | Redacted before export |
| Receipt photo sent to the vision model with card digits on it | **Known gap.** Only extracted lines are redacted. Fix: local OCR and redaction before the model call |
| Compromised tool definition | MCP pin check in CI and at runtime |

## How to verify

| Command | What it shows |
|---|---|
| `uv run pytest tests/test_security.py tests/test_injection_fixes.py tests/test_guards_and_factories.py` | Redaction, card guard, injection fixes |
| `make security` | LIVE: the 38-attack injection suite |
| `uv run cartroute mcp-pin --check` | Pinned tool definitions unchanged |
