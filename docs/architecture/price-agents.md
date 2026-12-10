# Live market and price agents

[← Architecture index](README.md)

The live market prices the shopping list at every grocery brand within the trip radius. It discovers every grocery store in the radius on OpenStreetMap (123 stores near ZIP 98004 in the demo) and groups them into brands. Brands are ranked in four tiers: the shopper's own chains (memberships and chains on their receipts), the known chains in `config/chains.yaml`, independent supermarkets and warehouse clubs, then small grocers, nearest first within each tier. The top 15 (`CARTROUTE_MAX_BRANDS`) are priced, one price agent per brand, fanned out with LangGraph `Send`; a main planner agent orchestrates them and hands the merged result to the solver. All agents run in the same superstep, so latency is the slowest brand rather than the sum. Each agent prices for the brand's store nearest home and tries sources in a fixed order enforced in code (ADR-029). Only validated rows leave an agent. The result is a `MarketView`: a `ShoppingContext` for the solver plus the products that can satisfy each list item.

## Fan-out

Generated from the compiled graph: [`../diagrams/market_graph.mmd`](../diagrams/market_graph.mmd) (one node, `price_agent`, reached by a conditional `Send` edge per brand).

```mermaid
flowchart LR
    V["MarketService.view<br/>items, home, radius, hints"] --> D["discover stores<br/>OSM Overpass"]
    D --> G["group_brands · rank<br/>your chains → known chains<br/>→ supermarkets → small grocers<br/>nearest first · top 15"]
    G --> F{{"fan_out<br/>Send per brand"}}
    F --> A1[price_agent · QFC]
    F --> A2[price_agent · Safeway]
    F --> A3[price_agent · ...]
    A1 & A2 & A3 --> B["build_view<br/>receipts fill gaps · preference filter<br/>unit comparison"]
    B --> MV[[MarketView → solver]]
    B -. 1 in 10 fresh rows .-> J[price judge gpt-5.5]
```

## Source order per brand

```mermaid
flowchart TD
    S([items not in cache]) --> BR{circuit open?}
    BR -->|yes| SK[skip brand, error noted]
    BR -->|no| K{QFC or Fred Meyer?}
    K -->|yes| KA["Kroger API<br/>store nearest home"] --> KD["delivery apps<br/>for items still missing"]
    K -->|no| OB{"store browser on?<br/>CARTROUTE_STORE_BROWSER=1"}
    OB -->|yes| SBR["chain site, store selected"] --> W
    OB -->|no| W["web search restricted<br/>to the chain's domains"]
    W --> RR["browser re-read<br/>(when on)"] --> DL{website pass errored?}
    DL -->|no| DA["delivery apps<br/>instacart · doordash · ubereats"]
    DL -->|yes| ST
    DA --> ST["receipts (60 days) fill gaps<br/>in build_view"]
    KD --> ST
    ST --> OLD["last cached price<br/>labelled stale, with age"]
```

A later pass only looks for items still unpriced. Source confidence (`SOURCE_CONFIDENCE`): Kroger API and store browser 1.0, store website and weekly ad 0.9, receipt 0.8, delivery app 0.6. Location scope (`store`, `city`, `nearby`, `unknown`) is recorded on every row; the solver prefers an in-store price over an online-only one for the same product and store.

![Brands checked for one trip, with source and store tie per brand](../images/brands-checked.png)

## Components

| Name | File | Responsibility |
|---|---|---|
| `MarketService`, `build_market_service`, `planner_market` | `src/cartroute/agents/market.py` | Entry point used by the planner; discovery, grouping, graph run, view |
| `group_brands`, `nearest_store` | `src/cartroute/agents/market.py` | Stores → brands; the store each brand is priced for |
| `build_market_graph` | `src/cartroute/agents/market.py` | Orchestrator–worker graph; per-brand cache, breaker, source order, stale fallback |
| `scout_brand_kroger` | `src/cartroute/agents/market.py` | Kroger Products API for QFC and Fred Meyer |
| `scout_brand_web`, `source_passes`, `price_prompt` | `src/cartroute/agents/market.py` | Domain-restricted web-search passes: website, then delivery |
| `validate_prices`, `evidence_problem`, `not_a_price_page`, `match_item` | `src/cartroute/agents/market.py` | Cited product page, quoted price, plausible amount, known list item |
| `PriceCache` | `src/cartroute/agents/market.py` | 3-day TTL keyed by brand, item, target store and preference; ±50% anomaly flag; circuit breaker (3 failures in 6 h) |
| `build_view`, `meets_preference`, `comparable_offers` | `src/cartroute/agents/market.py` | Receipt prices fill gaps; explicit brand preferences filter every source; per-lb or per-package comparison |
| `StoreBrowser`, `scout_brand_browser`, `reread_in_browser` | `src/cartroute/agents/store_browser.py`, `market.py` | Opt-in: the chain's own site with the store selected, robots.txt honoured, human pace (ADR-033) |
| `DomainSearch`, `search_model` | `src/cartroute/llm.py` | Hosted web search restricted to allowed domains |
| `OsmDiscovery`, geocoding | `src/cartroute/data/discovery.py`, `geocode.py` | Overpass store lists (7-day cache), Nominatim |
| Price judge | `src/cartroute/evals/judge.py`, `monitoring.py` | Samples 1 in 10 fresh rows; checks price against the agent's notes |

## Decisions

- ADR-015: live market, every grocery store in range, parallel agents.
- ADR-020: official Kroger API for QFC and Fred Meyer.
- ADR-023, ADR-024: which brands a scan covers; prices tied to a store, with store → city → radius fallback.
- ADR-029: strict source order, enforced in code (supersedes ADR-028).
- ADR-031, ADR-033: no headless scouts by default; the store-browser agent is built and opt-in.
- ADR-005 and E2: multi-agent measured against one agent (coverage 48.3% vs 19.7%, p95 109 s vs 233 s).

## Failure modes

| Failure | Handling |
|---|---|
| A brand's agent errors | One retry with 2 s backoff; error recorded on the `BrandScan`; other brands continue |
| A brand keeps failing | Circuit breaker skips it for 6 h after 3 failures |
| Model cites a home, category or search page | Rejected by `not_a_price_page` |
| Price not quoted in the notes, or outside $0.05–$300 | Rejected; reason kept in `dropped` |
| Price cited from outside the pass's domains | Rejected; the source kind is set by code from the pass, not by the model |
| Price jumps more than ±50% from the last seen | Kept, flagged as an anomaly |
| No fresh price anywhere | Last cached price, labelled stale with its age |
| Website pass errors | Delivery pass is skipped (no silent jump to marked-up prices) |
| Chain blocks automated browsers | Store browser stays opt-in; Safeway, Target, Whole Foods, Walmart and Costco fall back to web search and delivery apps |
| Item on the list breaks an explicit brand preference | `meets_preference` drops the row from every source, receipts included |
| Overpass is down or slow | Endpoint fallback and smaller-radius fallback |

## How to verify

| Command | What it shows |
|---|---|
| `uv run pytest tests/test_market.py tests/test_market_location.py tests/test_store_browser.py tests/test_price_sources.py` | Validation rules, cache, breaker, source order, location scope, browser checks |
| `make price-sources` | LIVE: 5 staples at every brand within 5 mi, empty cache; source and store tie per brand |
| `make price-quality` | Offline: error coding, stability over repeats, store accuracy (13/30 within 5%) |
| `make e2` | LIVE: multi-agent vs single agent with 20% fault injection |
| `make discover LAT= LON= RADIUS=` | LIVE: OSM store discovery |
