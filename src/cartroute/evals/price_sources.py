"""Where each store's prices come from: one production market scan (strict source order, Kroger API, no price
cache), summarised per store brand by source kind, domain and how precisely the price is tied to a store.

This is a measurement, not an experiment: it answers "for which store do we get which kind of price" with a
dated run folder instead of a remembered number. Prices are real; the shopping list is a fixed staple list
chosen for the measurement, so runs go to `runs/synthetic/` like the other runs on hand-written lists.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlparse

from cartroute.evals.harness import DatasetRef, RunWriter

ITEMS = ("milk", "eggs", "bananas", "paneer", "basmati rice")
HOME = (47.6154, -122.2010)  # ZIP 98004, Bellevue WA (city centre, not anyone's address)
AREA = "98004, Bellevue, King County"

SCOPE_LABELS = {
    "store": "that store",
    "city": "same city",
    "nearby": "nearby store",
    "unknown": "not stated",
}


def source_of(row: dict[str, Any]) -> str:
    url = str(row.get("source_url") or "")
    if url.startswith("kroger-api:"):
        return "Kroger API"
    if url.startswith("receipt:"):
        return "receipt"
    return urlparse(url).netloc.removeprefix("www.") or "unknown"


def summarise(scans: Sequence[dict[str, Any]], names: dict[str, str], items: Sequence[str]) -> dict[str, Any]:
    """Per brand: items priced, and counts by (source kind, source, location scope)."""
    per: dict[str, dict[str, Any]] = {}
    totals: Counter[str] = Counter()
    for scan in scans:
        key = scan["brand_key"]
        rows = [r for r in scan.get("prices", []) if not r.get("stale")]
        kinds: Counter[str] = Counter()
        scopes: Counter[str] = Counter()
        sources: dict[str, set[str]] = defaultdict(set)
        for r in rows:
            kind = str(r.get("source_kind") or "unknown")
            kinds[kind] += 1
            totals[kind] += 1
            scopes[str(r.get("location_scope") or "unknown")] += 1
            sources[kind].add(source_of(r))
        per[key] = {
            "brand": names.get(key, key),
            "priced": len(rows),
            "of": len(items),
            "kinds": dict(kinds),
            "scopes": dict(scopes),
            "sources": {k: sorted(v) for k, v in sources.items()},
            "error": scan.get("error"),
            "dropped": len(scan.get("dropped", [])),
        }
    return {"brands": per, "totals": dict(totals), "rows": sum(totals.values())}


def summary_md(result: dict[str, Any]) -> str:
    lines = [
        "# Price sources per store (production source order, empty cache)",
        "",
        f"Items: {', '.join(ITEMS)} · home {AREA}",
        "",
        "| Store | Priced | Sources | Tied to a store |",
        "|---|---|---|---|",
    ]
    for b in sorted(result["brands"].values(), key=lambda b: (-b["priced"], b["brand"])):
        src = "; ".join(f"{k}: {', '.join(v)}" for k, v in b["sources"].items()) or (b["error"] or "none")
        scopes = ", ".join(f"{SCOPE_LABELS.get(k, k)} {n}" for k, n in b["scopes"].items()) or "-"
        lines.append(f"| {b['brand']} | {b['priced']}/{b['of']} | {src} | {scopes} |")
    t = result["totals"]
    lines += ["", f"Rows: {result['rows']} · by kind: " + ", ".join(f"{k} {n}" for k, n in sorted(t.items()))]
    return "\n".join(lines) + "\n"


def run_price_sources(
    settings: Any, chains: dict[str, Any], out_root: Path, radius_miles: float = 5.0
) -> Path:
    """LIVE: one market scan exactly as the app runs it, but with a throwaway price cache."""
    from cartroute.agents.market import build_market_service

    with TemporaryDirectory() as tmp:
        service = build_market_service(replace(settings, state_dir=Path(tmp)), chains)
        view = service.view(HOME, radius_miles, list(ITEMS), AREA)
    names = {b.key: b.name for b in view.brands}
    result = summarise(view.scans, names, ITEMS)
    writer = RunWriter(
        "price_sources",
        out_root,
        config={"items": ITEMS, "area": AREA, "radius_miles": radius_miles, "cache": "empty"},
        models={"research_search": settings.model_research, "extractor": settings.model_extractor},
        datasets=[DatasetRef("staples_5", synthetic=True, source="fixed staple list; prices are live")],
    )
    for scan in view.scans:
        writer.add(
            {
                "brand": scan["brand_key"],
                "kind": "scan",
                "error": scan.get("error"),
                "dropped": scan.get("dropped", []),
                "seconds": round(scan.get("seconds", 0.0), 1),
            }
        )
        for r in scan.get("prices", []):
            writer.add({"brand": scan["brand_key"], **{k: r.get(k) for k in (
                "item", "product_name", "price", "source_kind", "source_url", "location_scope", "location",
                "stale", "regular_price", "offers")}})  # fmt: skip
    return writer.write(summary_md(result))
