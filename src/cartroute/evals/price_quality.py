"""Price-scan quality from repeated `price_sources` run folders: error coding and stability.

Error coding: every store-item pair that ends without a fresh price gets one code,
from the reason the price agent recorded (a dropped row) or, when nothing was recorded, "no result". The
codes are counted and ranked so the tallest bar is fixed first.

Store accuracy: each agent price compared with the price the chain's own website shows for the selected
store (`evals/datasets/real/store_prices_verified.yaml`, read in a browser). This is the trust question:
is the number the planner optimises over the number you'd pay at that store?

Stability (the same input several times): the same scan repeated N times with an empty cache.
Per store-item pair: how often it was priced, how much the price moved, and whether the source kind stayed
the same. Web search returns different pages per call, so this measures how much a single scan can be
trusted, and why the planner caches prices for a trip.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from cartroute.agents.market import not_a_price_page
from cartroute.evals.harness import DatasetRef, RunWriter, wilson

# (code, pattern on the dropped reason) in priority order; the first match wins.
CODES: tuple[tuple[str, str], ...] = (
    ("source.home_page", r"cited a home page"),
    ("source.category_page", r"cited a (category|aisle|collection|department)"),
    ("source.search_page", r"cited a (search|results)"),
    ("source.store_page", r"cited a (store|stores|location|weekly)"),
    ("source.storefront_page", r"cited a storefront"),
    ("source.other_non_product_page", r"cited a .* page"),
    ("source.not_allowed_in_tier", r"not allowed in the"),
    ("source.no_citation", r"no cited source|search returned no cited pages"),
    ("evidence.price_not_quoted", r"does not state|no evidence sentence|evidence is not in the notes"),
    ("price.implausible", r"implausible price"),
    ("item.not_on_list", r"isn't on the list"),
)
NO_RESULT = "search.no_result"
REVALIDATED = "source.non_product_page_accepted_then"
SCAN_ERROR = "scan.error"
EXPLAIN = {
    "source.home_page": "The cited URL was the site's home page",
    "source.category_page": "A category or aisle page: many products, no single price",
    "source.search_page": "A search-results page",
    "source.store_page": "A store-locator or weekly-ad landing page",
    "source.storefront_page": "A chain's storefront on a delivery app, not one product",
    REVALIDATED: "Accepted when the scan ran; cites a category, search or storefront page (rule added later)",
    "source.other_non_product_page": "Another non-product page",
    "source.not_allowed_in_tier": "A domain outside this source tier (e.g. a blog in the website pass)",
    "source.no_citation": "The search returned no citable page",
    "evidence.price_not_quoted": "The price was not quoted in the page notes",
    "price.implausible": "Outside the plausible range for the item",
    "item.not_on_list": "The agent priced something that wasn't asked for",
    NO_RESULT: "Nothing found and no reason recorded (the store doesn't list it online, or search missed it)",
    SCAN_ERROR: "The store's scan failed (timeout, API error)",
}


def code_of(reason: str) -> str:
    for code, pattern in CODES:
        if re.search(pattern, reason, re.I):
            return code
    return "other"


def _item_of(reason: str, items: Sequence[str]) -> str | None:
    text = re.sub(r"^\[[^\]]*\]\s*", "", reason)  # drop the "[website]" tier prefix
    for item in sorted(items, key=len, reverse=True):
        if text.lower().startswith(item.lower() + ":") or text.lower().startswith(f"'{item.lower()}'"):
            return item
    return None


def load_run(path: Path) -> dict[str, Any]:
    """A price_sources run folder: per brand, its scan row (error, dropped) and its fresh prices by item."""
    meta = json.loads((path / "meta.json").read_text())
    brands: dict[str, dict[str, Any]] = defaultdict(lambda: {"scan": None, "prices": {}, "audited_out": []})
    for line in (path / "results.jsonl").read_text().splitlines():
        row = json.loads(line)
        b = brands[row["brand"]]
        if row.get("kind") == "scan":
            b["scan"] = row
        elif (
            row.get("source_kind")
            != "store_browser"  # read on the results page itself, with the store chosen
            and row.get("source_url")
            and not_a_price_page(str(row["source_url"]))
        ):
            b["audited_out"].append(row["item"])  # the current page rules reject this source
        elif not row.get("stale"):
            b["prices"][row["item"]] = row
    items = list(meta.get("config", {}).get("items") or [])
    return {"id": path.name, "items": items, "brands": dict(brands)}


def error_codes(runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """One code per unpriced (run, brand, item); dropped reasons for priced items count separately."""
    unpriced: Counter[str] = Counter()
    per_brand: dict[str, Counter[str]] = defaultdict(Counter)
    rejected_rows: Counter[str] = Counter()
    pairs = 0
    audit: Counter[str] = Counter()  # rows accepted then that the current page rules reject
    for run in runs:
        for brand, b in run["brands"].items():
            if b["audited_out"]:
                audit[brand] += len(b["audited_out"])
            scan = b["scan"] or {}
            reasons: dict[str, str] = {}
            for reason in scan.get("dropped") or []:
                rejected_rows[code_of(reason)] += 1
                item = _item_of(reason, run["items"])
                if item and item not in reasons:
                    reasons[item] = code_of(reason)
            for item in run["items"]:
                pairs += 1
                if item in b["prices"]:
                    continue
                if scan.get("error"):
                    code = SCAN_ERROR
                elif item in b["audited_out"]:
                    code = REVALIDATED
                else:
                    code = reasons.get(item, NO_RESULT)
                unpriced[code] += 1
                per_brand[brand][code] += 1
    return {
        "pairs": pairs,
        "unpriced": dict(unpriced.most_common()),
        "rejected_rows": dict(rejected_rows.most_common()),
        "per_brand": {k: dict(v.most_common()) for k, v in sorted(per_brand.items())},
        "accepted_but_not_product_page": dict(audit.most_common()),
    }


def stability(runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Per (brand, item): times priced, price spread, source kinds seen; plus overall agreement figures."""
    n = len(runs)
    pairs: dict[tuple[str, str], list[dict[str, Any] | None]] = defaultdict(list)
    brands = sorted({b for r in runs for b in r["brands"]})
    items = runs[0]["items"] if runs else []
    for run in runs:
        for brand in brands:
            prices = run["brands"].get(brand, {}).get("prices", {})
            for item in items:
                pairs[(brand, item)].append(prices.get(item))
    rows = []
    for (brand, item), seen in sorted(pairs.items()):
        hits = [r for r in seen if r]
        values = [float(r["price"]) for r in hits if r.get("price") is not None]
        kinds = sorted({str(r.get("source_kind")) for r in hits})
        spread = (max(values) - min(values)) / min(values) if len(values) > 1 and min(values) > 0 else 0.0
        rows.append(
            {
                "brand": brand,
                "item": item,
                "priced": len(hits),
                "runs": n,
                "min": min(values) if values else None,
                "max": max(values) if values else None,
                "spread": round(spread, 3),
                "kinds": kinds,
                "products": len({str(r.get("product_name")) for r in hits}),
            }
        )
    ever = [r for r in rows if r["priced"]]
    always = [r for r in rows if r["priced"] == n]
    multi = [r for r in rows if r["priced"] >= 2]
    same_price = [r for r in multi if r["spread"] <= 0.05]
    same_kind = [r for r in multi if len(r["kinds"]) == 1]
    per_run = [sum(1 for r in run["brands"].values() for _ in r["prices"]) for run in runs]
    return {
        "runs": n,
        "pairs": len(rows),
        "priced_per_run": per_run,
        "ever_priced": len(ever),
        "always_priced": len(always),
        "consistency": len(always) / len(ever) if ever else 0.0,
        "consistency_ci": wilson(len(always), len(ever)),
        "multi": len(multi),
        "price_within_5pct": len(same_price),
        "same_source_kind": len(same_kind),
        "rows": rows,
    }


TRUTH = Path("evals/datasets/real/store_prices_verified.yaml")


def load_truth(path: Path = TRUTH) -> dict[str, Any]:
    import yaml

    return yaml.safe_load(path.read_text())


def store_accuracy(
    runs: Sequence[dict[str, Any]], truth: dict[str, Any], tol: float = 0.05
) -> dict[str, Any]:
    """Agent price vs the store-selected website price, per run and pooled; grouped by source kind."""
    by_key = {(t["brand"], t["item"]): t for t in truth["rows"]}
    rows = []
    for run in runs:
        for (brand, item), t in by_key.items():
            got = run["brands"].get(brand, {}).get("prices", {}).get(item)
            if not got or got.get("price") is None:
                continue
            err = (float(got["price"]) - t["price"]) / t["price"]
            rows.append(
                {
                    "run": run["id"],
                    "brand": brand,
                    "item": item,
                    "agent": float(got["price"]),
                    "store": t["price"],
                    "error": round(err, 3),
                    "source_kind": got.get("source_kind"),
                    "agent_says_store": got.get("location_scope") == "store",
                    "comparable": not (t.get("product_differs") or t.get("store_differs")),
                    "in_store": t.get("in_store", True),
                }
            )
    comp = [r for r in rows if r["comparable"]]
    ok = [r for r in comp if abs(r["error"]) <= tol]
    kinds: dict[str, dict[str, Any]] = {}
    for kind in sorted({str(r["source_kind"]) for r in comp}):
        ks = [r for r in comp if str(r["source_kind"]) == kind]
        kinds[kind] = {
            "n": len(ks),
            "within": sum(abs(r["error"]) <= tol for r in ks),
            "median_abs_error": sorted(abs(r["error"]) for r in ks)[len(ks) // 2],
            "mean_error": sum(r["error"] for r in ks) / len(ks),
        }
    return {
        "tolerance": tol,
        "truth_rows": len(by_key),
        "compared": len(comp),
        "within": len(ok),
        "within_ci": wilson(len(ok), len(comp)),
        "by_kind": kinds,
        "not_in_store": sum(1 for r in rows if not r["in_store"]),
        "rows": rows,
    }


def accuracy_md(acc: dict[str, Any]) -> list[str]:
    lo, hi = acc["within_ci"]
    n = acc["compared"]
    lines = [
        "",
        "## Store accuracy: agent price vs the store's own website",
        "",
        f"Ground truth: {acc['truth_rows']} prices read on safeway.com, target.com, walmart.com and "
        "wholefoodsmarket.com with a store selected. Every agent row for the same store and item, across the "
        "runs, is compared (rows whose product or store differs from the truth are listed but not counted).",
        "",
        f"- Within {acc['tolerance']:.0%} of the store's price: {acc['within']}/{n} "
        f"({acc['within'] / n:.0%}, 95% CI {lo:.0%}–{hi:.0%})."
        if n
        else "- No comparable rows.",
    ]
    for kind, k in acc["by_kind"].items():
        lines.append(
            f"- {kind}: {k['within']}/{k['n']} within; median |error| {k['median_abs_error']:.0%}; "
            f"mean error {k['mean_error']:+.0%}"
        )
    if acc["not_in_store"]:
        lines.append(
            f"- {acc['not_in_store']} agent rows priced an item the store does not stock (online only)."
        )
    lines += [
        "",
        "| Store | Item | Agent | Store price | Error | Source | Agent says 'this store' | Counted |",
        "|---|---|---:|---:|---:|---|---|---|",
    ]
    seen = set()
    for r in acc["rows"]:
        key = (r["brand"], r["item"], r["agent"], r["source_kind"])
        if key in seen:
            continue
        seen.add(key)
        lines.append(
            f"| {r['brand']} | {r['item']} | ${r['agent']:.2f} | ${r['store']:.2f} | {r['error']:+.0%} | "
            f"{r['source_kind']} | {'yes' if r['agent_says_store'] else 'no'} | "
            f"{'yes' if r['comparable'] else 'no'}{'' if r['in_store'] else ' (online only)'} |"
        )
    return lines


def _bar(n: int, top: int, width: int = 30) -> str:
    return "█" * max(1, round(width * n / top)) if n else ""


def summary_md(
    codes: dict[str, Any], stab: dict[str, Any], run_ids: Sequence[str], acc: dict[str, Any] | None = None
) -> str:
    lines = [
        "# Price scans: error coding and stability",
        "",
        f"{len(run_ids)} identical scans (5 staples × every brand within 5 mi, empty cache), run folders:",
        *[f"- `{r}`" for r in run_ids],
        "",
        "## Why a store-item pair has no price (ranked)",
        "",
        f"{codes['pairs']} store-item pairs across the runs; "
        f"{sum(codes['unpriced'].values())} ended without a fresh price.",
        "",
        "| Code | Pairs | | Meaning |",
        "|---|---:|---|---|",
    ]
    top = max(codes["unpriced"].values(), default=1)
    for code, n in codes["unpriced"].items():
        lines.append(f"| `{code}` | {n} | {_bar(n, top)} | {EXPLAIN.get(code, '')} |")
    if codes["rejected_rows"]:
        lines += ["", "Rows the checks rejected (a pair can lose several rows before it ends unpriced):", ""]
        lines += [f"- `{c}`: {n}" for c, n in codes["rejected_rows"].items()]
    audit = codes.get("accepted_but_not_product_page") or {}
    if audit:
        lines += [
            "",
            f"Re-validated: {sum(audit.values())} rows accepted when they ran cite a page the current rules "
            "reject (category, search or storefront pages); they count as unpriced here: "
            + ", ".join(f"{b} {n}" for b, n in audit.items())
            + ".",
        ]
    s = stab
    lo, hi = s["consistency_ci"]
    lines += [
        "",
        "## Stability across identical runs",
        "",
        f"- Priced pairs per run: {', '.join(map(str, s['priced_per_run']))} (of {s['pairs']}).",
        f"- Pairs priced in at least one run: {s['ever_priced']}; in every run: {s['always_priced']} "
        f"→ consistency {s['consistency']:.0%} (95% CI {lo:.0%}–{hi:.0%}).",
        f"- Of {s['multi']} pairs priced in 2+ runs: price within 5% every time {s['price_within_5pct']}; "
        f"same source kind every time {s['same_source_kind']}.",
        "",
        "| Store | Item | Priced | Price range | Spread | Source kinds | Products seen |",
        "|---|---|---:|---|---:|---|---:|",
    ]
    for r in s["rows"]:
        if not r["priced"]:
            continue
        rng = f"${r['min']:.2f}–${r['max']:.2f}" if r["min"] is not None else "-"
        lines.append(
            f"| {r['brand']} | {r['item']} | {r['priced']}/{r['runs']} | {rng} | {r['spread']:.0%} | "
            f"{', '.join(r['kinds'])} | {r['products']} |"
        )
    if acc:
        lines += accuracy_md(acc)
    return "\n".join(lines) + "\n"


def run_price_quality(run_dirs: Sequence[Path], out_root: Path, truth_path: Path | None = TRUTH) -> Path:
    """Offline: analyse existing price_sources run folders (no API calls)."""
    runs = [load_run(p) for p in sorted(run_dirs)]
    if not runs:
        raise ValueError("no price_sources run folders given")
    codes, stab = error_codes(runs), stability(runs)
    truth = load_truth(truth_path) if truth_path and truth_path.exists() else None
    acc = store_accuracy(runs, truth) if truth else None
    writer = RunWriter(
        "price_quality",
        out_root,
        config={"runs": [r["id"] for r in runs]},
        datasets=[
            DatasetRef("staples_5", synthetic=True, source="price_sources run folders; prices are live"),
            *(
                [DatasetRef("store_prices_verified", synthetic=False, source=truth["source"])]
                if truth
                else []
            ),
        ],
    )
    for code, n in codes["unpriced"].items():
        writer.add({"kind": "error_code", "code": code, "pairs": n})
    for row in stab["rows"]:
        writer.add({"kind": "stability", **row})
    writer.add({"kind": "totals", **{k: v for k, v in stab.items() if k != "rows"}})
    if acc:
        for row in acc["rows"]:
            writer.add({"kind": "store_accuracy", **row})
    return writer.write(summary_md(codes, stab, [r["id"] for r in runs], acc))


def price_source_runs(root: Path) -> list[Path]:
    return sorted(p for p in root.glob("*_price_sources") if (p / "results.jsonl").exists())
