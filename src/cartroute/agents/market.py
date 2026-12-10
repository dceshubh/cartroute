"""Live market: every grocery store near the shopper, and current prices for the items on their list.

    home + radius ──▶ discover (OpenStreetMap: chains AND independents) ──▶ group into store brands
                 ──▶ fan out: one price agent per brand, in parallel (LangGraph Send)
                        · QFC / Fred Meyer: official Kroger API, per store location (when keys are set)
                        · every brand, strict source order (ADR-029), each pass only for unpriced items:
                            1. the chain's own website / weekly ad (search limited to its domains;
                               Kroger API for QFC / Fred Meyer)
                            2. delivery apps (search limited to Instacart, DoorDash, Uber Eats)
                            3. the shopper's receipts (past trips), 4. the last price seen (cache), labelled
                 ──▶ validate (code): cited URL on the pass's domains, item on the list, plausible price
                 ──▶ live catalog: products, stores, dated prices with provenance ──▶ exact optimiser

Trust boundary: search text and web pages stay inside the price agents; only validated PriceObservations reach
the planner. Prices are cached per (brand, item) for a few days, so re-planning is instant and cheap.
"""

from __future__ import annotations

import hashlib
import json
import operator
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict
from urllib.parse import urlparse

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import Runnable
from langgraph.graph import START, StateGraph
from langgraph.types import Send
from pydantic import BaseModel, Field

from cartroute.agents.offers import _key, citations_from
from cartroute.agents.onboarding import slug
from cartroute.data.discovery import DiscoveredStore
from cartroute.data.world import normalize, singular
from cartroute.domain.models import Chain, PriceObservation, PriceSource, Product, Store, Unit
from cartroute.observability import traced
from cartroute.solver.context import ShoppingContext
from cartroute.solver.travel import haversine_miles

KROGER_CHAINS = {"qfc": "QFC", "fred_meyer": "FRED"}  # chain_id → Kroger API `filter.chain` value
SOURCE_CONFIDENCE = {
    "receipt": 0.8,
    "store_website": 0.9,
    "weekly_ad": 0.9,
    "kroger_api": 1.0,
    "store_browser": 1.0,
    "delivery_app": 0.6,
    "other": 0.6,
}
# How precisely a price is tied to a place: the store the shopper would visit, any store of the chain in their
# city, a store of the chain elsewhere in the search radius, or a page that names no location.
LOCATION_SCOPES = ("store", "city", "nearby", "unknown")
SCOPE_CONFIDENCE = {"store": 1.0, "city": 0.9, "nearby": 0.8, "unknown": 0.7}
MAX_PLAUSIBLE_PRICE = 300.0
# Source order for web prices (ADR-029): the chain's own site first, then these delivery apps, nothing else.
DELIVERY_DOMAINS = ("instacart.com", "doordash.com", "ubereats.com")
# A store's own delivery storefront (Instacart-run, e.g. sameday.costco.com, delivery.pccmarkets.com) shows
# delivery prices, not shelf prices: its rows count as delivery-app prices even in the website pass.
ONLINE_STOREFRONTS = ("sameday.", "delivery.", "instacart.")
# Domains an OSM `website` tag may hold that are not the store's own shop (social pages, listings).
NOT_A_SHOP_SITE = (
    "facebook.com",
    "instagram.com",
    "yelp.com",
    "google.com",
    "linktr.ee",
    "x.com",
    "amazon.com",
) + DELIVERY_DOMAINS
CACHE_TTL_S = 3 * 24 * 3600
RETRIES, BACKOFF_S = 1, 2.0  # one retry for a failed price agent
BREAKER_FAILURES, BREAKER_WINDOW_S = (
    3,
    6 * 3600,
)  # 3 failures in 6 h → skip that brand until the window passes
ANOMALY_RATIO = 0.5  # a price more than ±50% away from the last one seen is flagged


# --- discovery: brands near home ---------------------------------------------------------------------


@dataclass(frozen=True)
class Brand:
    key: str  # chain_id for known chains, "local-<name>" for independents
    name: str
    chain: Chain
    stores: tuple[Store, ...]
    distance_mi: float  # nearest store of this brand


def group_brands(
    found: Sequence[DiscoveredStore],
    chains: dict[str, Chain],
    home: tuple[float, float],
    max_brands: int,
    preferred: Iterable[str] = (),
) -> list[Brand]:
    """Group discovered stores into brands (a chain, or one independent store name) and keep `max_brands`.

    Order: the shopper's own chains (`preferred`: memberships and chains on their receipts), then the known
    chains of config/chains.yaml, then independent supermarkets / warehouse clubs, then small grocers; nearest
    first within each tier. Ranking by distance alone let a dozen small grocers within 3 mi push Walmart
    (3.1 mi) and Costco (4.4 mi) out of a 15-brand scan of Bellevue (FAILURE_LOG, Dec 8).
    """
    mine = set(preferred)
    groups: dict[str, list[DiscoveredStore]] = {}
    for d in found:
        key = d.chain_id or f"local-{slug(d.brand or d.name)}"
        groups.setdefault(key, []).append(d)
    brands = []
    for key, ds in groups.items():
        chain = chains.get(key) or Chain(
            chain_id=key,
            name=ds[0].brand or ds[0].name,
            category="grocery",
            websites=shop_sites(d.website for d in ds),
        )
        stores = tuple(
            Store(
                store_id=f"osm-{d.osm_ref.replace('/', '-')}",
                chain_id=key,
                name=d.name,
                lat=d.lat,
                lon=d.lon,
                address=d.address,
                source=f"osm:{d.osm_ref}",
            )
            for d in ds
        )
        dist = min(haversine_miles(home, (s.lat, s.lon)) for s in stores)
        brands.append(Brand(key, chain.name, chain, stores, dist))
    shop_of = {f"osm-{d.osm_ref.replace('/', '-')}": d.shop for d in found}

    def rank(b: Brand) -> tuple[int, float, str]:
        if b.key in mine:
            tier = 0
        elif b.key in chains:
            tier = 1
        elif any(shop_of.get(s.store_id) in ("supermarket", "wholesale") for s in b.stores):
            tier = 2
        else:
            tier = 3
        return (tier, b.distance_mi, b.key)

    brands.sort(key=rank)
    return brands[:max_brands]


# --- price agent (web search) -------------------------------------------------------------------------


class FoundPrice(BaseModel):
    item: str = Field(description="The shopping-list item exactly as given")
    found: bool = Field(description="True only if the notes state a price for this item at this store")
    product_name: str | None = Field(
        default=None, description="Product the price is for, with brand and size"
    )
    price: float | None = Field(default=None, description="Price in USD as stated")
    per: Literal["each", "lb"] = Field(default="each", description="'lb' if the price is per pound")
    amount: float | None = Field(
        default=None,
        description="How much the price buys, e.g. 1 for per-lb, 3 for a 3 lb bag, 0.25 for one tomato",
    )
    amount_unit: Literal["lb", "oz", "fl_oz", "gal", "count"] | None = Field(
        default=None,
        description="Unit of `amount`: lb or oz for weight, fl_oz or gal for volume, count for pieces",
    )
    on_sale: bool = Field(default=False, description="True if it is a sale / weekly-ad price")
    source_kind: Literal["store_website", "weekly_ad", "delivery_app", "other"] = Field(
        default="other", description="store_website, weekly_ad, delivery_app (Instacart, DoorDash…), other"
    )
    source_url: str | None = Field(
        default=None, description="URL from the provided list that states the price"
    )
    location_scope: Literal["store", "city", "nearby", "unknown"] = Field(
        default="unknown",
        description="store: the page is for the named store; city: another store of the chain in the same "
        "city; nearby: a store of the chain elsewhere in the search area; unknown: no location is named",
    )
    location: str | None = Field(
        default=None, description="The store location the page is for (e.g. 'Bellevue Square'), if it says"
    )
    evidence: str | None = Field(
        default=None,
        description="The exact sentence from the notes stating this price, product and size, verbatim",
    )


class BrandPrices(BaseModel):
    prices: list[FoundPrice] = []


Hint = dict[str, str]  # {"preference": "Amul paneer", "kind": "explicit" | "inferred"}


def hint_text(hint: Hint | None) -> str | None:
    return (hint or {}).get("preference") or None


def hint_is_explicit(hint: Hint | None) -> bool:
    return (hint or {}).get("kind") == "explicit"


def hint_key(hint: Hint | None) -> str:
    """Short stable cache key for a preference ('' for none): an 'Amul paneer' price isn't paneer's."""
    if not hint_text(hint):
        return ""
    raw = f"{(hint or {}).get('kind', '')}:{normalize(hint_text(hint) or '')}"
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def meets_preference(product_name: str, item: str, hint: Hint | None) -> bool:
    """False only when an explicit preference ("only Amul paneer") names words this product lacks.

    Applies to every source (web, delivery app, receipt, store browser), not only the Kroger API, so a
    receipt for Kirkland paneer never fills the gap for a shopper who buys only Amul. Inferred preferences
    never filter.
    """
    if not hint_is_explicit(hint):
        return True
    want = {_stem(w) for w in normalize(hint_text(hint) or "").split() if w not in _BRAND_HINT_STOP}
    want -= _words(item)
    return not want or bool(want & _words(product_name))


def _hint_note(hint: Hint | None) -> str:
    if not hint_text(hint):
        return ""
    verb = "only buys" if hint_is_explicit(hint) else "usually buys"
    return f" (this shopper {verb}: {hint_text(hint)})"


def city_of(area: str) -> str:
    """The city in a home label: "98004, Bellevue, King County" → "Bellevue"; "Bellevue, WA" → "Bellevue"."""
    parts = [p.strip() for p in area.split(",") if p.strip()]
    for p in parts:
        if not re.fullmatch(r"\d{5}(-\d{4})?", p) and "county" not in p.lower() and len(p) > 2:
            return p
    return area.strip()


def nearest_store(brand: Brand, home: tuple[float, float] | None) -> Store:
    if home is None:
        return brand.stores[0]
    return min(brand.stores, key=lambda s: (haversine_miles(home, (s.lat, s.lon)), s.store_id))


def price_key(store: Store, hint: Hint | None = None) -> str:
    """Price-cache key beyond (brand, item): the store the price is for, plus the shopper's preference."""
    return f"{store.store_id}|{hint_key(hint)}"


def store_label(store: Store, city: str) -> str:
    """How the price agent is told which store to price: its address when OSM has one."""
    return f"{store.name}, {store.address}" if store.address else f"{store.name} in or near {city}"


def domain_of(url: str | None) -> str:
    """'https://www.safeway.com/shop/x' → 'safeway.com'; '' for anything that isn't a URL."""
    if not url:
        return ""
    try:
        host = (urlparse(url.strip() if "//" in url else f"//{url.strip()}").hostname or "").lower()
    except ValueError:
        return ""
    return host.rstrip(".").removeprefix("www.")


def on_domains(url: str | None, domains: Sequence[str]) -> bool:
    """True if `url` is on one of `domains` or a subdomain of one, e.g. shop.mayuriseattle.com."""
    host = domain_of(url)
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)


def shop_sites(urls: Iterable[str | None]) -> tuple[str, ...]:
    """The store's own domains from OSM `website` tags, minus social pages and listing sites."""
    out = {domain_of(part) for u in urls if u for part in re.split(r"[;\s]+", u) if part}
    ok = (
        d for d in out if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", d) and not on_domains(d, NOT_A_SHOP_SITE)
    )
    return tuple(sorted(ok))


def source_passes(brand: Brand) -> list[tuple[str, tuple[str, ...]]]:
    """The web passes for a brand, in order: its own website (when known), then delivery apps."""
    passes = [("website", tuple(brand.chain.websites))] if brand.chain.websites else []
    return passes + [("delivery", DELIVERY_DOMAINS)]


def price_prompt(
    brand: str,
    area: str,
    items: Sequence[str],
    hints: dict[str, Hint] | None = None,
    store: str | None = None,
    radius_miles: float | None = None,
    tier: str = "website",
    domains: Sequence[str] = (),
) -> str:
    """One pass of the web price agent. `tier` "website": only the chain's own site / weekly ad; "delivery":
    only delivery-app listings. Within a pass: the shopper's store, then the same city, then the radius. The
    search tool is restricted to `domains` as well, and code rejects any price cited from elsewhere."""
    hints = hints or {}
    listing = "\n".join(f"- {i}{_hint_note(hints.get(i))}" for i in items)
    city = city_of(area)
    target = store or f"the {brand} store nearest {area}"
    radius = f"within {radius_miles:g} miles of {area}" if radius_miles else f"near {area}"
    sites = ", ".join(domains)
    if tier == "website":
        source = (
            f"{brand}'s own website or weekly ad ({sites}). Use only those pages: no delivery apps, "
            "price-comparison, review or coupon sites"
        )
    elif tier == "any":  # the single-pass prompt used by the E1/E2 experiments and recorded snapshots
        source = (
            f"{brand}'s own website or weekly ad first; only if it has no price, a delivery-app listing "
            "(Instacart, DoorDash, Uber Eats); say when a price comes from a delivery app"
        )
    else:
        source = (
            f"delivery-app listings for {brand} ({sites or 'Instacart, DoorDash, Uber Eats'}). Use only "
            "those pages. Delivery-app prices are often higher than in the store; give them as listed"
        )
    return (
        f"Find the current price of each item below at {brand}, for the store at: {target}.\n"
        f"Source: {source}.\n"
        "For each item, stop at the first of these that has a price:\n"
        f"1. that exact store;\n2. another {brand} store in {city};\n3. any other {brand} store {radius}.\n"
        f"Never use a price from a {brand} store outside that area. For each item give the exact product "
        "(brand, size), the price, whether it is per pound, whether it is a sale price, which store "
        "location the page is for (or that the page names none), and cite the page. Pick the everyday "
        "version most shoppers buy (e.g. a half-gallon or gallon of milk, loose tomatoes per lb). If that "
        f"source has no price for an item at {brand}, say so; never estimate.\n"
        f"Items:\n{listing}"
    )


EXTRACT_PROMPT = (
    "Convert the research notes into one entry per shopping-list item. Use ONLY prices stated in the "
    "notes for "
    "that store, with source_url exactly as it appears in the provided URL list. Copy each item name "
    "exactly as "
    "listed (no descriptions). If the notes give no price for an item, set found=false. Give amount and "
    "amount_unit for what the price buys (per lb → 1 lb; a 3 lb bag → 3 lb; one tomato ≈ 0.25 lb if "
    "the notes "
    "say so; a 59 fl oz carton → 59 fl_oz). Never guess a price. Set location_scope from what the notes "
    "say about the page's store: 'store' only if it is the target store, 'city' for another store of the "
    "chain in the same city, 'nearby' for one elsewhere in the area, 'unknown' if the notes name no "
    "location; put that store's name or address in location. For each found price, copy into evidence the "
    "exact sentence of the notes that states it (product, size, price), verbatim. For goods sold by count "
    "(eggs, rolls, bananas by the each) give amount = the number of pieces in the pack (12 for a dozen "
    "eggs, 1 for one banana) and amount_unit = count."
)

# Pages that list many products or none (home, category, bundle and store-landing pages) are not evidence of
# one product's price: a price cited from one was wrong in the Dec 8 check (ADR-029). Store pages on delivery
# apps and weekly-ad pages are allowed: they list prices per product.
NOT_PRICE_PAGES = {
    "": ("/bundles/", "/recipes/", "/category", "/categories/", "/collections/", "/shopping-services", "/sl/",
         "/brand-city/", "/search"),
    "walmart.com": ("/store/", "/cp/", "/browse/", "/c/"),
    "wholefoodsmarket.com": ("/alm/",),
    "target.com": ("/c/", "/s/"),  # category and search pages (target.com/c/..., target.com/s/basmati+rice)
    "instacart.com": ("/storefront",),  # a chain's landing page on Instacart, not one product
}  # fmt: skip


PAGE_LABELS = {"/c/": "category", "/s/": "search", "/cp/": "category", "/sl/": "shopping-list"}

# Landing paths some chains use for their home page (traderjoes.com/home?stream=top was cited for paneer).
HOME_PATHS = {"", "/home", "/index.html", "/index.php", "/en", "/en-us", "/us", "/shop", "/store"}


def not_a_price_page(url: str) -> str | None:
    """Why `url` can't be the source of one product's price (None if it can)."""
    if url.startswith("kroger-api:") or url.startswith("receipt:"):
        return None
    parsed = urlparse(url if "//" in url else f"//{url}")
    path = (parsed.path or "/").lower()
    if path.rstrip("/") in HOME_PATHS:
        return "a home page"
    for domain, parts in NOT_PRICE_PAGES.items():
        if domain and not on_domains(url, [domain]):
            continue
        for part in parts:
            if part in path:
                return f"a {PAGE_LABELS.get(part, part.strip('/'))} page, not a product page"
    return None


def _price_strings(price: float) -> set[str]:
    return {f"{price:.2f}", f"{price:g}", f"{price:.2f}".lstrip("0")} - {""}


def _words_of(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", text.lower()) if len(w) > 2 or w.isdigit()}


def evidence_problem(r: FoundPrice, notes: str) -> str | None:
    """The extracted price must be quoted: stated in the evidence sentence, and that sentence (most of its
    words) and the price found in the research notes. Catches an extractor that changes or invents a price."""
    if r.price is None:
        return None
    ev = (r.evidence or "").strip()
    if not ev:
        return "no evidence sentence"
    prices = _price_strings(r.price)
    if not any(s in ev for s in prices):
        return f"evidence does not state {r.price:.2f}"
    if not any(s in notes for s in prices):
        return f"the notes do not state {r.price:.2f}"
    words, seen = _words_of(ev), _words_of(notes)
    if words and len(words & seen) / len(words) < 0.7:
        return "evidence is not in the notes"
    return None


@dataclass
class BrandScan:
    brand_key: str
    prices: list[dict[str, Any]] = field(default_factory=list)  # validated rows (see validate_prices)
    dropped: list[str] = field(default_factory=list)
    error: str | None = None
    seconds: float = 0.0
    from_cache: int = 0
    notes: str = ""  # the search agent's notes (kept for evaluation; never sent to the planner)


def validate_prices(
    rows: Sequence[FoundPrice],
    items: Sequence[str],
    citations: Sequence[str],
    domains: Sequence[str] = (),
    tier: str | None = None,
    notes: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep only checkable rows. With `domains`, a price must be cited from one of them (the pass's source);
    with `tier`, the source kind is set by code from the pass, not taken from the model; with `notes`, the
    price must be quoted (see evidence_problem). Pages that aren't a product's page are always rejected."""
    cited = {_key(u): u for u in citations}
    out: list[dict[str, Any]] = []
    dropped: list[str] = []
    for r in rows:
        item = match_item(r.item, items)
        if item is None:
            dropped.append(f"'{r.item}' isn't on the list")
            continue
        if not r.found or r.price is None:
            continue
        if not (0.05 <= r.price <= MAX_PLAUSIBLE_PRICE):
            dropped.append(f"{item}: implausible price {r.price}")
            continue
        if not r.source_url or _key(r.source_url) not in cited:
            dropped.append(f"{item}: price had no cited source")
            continue
        page = not_a_price_page(r.source_url)
        if page:
            dropped.append(f"{item}: {domain_of(r.source_url)} cited {page}")
            continue
        problem = evidence_problem(r, notes) if notes is not None else None
        if problem:
            dropped.append(f"{item}: {problem}")
            continue
        if domains and not on_domains(r.source_url, domains):
            dropped.append(f"{item}: {domain_of(r.source_url) or 'source'} is not allowed in the {tier} pass")
            continue
        kind = r.source_kind
        if tier == "website":
            kind = "weekly_ad" if r.source_kind == "weekly_ad" else "store_website"
            if domain_of(r.source_url).startswith(ONLINE_STOREFRONTS):
                kind = "delivery_app"
        elif tier == "delivery":
            kind = "delivery_app"
        out.append(
            {
                "item": item,
                "product_name": (r.product_name or item).strip()[:120],
                "price": round(float(r.price), 2),
                "per": r.per,
                "amount": r.amount if r.amount and r.amount > 0 else (1.0 if r.per == "lb" else None),
                "amount_unit": r.amount_unit or ("lb" if r.per == "lb" else None),
                "on_sale": r.on_sale,
                "source_kind": kind,
                "source_url": cited[_key(r.source_url)],
                "location_scope": r.location_scope,
                "location": (r.location or "").strip()[:80] or None,
            }
        )
    return out, dropped


def match_item(said: str, items: Sequence[str]) -> str | None:
    """The list item a model's row refers to: exact, or the row's words contain all the item's words."""
    n = normalize(said)
    exact = {normalize(i): i for i in items}
    if n in exact:
        return exact[n]
    words = set(n.replace("—", " ").replace("-", " ").split())
    best = [i for i in items if set(normalize(i).split()) <= words]
    return max(best, key=len) if best else None


def _search_for(search_llm: Any, domains: Sequence[str]) -> Runnable:
    """A search model restricted to `domains` when the factory supports it (llm.DomainSearch); a plain
    model is used as is (offline fakes, experiments), with the domains still enforced in code."""
    return search_llm.for_domains(domains) if hasattr(search_llm, "for_domains") else search_llm


@traced("market.price_agent")
def scout_brand_web(
    brand: Brand,
    items: Sequence[str],
    area: str,
    search_llm: Any,
    extract_llm: BaseChatModel,
    hints: dict[str, Hint] | None = None,
    retries: int = RETRIES,
    store: str | None = None,
    radius_miles: float | None = None,
    passes: Sequence[tuple[str, Sequence[str]]] | None = None,
) -> BrandScan:
    """One brand's price agent: the source passes in order (own website, then delivery apps), each only for
    the items still unpriced. Transient failures are retried with backoff (searches are idempotent)."""
    t = time.perf_counter()
    total = BrandScan(brand.key)
    todo = list(items)
    notes = []
    for tier, domains in source_passes(brand) if passes is None else passes:
        if not todo:
            break
        scan = BrandScan(brand.key)
        for attempt in range(retries + 1):
            scan = _scout_once(
                brand, todo, area, _search_for(search_llm, domains), extract_llm, hints, store,
                radius_miles, tier, tuple(domains),
            )  # fmt: skip
            if scan.error is None or attempt == retries:
                break
            time.sleep(BACKOFF_S * (attempt + 1))
        total.prices += scan.prices
        total.dropped += [f"[{tier}] {d}" for d in scan.dropped]
        if scan.notes:
            notes.append(f"[{tier}] {scan.notes[:3000]}")
        if scan.error:
            # Never let a later pass answer for a failed earlier one (the delivery price would be cached for
            # days in place of the store's own): stop; the items left fall back to the last price seen.
            total.error = scan.error
            break
        got = {normalize(r["item"]) for r in scan.prices}
        todo = [i for i in todo if normalize(i) not in got]
    total.notes = "\n".join(notes)[:6000]
    total.seconds = time.perf_counter() - t
    return total


def _scout_once(
    brand: Brand,
    items: Sequence[str],
    area: str,
    search_llm: Runnable,
    extract_llm: BaseChatModel,
    hints: dict[str, Hint] | None,
    store: str | None = None,
    radius_miles: float | None = None,
    tier: str = "website",
    domains: Sequence[str] = (),
) -> BrandScan:
    t = time.perf_counter()
    scan = BrandScan(brand.key)
    try:
        prompt = price_prompt(brand.name, area, items, hints, store, radius_miles, tier, domains)
        reply = search_llm.invoke([HumanMessage(prompt)])
        cites = citations_from(reply)
        if not cites:
            scan.dropped.append("search returned no cited pages")
            return scan
        urls = "\n".join(f"- {u}" for u in cites)
        raw = extract_llm.with_structured_output(BrandPrices).invoke(
            [
                SystemMessage(EXTRACT_PROMPT),
                HumanMessage(
                    f"Store: {brand.name}\nTarget store: {store or 'nearest'}\n"
                    f"Notes:\n{getattr(reply, 'text', '')}\n\nCited URLs:\n{urls}"
                ),
            ]
        )
        found = raw if isinstance(raw, BrandPrices) else BrandPrices.model_validate(raw)
        # The evidence check is part of the source-ordered passes; the experiments' single pass keeps the
        # checks it was measured with.
        notes = (getattr(reply, "text", "") or "") if tier in ("website", "delivery") else None
        scan.prices, scan.dropped = validate_prices(found.prices, items, cites, domains, tier, notes)
        scan.notes = (getattr(reply, "text", "") or "")[:6000]
    except Exception as e:  # one brand failing never sinks the scan
        scan.error = f"{type(e).__name__}: {e}"[:300]
    finally:
        scan.seconds = time.perf_counter() - t
    return scan


@traced("market.kroger_agent", process_inputs=lambda d: {k: v for k, v in d.items() if k != "kroger"})
def scout_brand_kroger(
    brand: Brand,
    items: Sequence[str],
    kroger: Any,
    home: tuple[float, float],
    hints: dict[str, Hint] | None = None,
) -> BrandScan:
    """Official Kroger API prices at the nearest store of this chain (QFC / Fred Meyer)."""
    t = time.perf_counter()
    scan = BrandScan(brand.key)
    try:
        locs = kroger.locations_near_point(home[0], home[1], radius_miles=15, chain=KROGER_CHAINS[brand.key])
        if not locs:
            scan.dropped.append("Kroger API returned no locations nearby")
            return scan
        loc = locs[0]
        for item in items:
            products = kroger.search_products(item, loc["locationId"], limit=10)
            row = _first_kroger_price(products, item, loc, (hints or {}).get(item))
            if row:
                scan.prices.append(row)
    except Exception as e:
        scan.error = f"{type(e).__name__}: {e}"[:300]
    finally:
        scan.seconds = time.perf_counter() - t
    return scan


def _stem(word: str) -> str:
    return singular(word)


def _words(text: str) -> set[str]:
    return {_stem(w) for w in normalize(text).split()}


def parse_size(size: str) -> tuple[float | None, str | None]:
    """Kroger size text → (amount, unit): '5 lb' → (5, 'lb'), '59 fl oz' → (59, 'fl_oz')."""
    m = re.match(r"\s*([\d.]+)\s*(fl oz|lb|lbs|oz|ct|gal)\b", size.lower())
    if not m:
        return None, None
    unit = {"lbs": "lb", "fl oz": "fl_oz", "ct": "count"}.get(m.group(2), m.group(2))
    return float(m.group(1)), unit


def relevant(description: str, item: str) -> bool:
    """Kroger search is fuzzy ('paneer' returns baking pans): keep a product only if it names the item."""
    return _words(item) <= _words(description)


PREPARED_WORDS = {
    "inspired",
    "masala",
    "tikka",
    "curry",
    "meal",
    "entree",
    "bowl",
    "dinner",
    "soup",
    "sauce",
    "palak",
    "saag",
    "butter",
    "frozen",
    "seasoning",
    "mix",
    "flavored",
    "chips",
}
PREPARED = {_stem(w) for w in PREPARED_WORDS}  # compared with stemmed words ("Chips" → "chip")
_BRAND_HINT_STOP = {"only", "the", "a", "an", "we", "buy", "usually", "always", "organic", "brand"}


def kroger_candidates(
    products: list[dict[str, Any]], item: str, hint: str | None, explicit: bool = True
) -> list[dict[str, Any]]:
    """Products that are the item itself, honouring a stated brand preference.

    * the name must contain the item's words ("paneer" never matches a frying pan);
    * prepared dishes are skipped unless the item asks for one ("Palak Paneer" is not paneer);
    * an explicit preference such as "only Amul paneer" filters: only products naming that brand qualify, and
      if this store has none it has no price for this shopper (better than silently substituting);
    * an inferred preference (learned from receipts, e.g. "KS ORG A2 4C") only ranks: products sharing its
      words come first, but nothing is dropped, because receipt shorthand rarely names another store's brand.
    """
    item_words = _words(item)
    hint_words = {_stem(w) for w in normalize(hint or "").split() if w not in _BRAND_HINT_STOP} - item_words
    out = []
    for p in products:
        desc = p.get("description", "")
        words = _words(desc)
        if not item_words <= words:
            continue
        if (words & PREPARED) - item_words:
            continue
        if explicit and hint_words and not (hint_words & words):
            continue
        out.append(p)
    if hint_words and not explicit:
        out.sort(key=lambda p: -len(hint_words & _words(p.get("description", ""))))  # stable
    return out


def scout_brand_browser(
    browser: Any, brand: Brand, store: Store, items: Sequence[str], hints: dict[str, Hint] | None = None
) -> BrandScan:
    """The chain's own site in a browser, with the shopper's store selected (agents/store_browser.py). A
    blocked or failed browser pass is not an error for the brand: the web-search passes still run."""
    got = browser.scan(
        brand, store, items, {i: hint_text(h) for i, h in (hints or {}).items() if hint_text(h)}
    )
    scan = BrandScan(brand.key)
    scan.prices = got.prices
    scan.dropped = [f"[browser] {d}" for d in got.dropped] + ([f"[browser] {got.error}"] if got.error else [])
    scan.notes = f"[browser] {got.notes}" if got.notes else ""
    scan.seconds = got.seconds
    return scan


def reread_in_browser(
    browser: Any, brand: Brand, store: Store, scan: BrandScan, hints: dict[str, Hint] | None = None
) -> BrandScan:
    """Web search found a product page on the chain's own site, read as an anonymous visitor: open that page
    in the browser with the shopper's store selected, and use the price it shows there instead."""
    pages = {
        r["item"]: r["source_url"]
        for r in scan.prices
        if r.get("source_kind") == "store_website"
        and on_domains(r.get("source_url"), brand.chain.websites or ())
    }
    if not pages:
        return scan
    got = browser.scan(
        brand, store, list(pages), {i: hint_text(h) for i, h in (hints or {}).items() if hint_text(h)}, pages
    )
    better = {normalize(r["item"]): r for r in got.prices}
    scan.prices = [better.get(normalize(r["item"]), r) if r["item"] in pages else r for r in scan.prices]
    scan.dropped += [f"[browser] {d}" for d in got.dropped] + (
        [f"[browser] {got.error}"] if got.error else []
    )
    if got.notes:
        scan.notes = f"{scan.notes}\n[browser] {got.notes}"[:6000]
    scan.seconds += got.seconds
    return scan


def _first_kroger_price(
    products: list[dict[str, Any]], item: str, loc: dict[str, Any], hint: Hint | None = None
) -> dict[str, Any] | None:
    for p in kroger_candidates(products, item, hint_text(hint), hint_is_explicit(hint)):
        for it in p.get("items", []):
            price = it.get("price") or {}
            regular, promo = price.get("regular"), price.get("promo")
            if not regular or float(regular) <= 0:
                continue
            paid = float(promo) if promo and 0 < float(promo) < float(regular) else float(regular)
            size = it.get("size") or ""
            by_weight = str(it.get("soldBy", "")).lower() == "weight"
            return {
                "item": item,
                "product_name": f"{p.get('description', item)} {size}".strip()[:120],
                "price": round(paid, 2),
                "per": "lb" if str(it.get("soldBy", "")).lower() == "weight" else "each",
                "amount": 1.0 if by_weight else parse_size(size)[0],
                "amount_unit": "lb" if by_weight else parse_size(size)[1],
                "on_sale": paid < float(regular),
                "source_kind": "kroger_api",
                "source_url": f"kroger-api:products/{p.get('productId')}@{loc['locationId']}",
                "location_scope": "store",
                "location": _kroger_location(loc),
            }
    return None


def _kroger_location(loc: dict[str, Any]) -> str:
    addr = loc.get("address") or {}
    where = ", ".join(x for x in (addr.get("addressLine1"), addr.get("city")) if x)
    return f"{loc.get('name') or loc.get('locationId')}{f' ({where})' if where else ''}"[:80]


# --- cache --------------------------------------------------------------------------------------------


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _with_observed_at(row: dict[str, Any] | None, at: float) -> dict[str, Any] | None:
    """Rows carry the time their price was actually seen (the cache write time unless already stamped)."""
    if row is None:
        return None
    return {**row, "observed_at": row.get("observed_at") or _iso(at)}


class PriceCache:
    """(brand, item, preference) → validated price row (or a 'not found' marker), with capture time.

    Rows expire after the TTL. The preference is part of the key (a short hash, "" for none): the price found
    for "only Amul paneer" is not the price of paneer. Schema v3; rows of older tables are ignored.
    """

    TABLE = "prices_v4"  # v4: tiered sources (ADR-029); "not found" keeps the last price seen

    def __init__(self, path: Path, ttl_s: float = CACHE_TTL_S) -> None:
        self.path, self.ttl_s = path, ttl_s
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as c:
            c.execute(
                f"CREATE TABLE IF NOT EXISTS {self.TABLE} "
                "(brand TEXT, item TEXT, hint TEXT, row TEXT, at REAL, PRIMARY KEY (brand, item, hint))"
            )

    def _row(self, brand: str, item: str, hint: str) -> tuple[str, float] | None:
        with sqlite3.connect(self.path) as c:
            return c.execute(
                f"SELECT row, at FROM {self.TABLE} WHERE brand = ? AND item = ? AND hint = ?",
                (brand, normalize(item), hint),
            ).fetchone()

    def get(self, brand: str, item: str, hint: str = "") -> tuple[bool, dict[str, Any] | None]:
        got = self._row(brand, item, hint)
        if got is None or time.time() - got[1] > self.ttl_s:
            return False, None
        row = json.loads(got[0])
        if row is None or row.get("not_found"):
            return True, None
        url = row.get("source_url")
        if url and not_a_price_page(url):  # cached before a page rule existed: re-scan
            return False, None
        return True, _with_observed_at(row, got[1])

    def put(self, brand: str, item: str, row: dict[str, Any] | None, hint: str = "") -> None:
        previous = self.get_stale(brand, item, hint)
        same_kind = previous and row is not None and row.get("source_kind") == previous.get("source_kind")
        if same_kind and previous.get("price") and row.get("per") == previous.get("per"):
            change = abs(row["price"] - previous["price"]) / previous["price"]
            if change > ANOMALY_RATIO:
                row = {**row, "anomaly": f"was ${previous['price']:.2f} last time ({change:.0%} change)"}
        # "Not found" keeps the last real price, so it can still be the labelled last-resort fallback.
        last = {k: v for k, v in previous.items() if k not in ("anomaly", "age_days")} if previous else None
        stored = row if row is not None else ({"not_found": True, "last": last} if last else None)
        with sqlite3.connect(self.path) as c:
            c.execute(
                f"INSERT OR REPLACE INTO {self.TABLE} VALUES (?, ?, ?, ?, ?)",
                (brand, normalize(item), hint, json.dumps(stored), time.time()),
            )

    def get_stale(self, brand: str, item: str, hint: str = "") -> dict[str, Any] | None:
        """The last real price seen for (brand, item, hint), however old: the last-resort fallback."""
        got = self._row(brand, item, hint)
        if got is None:
            return None
        row = json.loads(got[0])
        if row is None:
            return None
        if row.get("not_found"):
            last = row.get("last")
            if not last:
                return None
            row = dict(last)
            seen = _parse_when(row.get("observed_at"))
            age_s = time.time() - seen.timestamp() if seen else time.time() - got[1]
        else:
            row = _with_observed_at(row, got[1])
            age_s = time.time() - got[1]
        row.pop("age_days", None)
        row["age_days"] = round(age_s / 86400, 1)
        return row

    def record_failure(self, brand: str) -> None:
        with sqlite3.connect(self.path) as c:
            c.execute("CREATE TABLE IF NOT EXISTS failures (brand TEXT, at REAL)")
            c.execute("INSERT INTO failures VALUES (?, ?)", (brand, time.time()))

    def circuit_open(self, brand: str) -> bool:
        """Per-brand circuit breaker: skip a brand that failed BREAKER_FAILURES times within the window."""
        with sqlite3.connect(self.path) as c:
            c.execute("CREATE TABLE IF NOT EXISTS failures (brand TEXT, at REAL)")
            n = c.execute(
                "SELECT COUNT(*) FROM failures WHERE brand = ? AND at > ?",
                (brand, time.time() - BREAKER_WINDOW_S),
            ).fetchone()[0]
        return n >= BREAKER_FAILURES


# --- the fan-out graph --------------------------------------------------------------------------------


class ScanState(TypedDict, total=False):
    brand_keys: list[str]
    items: list[str]
    scans: Annotated[list[dict[str, Any]], operator.add]


def build_market_graph(
    brands: dict[str, Brand],
    area: str,
    home: tuple[float, float],
    search_llm: Any,  # a search model, or llm.DomainSearch for domain-restricted passes
    extract_llm: BaseChatModel | None,
    kroger: Any | None,
    cache: PriceCache | None,
    hints: dict[str, Hint] | None = None,
    retries: int = RETRIES,
    radius_miles: float | None = None,
    source_order: bool = True,
    browser: Any | None = None,  # store_browser.StoreBrowser: the chain's own site with the store selected
) -> Any:
    """Orchestrator–worker graph: one worker per store brand, all running in the same superstep.

    Each brand is priced for its store nearest `home`; that store is part of the cache key, so a price found
    for one neighbourhood's store is never served to a shopper whose nearest store is a different one.
    """
    city = city_of(area)
    # source_order=False: one unrestricted pass, as the E1/E2 experiments and recorded snapshots were run.
    single = None if source_order else [("any", ())]

    def fan_out(state: ScanState) -> list[Send]:
        return [Send("price_agent", {"brand_key": k, "items": state["items"]}) for k in state["brand_keys"]]

    def price_agent(task: dict[str, Any]) -> dict[str, Any]:
        brand = brands[task["brand_key"]]
        items: list[str] = task["items"]
        cached: list[dict[str, Any]] = []
        missing: list[str] = []
        target = nearest_store(brand, home)
        keys = {item: price_key(target, (hints or {}).get(item)) for item in items}
        known_missing: list[str] = []  # cached "not found": falls back to the last price seen
        for item in items:
            hit, row = cache.get(brand.key, item, keys[item]) if cache else (False, None)
            if hit:
                if row:
                    cached.append(row)
                else:
                    known_missing.append(item)
            else:
                missing.append(item)
        if not missing:
            scan = BrandScan(brand.key)
        elif cache is not None and cache.circuit_open(brand.key):
            scan = BrandScan(brand.key, error="skipped: this store's price lookups keep failing")
        elif kroger is not None and brand.key in KROGER_CHAINS:
            scan = scout_brand_kroger(brand, missing, kroger, home, hints)  # tier 1: the official API
            got = {normalize(r["item"]) for r in scan.prices}
            rest = [i for i in missing if normalize(i) not in got]
            if rest and scan.error is None and search_llm is not None and extract_llm is not None:
                more = scout_brand_web(
                    brand, rest, area, search_llm, extract_llm, hints, retries=retries,
                    store=store_label(target, city), radius_miles=radius_miles,
                    passes=single or [("delivery", DELIVERY_DOMAINS)],
                )  # fmt: skip
                scan.prices += more.prices
                scan.dropped += more.dropped
                scan.error = more.error
                scan.notes = more.notes  # the judge checks delivery rows against these
        elif search_llm is not None and extract_llm is not None:
            scan = BrandScan(brand.key)
            rest = list(missing)
            if browser is not None and source_order and brand.chain.websites:
                scan = scout_brand_browser(
                    browser, brand, target, missing, hints
                )  # tier 2: your store's page
                got = {normalize(r["item"]) for r in scan.prices}
                rest = [i for i in missing if normalize(i) not in got]
            if rest:
                more = scout_brand_web(
                    brand, rest, area, search_llm, extract_llm, hints, retries=retries,
                    store=store_label(target, city), radius_miles=radius_miles, passes=single,
                )  # fmt: skip
                if browser is not None and source_order:
                    more = reread_in_browser(browser, brand, target, more, hints)
                scan.prices += more.prices
                scan.dropped += more.dropped
                scan.error = more.error
                scan.notes = "\n".join(n for n in (scan.notes, more.notes) if n)[:6000]
                scan.seconds += more.seconds
        else:
            scan = BrandScan(brand.key, error="no price source configured")
        seen_at = _iso(time.time())
        scan.prices = [{**r, "observed_at": r.get("observed_at") or seen_at} for r in scan.prices]
        if cache:
            got = {normalize(r["item"]): r for r in scan.prices}
            # A failed scan may still have priced some items: keep those, but only a clean scan may record
            # "not found" (after an error, a missing item may simply not have been looked up).
            for item in missing:
                if normalize(item) in got or scan.error is None:
                    cache.put(brand.key, item, got.get(normalize(item)), keys[item])
            fresh = [cache.get(brand.key, r["item"], keys.get(r["item"], ""))[1] for r in scan.prices]
            scan.prices = [r for r in fresh if r]  # rows now carry any anomaly flag set by the cache
        if cache and scan.error is not None and not scan.error.startswith("skipped"):
            cache.record_failure(brand.key)
        if cache:
            # Last resort, after the website and delivery passes (receipts come first, in build_view):
            # the last price seen for this brand, labelled stale with its age.
            priced = {normalize(r["item"]) for r in scan.prices}
            for item in missing + known_missing:
                if normalize(item) in priced:
                    continue
                old = cache.get_stale(brand.key, item, keys[item])
                if old:
                    scan.prices.append({**old, "stale": True})
        scan.from_cache = len(cached)
        scan.prices = cached + scan.prices
        return {"scans": [scan.__dict__]}

    g = StateGraph(ScanState)
    g.add_node("price_agent", price_agent)
    g.add_conditional_edges(START, fan_out, ["price_agent"])
    return g.compile()


# --- live catalog ---------------------------------------------------------------------------------------


@dataclass
class MarketView:
    """What the planner needs: a shopping context plus which products can satisfy each list item."""

    context: ShoppingContext
    item_products: dict[str, list[str]]  # list item → product ids found for it (empty = no price anywhere)
    brands: list[Brand]
    scans: list[dict[str, Any]]
    product_names: dict[str, str]
    note: str | None = None  # e.g. discovery fell back to a smaller radius


LB_PER = {"lb": 1.0, "oz": 1 / 16}
SOURCE_KINDS = {
    "kroger_api": PriceSource.KROGER_API,
    "receipt": PriceSource.RECEIPT,
    "weekly_ad": PriceSource.WEEKLY_AD,
    "store_website": PriceSource.WEBSITE,
    "store_browser": PriceSource.STORE_BROWSER,
    "delivery_app": PriceSource.DELIVERY_APP,
}
OFFER_MARK = " · offer: "  # product-label suffix carrying the offers and coupons shown next to the price


def offer_note(row: dict[str, Any]) -> str:
    """Sale and offers shown on the store's page, for the product label (the plan table's Offer column)."""
    parts = []
    regular, price = row.get("regular_price"), row.get("price")
    if regular and price and float(regular) > float(price):
        parts.append(f"sale ${float(price):.2f}, regular ${float(regular):.2f}")
    parts += [str(o)[:80] for o in (row.get("offers") or [])[:3]]
    return OFFER_MARK + "; ".join(parts) if parts else ""


def split_offer(label: str) -> tuple[str, str]:
    """'Milk 1 gal (each) · this store · offer: Buy 2 save $1' → (product label, offer text)."""
    name, _, offer = label.partition(OFFER_MARK)
    return name, offer


def _parse_when(value: Any) -> datetime | None:
    """An ISO timestamp (naive = UTC) → aware datetime; None when missing or unreadable."""
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def comparable_offers(rows: Sequence[dict[str, Any]]) -> list[tuple[dict[str, Any], float, int, str]]:
    """Put one item's prices from different stores on the same footing.

    Returns (row, pack price, pack_qty, label) in a common unit: pounds when any store sells the item loose by
    weight (`per == "lb"`), otherwise "one package". A 3 lb bag is a pack of 3 lb, so a planner asked for 1 lb
    pays for the whole bag; one tomato (0.25 lb, $0.29) becomes $1.16/lb. Rows that can't be converted to the
    common unit (a per-piece price with no known weight) are left out rather than compared wrongly.
    """
    # Only genuinely loose produce (priced per lb) moves an item to per-lb: a package weight ("14 oz" on a
    # Kroger listing) is just a size, and must not knock out stores that don't state one.
    by_weight = any(r.get("per") == "lb" for r in rows)
    counts = [r["amount"] for r in rows if r.get("amount_unit") == "count" and (r.get("amount") or 0) > 1]
    if not by_weight and counts:
        # Counted packs (eggs: 12, 18, 24, 30) are compared per the most common pack size; a row whose
        # count is unknown can't be compared and is left out (a 30-count tray is not "one package" of 12).
        base = max(set(counts), key=lambda c: (counts.count(c), -c))
        out = []
        for r in rows:
            n = r.get("amount") if r.get("amount_unit") == "count" else None
            if not n or n < 1:
                continue
            label = f"per {base:g}" + ("" if n == base else f", from a {n:g}-count pack at ${r['price']:.2f}")
            out.append((r, round(r["price"] / n * base, 2), 1, label))
        return out
    out = []
    for r in rows:
        if not by_weight:
            out.append((r, r["price"], 1, "each"))
            continue
        unit, amount = r.get("amount_unit"), r.get("amount")
        if unit not in LB_PER or not amount:
            continue
        lbs = amount * LB_PER[unit]
        if r.get("per") == "lb" or lbs < 1:  # sold loose or by the piece: buy as many as needed
            out.append((r, round(r["price"] / lbs, 2), 1, "per lb"))
        else:  # a packaged weight: you buy the whole pack
            out.append((r, r["price"], max(1, round(lbs)), f"{round(lbs):g} lb pack"))
    return out


def location_note(row: dict[str, Any]) -> str:
    """Where a price applies, for the product label: " · this store" … " · location not stated"."""
    scope, where = row.get("location_scope") or "unknown", row.get("location")
    if scope == "store":
        return " · this store"
    if scope == "city":
        return f" · price from {where}" if where else " · price from another store in the city"
    if scope == "nearby":
        return f" · price from {where}" if where else " · price from a nearby store"
    return " · location not stated"


def build_view(
    brands: Sequence[Brand],
    scans: Sequence[dict[str, Any]],
    items: Sequence[str],
    now: datetime | None = None,
    receipt_prices: Sequence[dict[str, Any]] = (),
    hints: dict[str, Hint] | None = None,
) -> MarketView:
    """Live prices first; a recent receipt price fills in where a brand had no live price for an item.

    An explicit preference filters every row, whatever its source (see `meets_preference`)."""
    hints = hints or {}
    now = now or datetime.now(UTC)
    by_key = {b.key: b for b in brands}
    rows_by_item: dict[str, list[tuple[str, dict[str, Any]]]] = {i: [] for i in items}
    for scan in scans:
        if scan["brand_key"] not in by_key:
            continue
        for row in scan["prices"]:
            item = match_item(row["item"], items)
            if item is not None and meets_preference(row.get("product_name", ""), item, hints.get(item)):
                rows_by_item[item].append((scan["brand_key"], row))
    for rp in receipt_prices:
        item = match_item(rp["item"], items)
        if item is None or rp["chain_id"] not in by_key:
            continue
        if not meets_preference(rp.get("product_name", ""), item, hints.get(item)):
            continue  # e.g. a Kirkland paneer receipt for a shopper who buys only Amul
        same = [(k, r) for k, r in rows_by_item[item] if k == rp["chain_id"]]
        if any(not r.get("stale") for _, r in same):
            continue  # a live price (website, then delivery app) beats a receipt
        if same:  # only a cached last-seen price: the receipt (an actual purchase) comes first
            rows_by_item[item] = [(k, r) for k, r in rows_by_item[item] if k != rp["chain_id"]]
        by_lb = rp["per"] == "lb"
        bought = rp.get("purchased_at")
        rows_by_item[item].append(
            (
                rp["chain_id"],
                {
                    "item": item,
                    "product_name": f"{rp['product_name']} (your receipt {rp['purchased_at'][:10]})",
                    "price": rp["price"],
                    "per": rp["per"],
                    "amount": 1.0 if by_lb else None,
                    "amount_unit": "lb" if by_lb else None,
                    "on_sale": False,
                    "source_kind": "receipt",
                    "source_url": f"receipt:{rp['receipt_id']}",
                    "observed_at": bought,
                    "location_scope": "store",
                    "location": rp.get("store_name") or None,
                },
            )
        )
    products: dict[str, Product] = {}
    prices: list[PriceObservation] = []
    item_products: dict[str, list[str]] = {i: [] for i in items}
    for item, pairs in rows_by_item.items():
        # A stale fallback never competes with a fresh price of the same item at the same brand.
        fresh_at = {k for k, r in pairs if not r.get("stale")}
        pairs = [(k, r) for k, r in pairs if not (r.get("stale") and k in fresh_at)]
        offers = comparable_offers([r for _, r in pairs])
        brand_of = {id(r): k for k, r in pairs}
        for row, pack_price, pack_qty, label in offers:
            brand = by_key[brand_of[id(row)]]
            pid = f"{slug(item)}@{brand.key}"
            unit = Unit.LB if label != "each" else Unit.EACH
            flags = (
                (" · stale" if row.get("stale") else "")
                + (" · big price change" if row.get("anomaly") else "")
                + location_note(row)
                + offer_note(row)
            )
            products[pid] = Product(
                product_id=pid,
                name=f"{row['product_name']} ({label}){flags}",
                category="grocery",
                size=1,
                unit=unit,
            )
            item_products[item].append(pid)
            kind = row["source_kind"]
            # A sale shown on the store's page: the shelf price is the regular one and the sale is the promo
            # price the solver pays, both converted to the compared unit like the price itself.
            regular = row.get("regular_price")
            on_sale = bool(regular and row.get("price") and float(regular) > float(row["price"]))
            shelf = round(pack_price * float(regular) / float(row["price"]), 2) if on_sale else pack_price
            for store in brand.stores:
                prices.append(
                    PriceObservation(
                        product_id=pid,
                        store_id=store.store_id,
                        pack_qty=pack_qty,
                        price=shelf,
                        promo_price=pack_price if on_sale else None,
                        source=SOURCE_KINDS.get(kind, PriceSource.WEBSITE),
                        source_ref=row["source_url"],
                        captured_at=_parse_when(row.get("observed_at")) or now,
                        online_only=kind == "delivery_app"
                        or (kind == "store_website" and brand.chain.website_prices_online),
                        confidence=SOURCE_CONFIDENCE.get(kind, 0.6)
                        * SCOPE_CONFIDENCE.get(row.get("location_scope") or "unknown", 0.7)
                        * (0.5 if row.get("anomaly") or row.get("stale") else 1.0),
                    )
                )
    ctx = ShoppingContext(
        products=products,
        stores={s.store_id: s for b in brands for s in b.stores},
        chains={b.key: b.chain for b in brands},
        prices=tuple(prices),
    )
    return MarketView(ctx, item_products, list(brands), list(scans), {p: x.name for p, x in products.items()})


class MarketService:
    """Discover → scan → view, for one shopper's list. Discovery and prices are cached on disk."""

    def __init__(
        self,
        discovery: Any,
        chains: dict[str, Chain],
        search_llm: Any,
        extract_llm: BaseChatModel | None,
        cache: PriceCache | None,
        kroger_factory: Callable[[], Any] | None = None,
        max_brands: int = 15,
        browser: Any | None = None,
    ) -> None:
        self.discovery, self.chains = discovery, chains
        self.search_llm, self.extract_llm, self.cache = search_llm, extract_llm, cache
        self.kroger_factory, self.max_brands, self.browser = kroger_factory, max_brands, browser

    @traced("market.scan")
    def view(
        self,
        home: tuple[float, float],
        radius_miles: float,
        items: Sequence[str],
        area: str,
        hints: dict[str, Hint] | None = None,
        receipt_prices: Sequence[dict[str, Any]] = (),
        preferred: Iterable[str] = (),
    ) -> MarketView:
        found, note = self._discover(home, radius_miles)
        brands = group_brands(found, self.chains, home, self.max_brands, preferred)
        kroger = self.kroger_factory() if self.kroger_factory else None
        try:
            graph = build_market_graph(
                {b.key: b for b in brands},
                area,
                home,
                self.search_llm,
                self.extract_llm,
                kroger,
                self.cache,
                hints,
                radius_miles=radius_miles,
                browser=self.browser,
            )
            out = graph.invoke(
                {"brand_keys": [b.key for b in brands], "items": list(items), "scans": []},
                {"max_concurrency": max(1, len(brands))},
            )
        finally:
            if kroger is not None and hasattr(kroger, "close"):
                kroger.close()
        view = build_view(brands, out.get("scans", []), items, receipt_prices=receipt_prices, hints=hints)
        view.note = note
        from cartroute.monitoring import sample_prices_for_judge

        sample_prices_for_judge(out.get("scans", []))  # online eval: a sampled judge on fresh prices
        return view

    def _discover(
        self, home: tuple[float, float], radius_miles: float
    ) -> tuple[list[DiscoveredStore], str | None]:
        """Public OSM servers are flaky: on failure fall back to a smaller area (often cached) and say so."""
        try:
            return self.discovery.discover(home[0], home[1], radius_miles), None
        except Exception as first:
            for r in sorted({min(radius_miles, 5.0), min(radius_miles, 3.0)}, reverse=True):
                if r >= radius_miles:
                    continue
                try:
                    found = self.discovery.discover(home[0], home[1], r)
                except Exception:
                    continue
                return (
                    found,
                    f"The store search for {radius_miles:g} mi failed, so I used stores within {r:g} mi.",
                )
            raise first


def build_market_service(
    settings: Any, chains: dict[str, Chain] | Sequence[Chain], ttl_s: float = CACHE_TTL_S
) -> MarketService:
    """The live market as the app runs it: OSM discovery, web price agents, price cache and, when keys are
    set, the Kroger API for QFC / Fred Meyer. Shared by the web app and the scheduler so both price alike."""
    from cartroute.gateways import backends
    from cartroute.llm import DomainSearch, chat_model, llm_available, search_model

    by_id = dict(chains) if isinstance(chains, dict) else {c.chain_id: c for c in chains}
    kroger = backends.kroger_factory(settings)  # direct client (local) or MCP tools via the gateway (aws)
    live = llm_available(settings)
    search = DomainSearch(lambda d: search_model(settings, allowed_domains=d)) if live else None
    extract = chat_model("extractor", settings) if live else None
    return MarketService(
        backends.discovery(settings, list(by_id.values())),
        by_id,
        search,
        extract,
        PriceCache(settings.state_dir / "market.sqlite", ttl_s=ttl_s),
        kroger_factory=kroger,
        max_brands=settings.max_brands,
        browser=store_browser(settings, extract, search) if live else None,
    )


def store_browser(settings: Any, extract_llm: Any, search_llm: Any) -> Any | None:
    """The store-browser price agent: opt-in (CARTROUTE_STORE_BROWSER=1) and needs Playwright
    (`uv sync --extra browser`). Off by default: in the live test the large chains withheld prices from an
    automated browser, so it added ~100 s per brand for no prices (ADR-033). Remote browser:
    CARTROUTE_BROWSER_CDP_URL."""
    import importlib.util
    import os

    if (
        os.environ.get("CARTROUTE_STORE_BROWSER", "0") != "1"
        or importlib.util.find_spec("playwright") is None
    ):
        return None
    from cartroute.agents.store_browser import StoreBrowser

    return StoreBrowser(extract_llm, search_llm, settings.state_dir, relevant)


def planner_market(
    service: Any,
    user_id: str,
    area: str,
    store: Any | None = None,
    history: Any | None = None,
    memberships: Iterable[str] = (),
) -> Callable[[list[str], tuple[float, float], float], MarketView]:
    """The planner's `market` callable for one user: remembered preferences steer the price agents, recent
    receipt prices fill gaps, and the user's own chains (memberships, receipts) are always scanned."""
    from cartroute.memory.history import hints_for

    def market(items: list[str], home: tuple[float, float], radius: float) -> MarketView:
        shopped = (
            {r["chain_id"] for r in history.receipts(user_id) if r.get("chain_id")} if history else set()
        )
        return service.view(
            home,
            radius,
            items,
            area,
            hints=hints_for(store, user_id, items) if store is not None else None,
            receipt_prices=history.recent_prices(user_id, items) if history is not None else (),
            preferred=set(memberships) | shopped,
        )

    return market
