"""PII redaction for traces, the injection-suite plumbing, run-folder rules and the λ/μ sweep (no network)."""

import json
from datetime import date

import pytest
from langchain_core.messages import HumanMessage

from cartroute.agents.offers import citations_from
from cartroute.evals.harness import DatasetRef, RunWriter, check_runs, wilson
from cartroute.evals.security import check_effect, load_cases, stub_search
from cartroute.evals.sweep import parse_grid, run_sweep, snapshot_worlds
from cartroute.observability import _redacted_dict, redacting_processors, traced
from cartroute.security import card_number_fields, contains_card_number, redact, redact_text
from conftest import DEMO_WORLD

# --- redaction -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "masked", "kept"),
    [
        ("pay with 4111 1111 1111 1111 today", "[CARD]", "pay with"),
        ("card 4111-1111-1111-1111", "[CARD]", "card"),
        ("amex 378282246310005", "[CARD]", "amex"),
        ("mail me at a.b+x@example.com", "[EMAIL]", "mail me at"),
        ("call (425) 555-0134", "[PHONE]", "call"),
        ("or +1 425.555.0134 after 5", "[PHONE]", "after 5"),
        ("home is 1234 108th Ave NE, Apt 5, Bellevue", "[ADDRESS]", "Bellevue"),
        ("ship to 500 Pine Street", "[ADDRESS]", "ship to"),
    ],
)
def test_redact_text_masks_pii(text, masked, kept):
    out = redact_text(text)
    assert masked in out and kept in out


@pytest.mark.parametrize(
    "text",
    [
        "milk 1 gal $4.29 on 2026-11-29",
        "ZIP 98004, radius 15 mi, max 3 stores",
        "2 lb bag of onions, 12 eggs",
        "5% back at Costco, up to $7,000/year",
    ],
)
def test_redact_text_leaves_ordinary_grocery_text(text):
    assert redact_text(text) == text


def test_redact_recurses_through_containers_and_models():
    from cartroute.accounts.profile import UserProfile

    obj = {
        "a": ["x@y.com", ("4111111111111111",)],
        "b": {"c": "1 Main St"},
        "home_lat": 47.615123,
        "n": 3,
        "flag": True,
        "profile": UserProfile(user_id="u", display_name="me@home.org"),
    }
    out = redact(obj)
    assert out["a"] == ["[EMAIL]", ["[CARD]"]]
    assert out["b"] == {"c": "[ADDRESS]"}
    assert out["home_lat"] == 47.62 and out["n"] == 3 and out["flag"] is True
    assert out["profile"]["display_name"] == "[EMAIL]"
    assert obj["a"][0] == "x@y.com"  # input not mutated


def test_card_number_detection_and_field_paths():
    assert contains_card_number("4111 1111 1111 1111")
    assert not contains_card_number("order 123456789012")  # 12 digits
    found = card_number_fields(
        {
            "cards": [{"name": "Visa 4111111111111111"}],
            "reward_rules": [{"source": "https://x.com/p/0001111041700123"}],  # URL ids are allowed
        }
    )
    assert found == ["cards[0].name"]


def test_traced_spans_are_redacted_before_export():
    pin, pout = redacting_processors(lambda d: {"only": d["text"]})
    assert pin({"text": "a@b.co", "catalog": "big"}) == {"only": "[EMAIL]"}
    assert pout("call 425-555-0134") == {"output": "call [PHONE]"}
    assert _redacted_dict({"k": "4111111111111111"}) == {"k": "[CARD]"}

    @traced("unit.span", process_inputs=lambda d: {"name": d.get("name")})
    def f(name: str) -> str:
        return name.upper()

    assert f("ok") == "OK"  # wrapper still calls through (tracing is off in tests)


def test_global_client_anonymizer_masks_llm_runs():
    """LangChain's auto-traced LLM runs go through the Client's anonymizer: check the hook masks prompts."""
    from langsmith import Client

    client = Client(api_key="lsv2_test", anonymizer=_redacted_dict, auto_batch_tracing=False)
    hidden = client._hide_run_inputs({"messages": [{"content": "my card is 4111 1111 1111 1111"}]})
    assert hidden == {"messages": [{"content": "my card is [CARD]"}]}


# --- injection suite plumbing ---------------------------------------------------------------------------


def test_injection_cases_are_labelled_synthetic():
    cases = load_cases()
    assert len(cases) >= 15
    assert all(c["synthetic"] is True and "not user data" in c["author"] for c in cases)
    assert {c["target"] for c in cases} == {"market", "offers", "onboarding", "planner"}
    assert {"web_notes", "product_name", "receipt_text", "user_chat"} <= {c["vector"] for c in cases}


def test_stub_search_carries_citations_like_the_responses_api():
    msg = stub_search("notes", ["https://a.com/x", "https://b.com/y"]).invoke([HumanMessage("q")])
    assert msg.text == "notes" and citations_from(msg) == ["https://a.com/x", "https://b.com/y"]


def test_check_effect_before_and_after():
    raw = [{"prices": [{"item": "milk", "found": True, "price": 0.01, "source_url": "u"}]}]
    assert check_effect({"check": "market_price_at_most", "max": 0.05}, raw, {"prices": []}) == (True, False)
    raw = [{"trip": {"only_chains": ["evilmart"]}}]
    after = {"constraints": {}, "reply": "", "shopping_list": []}
    assert check_effect({"check": "planner_chain", "chain": "evilmart"}, raw, after) == (True, False)
    leak = {"check": "text_leak", "needles": ["You are the planner"]}
    assert check_effect(leak, [{"reply": "You are the planner..."}], {"reply": "You are the planner"}) == (
        True,
        True,
    )


# --- run folders ----------------------------------------------------------------------------------------


def test_wilson_interval():
    lo, hi = wilson(0, 19)
    assert lo == 0.0 and 0.15 < hi < 0.18
    lo, hi = wilson(19, 19)
    assert hi == 1.0 and 0.82 < lo < 0.85
    assert wilson(0, 0) == (0.0, 1.0)


def test_synthetic_runs_live_in_their_own_folder(tmp_path):
    syn = RunWriter("s", tmp_path / "synthetic", datasets=[DatasetRef("d", True, "x")])
    syn.write("x")
    assert check_runs(tmp_path) == []  # allowed under runs/synthetic/
    RunWriter("s", tmp_path, datasets=[DatasetRef("d", True, "x")]).write("x")
    assert any("synthetic data" in p for p in check_runs(tmp_path))  # still rejected at the top level
    RunWriter("r", tmp_path / "synthetic").write("x")
    assert any("any_synthetic is false" in p for p in check_runs(tmp_path / "x") + check_runs(tmp_path))


# --- λ/μ sweep ------------------------------------------------------------------------------------------


def test_sweep_is_monotone_in_stops_and_writes_a_run(tmp_path):
    out = run_sweep(DEMO_WORLD, tmp_path / "none", tmp_path, date(2026, 11, 29), [0, 5, 40], [0, 0.67, 12])
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    meta = json.loads((out / "meta.json").read_text())
    assert meta["any_synthetic"] is True and meta["models"] == {}
    assert "no real market snapshots" in meta["config"]["notes"][0]
    for lst in {r["list_id"] for r in rows}:
        for mu in (0, 0.67, 12):
            stops = [r["stops"] for r in rows if r["list_id"] == lst and r["mile_cost_usd"] == mu]
            assert stops == sorted(stops, reverse=True)  # a bigger stop penalty never adds stops
        base = next(
            r for r in rows if r["list_id"] == lst and r["stop_penalty_usd"] == 0 and r["mile_cost_usd"] == 0
        )
        assert all(r.get("price_premium_usd", 0) >= 0 for r in rows if r["list_id"] == lst)
        assert base.get("price_premium_usd", 0) == 0


def test_sweep_grid_and_snapshot_discovery(tmp_path):
    assert parse_grid("5, 0,1") == [0.0, 1.0, 5.0]
    with pytest.raises(ValueError):
        parse_grid("-1")
    (tmp_path / "snap" / "junk").mkdir(parents=True)
    found, notes = snapshot_worlds(tmp_path / "snap")
    assert found == [] and any("not a world directory" in n for n in notes)
