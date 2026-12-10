import json
from pathlib import Path

from cartroute.agents.market import not_a_price_page
from cartroute.evals.golden_requests import norm, run_golden, score
from cartroute.evals.price_quality import (
    NO_RESULT,
    REVALIDATED,
    code_of,
    error_codes,
    load_run,
    run_price_quality,
    stability,
    store_accuracy,
)

ITEMS = ["milk", "eggs", "bananas"]


def _run(root: Path, name: str, rows: list[dict]) -> Path:
    d = root / f"{name}_price_sources"
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"config": {"items": ITEMS}}))
    (d / "results.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return d


def _price(brand: str, item: str, price: float, url: str, kind: str = "delivery_app", scope: str = "store"):
    return {"brand": brand, "item": item, "price": price, "source_url": url, "source_kind": kind,
            "location_scope": scope, "product_name": f"{item} x"}  # fmt: skip


def test_category_search_and_storefront_pages_are_not_price_pages():
    assert not_a_price_page("https://www.target.com/c/eggs/-/N-5x") == "a category page, not a product page"
    assert not_a_price_page("https://www.target.com/s/basmati%2Brice")
    assert not_a_price_page("https://www.walmart.com/c/kp/paneer")
    assert not_a_price_page("https://www.instacart.com/store/walmart/storefront?x=1")
    assert not_a_price_page("https://www.target.com/p/-/A-13276134") is None
    assert not_a_price_page("https://www.instacart.com/store/walmart/products/1-milk") is None


def test_dropped_reasons_map_to_codes():
    assert code_of("[website] milk: wholefoodsmarket.com cited a category page, not a product page") == (
        "source.category_page"
    )
    assert code_of("[website] paneer: traderjoes.com cited a home page") == "source.home_page"
    assert code_of("[delivery] search returned no cited pages") == "source.no_citation"
    assert code_of("eggs: evidence does not state 2.29") == "evidence.price_not_quoted"


def test_error_codes_stability_and_accuracy(tmp_path):
    a = _run(tmp_path, "1", [
        {"brand": "safeway", "kind": "scan", "error": None,
         "dropped": ["[website] bananas: safeway.com cited a home page"]},
        _price("safeway", "milk", 4.69, "https://www.doordash.com/store/1"),
        _price("safeway", "eggs", 1.99, "https://www.doordash.com/store/1"),
        {"brand": "target", "kind": "scan", "error": None, "dropped": []},
        _price("target", "milk", 2.99, "https://www.target.com/c/milk/-/N-1", "store_website", "unknown"),
    ])  # fmt: skip
    b = _run(tmp_path, "2", [
        {"brand": "safeway", "kind": "scan", "error": None, "dropped": []},
        _price("safeway", "milk", 4.69, "https://www.doordash.com/store/1"),
        _price("safeway", "bananas", 0.32, "https://www.doordash.com/store/1"),
        {"brand": "target", "kind": "scan", "error": "timeout", "dropped": []},
    ])  # fmt: skip
    runs = [load_run(a), load_run(b)]
    codes = error_codes(runs)
    assert codes["unpriced"]["source.home_page"] == 1  # safeway bananas, run 1
    assert codes["unpriced"][REVALIDATED] == 1  # target milk from a category page, re-validated
    assert codes["unpriced"]["scan.error"] == 3  # target, run 2
    assert codes["unpriced"][NO_RESULT] == 3
    assert codes["accepted_but_not_product_page"] == {"target": 1}

    stab = stability(runs)
    milk = next(r for r in stab["rows"] if r["brand"] == "safeway" and r["item"] == "milk")
    assert milk["priced"] == 2 and milk["spread"] == 0.0
    assert stab["always_priced"] == 1 and stab["ever_priced"] == 3

    truth = {"rows": [
        {"brand": "safeway", "item": "milk", "price": 4.29},
        {"brand": "safeway", "item": "bananas", "price": 0.18},
        {"brand": "safeway", "item": "eggs", "price": 1.99, "product_differs": True},
    ]}  # fmt: skip
    acc = store_accuracy(runs, truth)
    assert acc["compared"] == 3 and acc["within"] == 0  # 4.69 vs 4.29 twice, 0.32 vs 0.18
    assert any(not r["comparable"] for r in acc["rows"])  # the eggs row is listed, not counted

    out = run_price_quality([a, b], tmp_path / "out", truth_path=None)
    assert "Why a store-item pair has no price" in (out / "summary.md").read_text()


def test_golden_scoring_is_one_binary_check_per_field():
    turn = {"intent": "plan_trip", "add_items": [{"name": "Atta", "quantity": None},
            {"name": "toor dal", "quantity": None}, {"name": "ghee", "quantity": None}],
            "trip": {"day": "Sunday", "max_stops": 2, "avoid_chains": ["whole_foods"]}}  # fmt: skip
    expect = {"intent": "plan_trip", "items": ["atta", "toor dal", "ghee"], "day": "sunday", "max_stops": 2,
              "avoid_chains": ["whole_foods"]}  # fmt: skip
    assert all(score(turn, expect).values())
    assert not score({**turn, "intent": "edit"}, expect)["intent"]
    assert norm("Bananas") == "banana" and norm("organic A2 milk") == "milk" and norm("tomatoes") == "tomato"
    capped = score(
        {"intent": "log_items", "add_items": [{"name": "wine", "quantity": 50}]}, {}, max_quantity=20
    )
    assert capped == {"quantity_cap": False}


def test_golden_run_counts_errors_as_failures(tmp_path):
    golden = tmp_path / "g.yaml"
    golden.write_text(
        "synthetic: true\nreviewed_by: null\ncases:\n"
        "  - {id: a, message: 'milk', expect: {intent: log_items, items: [milk]}}\n"
        "  - {id: b, message: 'boom', expect: {intent: question}}\n"
    )

    def understand(case):
        if case["id"] == "b":
            raise ValueError("bad output")
        return {"intent": "log_items", "add_items": [{"name": "milk"}], "trip": {}}

    out = run_golden(understand, tmp_path / "runs", {"planner": "test"}, repeats=2, path=golden)
    text = (out / "summary.md").read_text()
    assert "Pass rate: 2/4" in text and "valid_output" in text
