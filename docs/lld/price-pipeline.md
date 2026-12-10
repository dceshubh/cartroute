# Price pipeline

How a shopping list becomes dated, cited prices at real stores. The code is in `data/discovery.py`, `agents/market.py` and `agents/store_browser.py`. Back to the [LLD index](../LLD.md). The HLD view is [architecture/price-agents.md](../architecture/price-agents.md). The source order is set by ADR-029, and the store browser by ADR-033 ([DECISIONS](../DECISIONS.md)).

## End to end

```mermaid
sequenceDiagram
    autonumber
    participant P as plan node
    participant M as MarketService.view
    participant D as OsmDiscovery
    participant G as market graph
    participant A as price_agent (×N brands)
    participant C as PriceCache
    participant V as build_view
    P->>M: items, home, radius, hints, receipt_prices, preferred
    M->>D: discover(lat, lon, radius)
    D-->>M: DiscoveredStore[] (cached 7 days)
    M->>M: group_brands → top max_brands (15)
    M->>G: invoke({brand_keys, items, scans: []})
    G->>A: Send("price_agent", {brand_key, items}) per brand
    A->>C: get(brand, item, store|hint)
    alt cache miss
        A->>A: Kroger API, or store browser (opt-in), then website pass, then delivery pass
        A->>A: validate_prices (code checks)
        A->>C: put(...) (anomaly flag)
    end
    A->>C: get_stale(...) for items still unpriced
    A-->>G: {"scans": [BrandScan]}  (operator.add)
    G-->>M: scans
    M->>V: brands, scans, items, receipt_prices, hints
    V-->>M: MarketView(context, item_products, ...)
    M->>M: sample_prices_for_judge(scans)
    M-->>P: MarketView
```

## 1. Discovery: `OsmDiscovery.discover`

| Aspect | Value |
|---|---|
| Query | Overpass: `nwr["shop"~"^(supermarket\|wholesale\|grocery\|greengrocer\|department_store)$"](around:r,lat,lon); out center tags;` (`overpass_query`) |
| Endpoints | Four public Overpass mirrors, tried in order (`OVERPASS_ENDPOINTS`); a `remark` in a 200 response counts as a failure. |
| Cache | Raw responses as `<state_dir>/cache/osm_<sha256(query)[:16]>.json`, valid 7 days (`cache_ttl_s`). If every server fails, an expired file is used rather than nothing. |
| Parsing | `parse_overpass` → `DiscoveredStore(osm_ref, name, brand, lat, lon, shop, address, chain_id, website)`. `department_store` is kept only when it maps to a known chain (Target is tagged that way). |
| Chain mapping | `map_chain`: brand, then name, against each chain's `name_patterns`, vetoed by `exclude_patterns`. |
| Radius check | `_within` re-checks the straight-line distance in code. |
| Fallback | `MarketService._discover`: if the full radius fails, retry at 5 mi, then 3 mi, and say so in `MarketView.note`. |

## 2. Brand ranking: `group_brands`

Stores are grouped into brands (a chain, or one independent store name, key `local-<slug>`). Brands are sorted by `(tier, distance to the nearest store, key)` and the first `max_brands` are kept (default 15, `CARTROUTE_MAX_BRANDS`).

| Tier | Which brands | Why |
|---|---|---|
| 0 | The shopper's own chains: memberships, plus chains on their receipts (`planner_market` passes `preferred`) | Never drop a store the shopper actually uses. |
| 1 | Chains in `config/chains.yaml` | Known policies, websites and card categories. |
| 2 | Independents tagged `supermarket` or `wholesale` | Full grocery range. |
| 3 | Everything else (small grocers) | Nearest first. |

Ranking by distance alone let a dozen small grocers within 3 mi push Walmart (3.1 mi) and Costco (4.4 mi) out of a 15-brand scan (ADR-023, [FAILURE_LOG](../FAILURE_LOG.md)).

## Fan-out

`build_market_graph` is an orchestrator–worker graph:

| Part | Definition |
|---|---|
| State | `ScanState`: `brand_keys: list[str]`, `items: list[str]`, `scans: Annotated[list[dict], operator.add]` |
| Fan-out | `START` → `fan_out(state)` returns `[Send("price_agent", {"brand_key": k, "items": items}) for k in brand_keys]` |
| Worker | `price_agent(task)` returns `{"scans": [BrandScan.__dict__]}`; the `operator.add` reducer concatenates every worker's list |
| Concurrency | `invoke(..., {"max_concurrency": len(brands)})`: all brands run in the same superstep |
| Isolation | One brand failing never sinks the scan: errors are caught per brand and stored in `BrandScan.error` |

`BrandScan` fields: `brand_key`, `prices` (validated rows), `dropped` (reasons), `error`, `seconds`, `from_cache`, `notes` (the search agent's notes, kept for the judge, never sent to the planner).

## 3. One price agent: `price_agent`

Each agent prices its brand's **store nearest the shopper** (`nearest_store`). Steps, in order:

1. **Cache lookup** per item with key `(brand, item, price_key(store, hint))`. Hits are used as is; a cached "not found" goes to the stale fallback.
2. **Circuit breaker.** If `PriceCache.circuit_open(brand)` (3 failures in 6 h), the brand is skipped with `error="skipped: ..."`.
3. **Sources for the items still missing**, each pass only for items not yet priced:

| Brand | Pass 1 | Pass 2 | Pass 3 |
|---|---|---|---|
| QFC, Fred Meyer (`KROGER_CHAINS`), Kroger keys set | Kroger API at the nearest store (`scout_brand_kroger`) | — | Delivery apps (`DELIVERY_DOMAINS`) |
| Chain with `websites`, store browser on (`CARTROUTE_STORE_BROWSER=1`) | Store browser on the chain's site, store selected (`scout_brand_browser`) | Website pass, then pages re-read in the browser (`reread_in_browser`) | Delivery apps |
| Chain with `websites` (default) | Website pass: search restricted to the chain's own domains | Delivery apps: Instacart, DoorDash, Uber Eats only | — |
| Brand with no known website | Delivery apps | — | — |

4. **Write back** to the cache. A failed scan may still cache the items it priced, but only a clean scan may record "not found".
5. **Record a failure** for the breaker if the scan errored (not if it was skipped).
6. **Stale fallback**: for every item still unpriced, `PriceCache.get_stale` returns the last real price seen, with `stale: True` and `age_days`.

Receipts aren't fetched by the agent. They join in `build_view` (step 6 below), ahead of stale prices.

### Web passes: `scout_brand_web` → `_scout_once`

| Step | Detail |
|---|---|
| Search | `price_prompt(...)` asks for each item at the target store, with the location order: that exact store, then another store of the brand in the city, then any store within the radius. The search model is restricted to the pass's domains when the factory supports it (`llm.DomainSearch.for_domains`); the domains are also enforced in code. |
| Citations | `agents/offers.py` `citations_from(reply)`: the URLs the hosted search actually cited. No cited pages → `"search returned no cited pages"`, nothing extracted. |
| Extract | `extract_llm.with_structured_output(BrandPrices)` over the notes and cited URLs (`EXTRACT_PROMPT`). Each `FoundPrice` has `item`, `found`, `product_name`, `price`, `per` (`each`/`lb`), `amount`, `amount_unit`, `on_sale`, `source_kind`, `source_url`, `location_scope` (`store`, `city`, `nearby`, `unknown`), `location`, `evidence`. |
| Retry | `RETRIES=1` with `BACKOFF_S=2.0` × attempt. |
| Stop on error | If a pass errors, later passes don't run for that brand: a delivery price must never stand in for a failed store-website lookup and be cached for days. |

## 4. Validation: `validate_prices`

Every extracted row passes these checks, in order. A failed row is dropped and the reason is added to `BrandScan.dropped`. The `price-quality` eval codes each reason (`evals/price_quality.py` `EXPLAIN`).

| # | Check | Dropped reason (prefix) | Error code |
|---|---|---|---|
| 1 | The item is on the list (`match_item`) | `'<item>' isn't on the list` | `item.not_on_list` |
| 2 | `found` and a price are present | (skipped silently) | `search.no_result` |
| 3 | 0.05 ≤ price ≤ `MAX_PLAUSIBLE_PRICE` (300) | `implausible price` | `price.implausible` |
| 4 | `source_url` is one of the search's citations | `price had no cited source` | `source.no_citation` |
| 5 | The URL is a product page, not home, category, search, storefront or store page (`not_a_price_page`, `NOT_PRICE_PAGES`, `HOME_PATHS`) | `<domain> cited a ... page` | `source.home_page`, `source.category_page`, `source.search_page`, `source.storefront_page`, `source.store_page` |
| 6 | The price is quoted: in the evidence sentence and in the notes, and ≥70% of the evidence words appear in the notes (`evidence_problem`) | `no evidence sentence`, `evidence does not state`, `the notes do not state`, `evidence is not in the notes` | `evidence.price_not_quoted` |
| 7 | The URL is on the pass's domains (`on_domains`) | `<domain> is not allowed in the <tier> pass` | `source.not_allowed_in_tier` |

Code, not the model, then sets `source_kind` from the pass: website pass → `store_website` (or `weekly_ad`); a store's own delivery storefront (`sameday.`, `delivery.`, `instacart.` subdomains) → `delivery_app`; delivery pass → `delivery_app`.

The Kroger path has its own filter, `kroger_candidates`: the product name must contain the item's words, prepared dishes are skipped ("Palak Paneer" isn't paneer), and an explicit preference filters while an inferred one only ranks.

The store browser keeps a row only if its price and product name appear verbatim on the page, the product matches the item, the price isn't labelled online-only or delivered, and it's tied to the store only if the page shows the store's address or name (`store_browser.py` `check_rows`). It honours `robots.txt`, runs at human pace (`CARTROUTE_BROWSER_PAUSE_S`, default 2.5 s), and stops a chain on any bot check.

## 5. Cache and circuit breaker: `PriceCache`

File `<state_dir>/market.sqlite`; schema on the [persistence](persistence.md#marketsqlite-price-cache) page.

| Behaviour | Rule |
|---|---|
| Key | `(brand, normalize(item), hint)`, where `hint = price_key(store, preference) = "<store_id>\|<sha256(kind:preference)[:12]>"`. A price found for "only Amul paneer" isn't paneer's price, and one neighbourhood's store never answers for another's. |
| TTL | `CACHE_TTL_S` = 3 days. `get` returns `(hit, row)`: a hit can be a "not found" marker. |
| Anomaly flag | On `put`, a price of the same source kind more than ±50% (`ANOMALY_RATIO`) away from the last one is stored with `anomaly: "was $X last time (N% change)"`. |
| Not found | Stored as `{"not_found": true, "last": <previous row>}` so the last real price can still be the stale fallback. |
| Stale fallback | `get_stale` returns the last real price however old, with `age_days`. |
| Re-scan | A cached row whose URL now fails `not_a_price_page` is treated as a miss. |
| Breaker | `failures(brand, at)`; `circuit_open` is true at `BREAKER_FAILURES`=3 within `BREAKER_WINDOW_S`=6 h. |

## 6. Building the catalog: `build_view`

`build_view(brands, scans, items, receipt_prices, hints)` turns rows into a `ShoppingContext`:

1. **Preference filter on every source.** A row is kept only if `meets_preference(product_name, item, hint)`. That returns false only for an **explicit** preference whose words (minus stop words like "only", "organic", "brand", and minus the item's own words) aren't in the product name. Inferred preferences never filter.
2. **Receipts fill gaps.** A recent receipt price (from `PurchaseHistory.recent_prices`, last 60 days) is added for a brand only if that brand has no live price for the item. It replaces a stale cached price, because an actual purchase beats an old guess. Receipts pass the same preference filter.
3. **Stale never competes with fresh.** A stale row is dropped if the same brand has a fresh one.
4. **Common unit.** `comparable_offers` puts one item's rows on the same footing: per lb if any store sells it loose by weight, otherwise per package. Rows that can't be converted are left out.
5. **Products and observations.** Each row becomes a `Product` `"<item-slug>@<brand>"` whose name carries flags (`· stale`, `· big price change`, location note, offer note), and a `PriceObservation` at **every** store of the brand. A sale becomes `promo_price` with the regular price as shelf.
6. **Confidence** = `SOURCE_CONFIDENCE[kind]` × `SCOPE_CONFIDENCE[location_scope]` × 0.5 if stale or anomalous.

| Source kind | Confidence | | Location scope | Factor |
|---|---|---|---|---|
| `kroger_api`, `store_browser` | 1.0 | | `store` | 1.0 |
| `store_website`, `weekly_ad` | 0.9 | | `city` | 0.9 |
| `receipt` | 0.8 | | `nearby` | 0.8 |
| `delivery_app`, `other` | 0.6 | | `unknown` | 0.7 |

Delivery-app rows, and website rows of chains whose site shows online prices (`website_prices_online`, e.g. Costco), are marked `online_only`, so an in-store observation beats them in `select_observations`.

`MarketView` = `context`, `item_products` (item → product ids; empty means no price anywhere), `brands`, `scans`, `product_names`, `note`.

After the view is built, `sample_prices_for_judge(scans)` sends 1 in 10 fresh web prices to the background judge ([monitoring](monitoring.md#sampled-judge)).

## Who calls what

| Caller | Entry point | Notes |
|---|---|---|
| Web app | `ui/state.py` `market_service()` → `build_market_service(settings, chains)` | One `MarketService` per process. |
| Planner | `planner_market(service, user_id, area, store, history, memberships)` | Adds `hints_for(...)`, `recent_prices(...)` and `preferred` chains for this user. |
| Scheduler | the same `build_market_service`, so scheduled prices match the app's | |
| Experiments | `build_market_graph(..., source_order=False)` | One unrestricted pass, as E1/E2 and the recorded snapshots were run. |

## Change guide

| To… | Edit | Then update tests |
|---|---|---|
| Add a delivery app | `DELIVERY_DOMAINS` (and `NOT_PRICE_PAGES` if it has storefront pages) | `tests/test_price_sources.py`, `tests/test_market.py` |
| Change the source order | `price_agent` and `source_passes`; write a new ADR (ADR-029 fixes the order) | `tests/test_price_sources.py`; re-run `make price-sources` and `make price-quality` |
| Add a validation check | `validate_prices` (and add its reason to `evals/price_quality.py` `CODES` / `EXPLAIN`) | `tests/test_market.py`, `tests/test_price_quality.py`, `tests/test_injection_fixes.py` |
| Change how many brands are scanned | `CARTROUTE_MAX_BRANDS` or `Settings.max_brands`; ranking tiers in `group_brands` | `tests/test_market_location.py`; ADR-023 |
| Change cache lifetime | `CACHE_TTL_S` | `tests/test_market.py` (cache cases) |
| Add a chain | `config/chains.yaml` (patterns, websites, card category, Apple Pay) | `tests/test_data.py`; check discovery maps it with `make discover` |
| Change preference semantics | `meets_preference`, `kroger_candidates`, `memory/history.py` `hints_for` | `tests/test_receipts_memory.py`, `tests/test_market.py` |
