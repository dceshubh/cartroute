from cartroute.evals.price_sources import ITEMS, source_of, summarise, summary_md


def test_summary_counts_sources_and_store_ties_per_brand():
    scans = [
        {
            "brand_key": "qfc",
            "prices": [
                {"item": "milk", "source_kind": "kroger_api", "source_url": "kroger-api:products/1@705",
                 "location_scope": "store"},
                {"item": "eggs", "source_kind": "kroger_api", "source_url": "kroger-api:products/2@705",
                 "location_scope": "store"},
            ],
        },
        {
            "brand_key": "costco",
            "prices": [
                {"item": "milk", "source_kind": "delivery_app",
                 "source_url": "https://sameday.costco.com/p/1", "location_scope": "unknown"},
                {"item": "eggs", "source_kind": "store_website", "source_url": "https://www.costco.com/x.html",
                 "location_scope": "unknown", "stale": True},
            ],
            "error": None,
        },
    ]  # fmt: skip
    out = summarise(scans, {"qfc": "QFC", "costco": "Costco"}, ITEMS)
    assert out["brands"]["qfc"]["priced"] == 2 and out["brands"]["qfc"]["sources"] == {
        "kroger_api": ["Kroger API"]
    }
    assert out["brands"]["costco"]["priced"] == 1  # stale fallbacks are not fresh prices
    assert out["brands"]["costco"]["sources"] == {"delivery_app": ["sameday.costco.com"]}
    assert out["totals"] == {"kroger_api": 2, "delivery_app": 1}
    md = summary_md(out)
    assert "| QFC | 2/5 | kroger_api: Kroger API | that store 2 |" in md
    assert "| Costco | 1/5 | delivery_app: sameday.costco.com | not stated 1 |" in md


def test_source_of_names_the_domain():
    assert source_of({"source_url": "https://www.traderjoes.com/home/products/pdp/x"}) == "traderjoes.com"
    assert source_of({"source_url": "receipt:abc"}) == "receipt"
