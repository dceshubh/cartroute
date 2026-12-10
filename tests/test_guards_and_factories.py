"""PII redaction edge cases, tracing client wiring, receipt PDFs, market factories and RESULTS.md edge cases.

All values are SYNTHETIC. Nothing here calls OpenAI, Kroger or OpenStreetMap.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, replace

import pytest
from pydantic import BaseModel

from cartroute.agents.market import MarketService, build_market_service, planner_market
from cartroute.agents.receipts import ReceiptLineOut, ReceiptOut, extract_receipt, file_to_content
from cartroute.config import Settings
from cartroute.data.world import DEFAULT_CHAINS, load_chains
from cartroute.evals.results import collect, headline, render, write_results
from cartroute.observability import install_redacting_client, redacting_processors
from cartroute.security import card_number_fields, contains_card_number, redact, redact_text

CHAINS = load_chains(DEFAULT_CHAINS)

# --- security.redact ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "pi is 3.14159265358979323",  # a long decimal is not a card number
        "order 123456789012",  # 12 digits: too short for a card, too long for a phone
        "aisle 12, 3 for $10",
        "1 gallon at 2 stores",
    ],
)
def test_redact_text_keeps_non_pii_numbers(text):
    assert redact_text(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("4111111111111111", "[CARD]"),
        ("a 19-digit 4111111111111111123 run", "a 19-digit [CARD] run"),
        ("425-555-0134 or a@b.co", "[PHONE] or [EMAIL]"),
        ("700 5th Ave, Seattle", "[ADDRESS], Seattle"),
        ("12 Main St. Suite 4B", "[ADDRESS]"),
    ],
)
def test_redact_text_masks_exactly_the_pii(text, expected):
    assert redact_text(text) == expected


@dataclass
class Note:
    who: str
    home_lat: float


class Opaque:
    pass


class Row(BaseModel):
    email: str
    home_lon: float


def test_redact_edge_cases():
    deep: list = ["4111 1111 1111 1111"]
    for _ in range(45):
        deep = [deep]
    out = redact(deep)
    while isinstance(out, list):
        out = out[0]
    assert out == "[TRUNCATED]"  # deep nesting is cut off, never echoed unmasked

    assert redact({"home_lat": 47.61234, "home_lon": 47, "lat": 47.61234}) == {
        "home_lat": 47.61,  # rounded to ~1 km
        "home_lon": 47,  # only floats are rounded
        "lat": 47.61234,  # other keys untouched
    }
    assert redact(("x@y.com", 1)) == ["[EMAIL]", 1]  # tuples come back as lists
    assert redact({"b@c.io", "plain"}) == ["[EMAIL]", "plain"]  # sets sorted for stable traces
    assert redact(Note("me@x.org", 47.6789)) == {"who": "[EMAIL]", "home_lat": 47.68}
    assert redact(Row(email="me@x.org", home_lon=-122.2049)) == {"email": "[EMAIL]", "home_lon": -122.2}
    o = Opaque()
    assert redact(o) is o and redact(None) is None and redact(True) is True


def test_card_number_fields_paths_and_url_exemption():
    assert not contains_card_number("ZIP 98004")
    assert card_number_fields("4111 1111 1111 1111") == ["<value>"]
    obj = {
        "source": "https://shop.example/p/12345678901234567",  # product id in a URL: allowed
        "source_ref": "receipt 4111111111111111",  # not a URL: flagged
        "notes": ["fine", "card 4111-1111-1111-1111"],
        "row": Row(email="x", home_lon=0.0),
    }
    assert card_number_fields(obj) == ["source_ref", "notes[1]"]
    assert card_number_fields(Row(email="4111111111111111", home_lon=0.0)) == ["email"]


# --- observability --------------------------------------------------------------------------------------


def test_install_redacting_client_masks_every_export(monkeypatch):
    import langsmith

    made, configured = {}, []

    class FakeClient:
        def __init__(self, **kw):
            made.update(kw)

    monkeypatch.setattr(langsmith, "Client", FakeClient)
    monkeypatch.setattr(langsmith, "configure", lambda client: configured.append(client))
    client = install_redacting_client("lsv2_fake")
    assert made["api_key"] == "lsv2_fake" and configured == [client]
    anonymize = made["anonymizer"]
    assert anonymize({"prompt": "call 425-555-0134"}) == {"prompt": "call [PHONE]"}
    assert anonymize("plain a@b.co") == {"output": "plain [EMAIL]"}  # non-dicts are wrapped


def test_redacting_processors_run_the_callers_processor_first():
    pin, pout = redacting_processors(
        process_inputs=lambda d: {k: v for k, v in d.items() if k != "image"},
        process_outputs=lambda o: {"text": o.upper()},
    )
    assert pin({"image": b"...", "note": "me@x.org"}) == {"note": "[EMAIL]"}
    assert pout("ship to 500 pine street") == {"text": "SHIP TO [ADDRESS]"}
    plain_in, plain_out = redacting_processors()
    assert plain_in({"a": "x@y.com"}) == {"a": "[EMAIL]"} and plain_out(3) == {"output": 3}


# --- receipts: PDF path ---------------------------------------------------------------------------------


def text_pdf(*lines: str, blank: bool = False) -> bytes:
    """A one-page PDF with a real text layer (Helvetica), built with pypdf."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    w = PdfWriter()
    page = w.add_blank_page(612, 792)
    if not blank:
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): w._add_object(font)})}
        )
        ops = " ".join(f"({ln}) Tj 0 -14 Td" for ln in lines)
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 720 Td {ops} ET".encode())
        page[NameObject("/Contents")] = w._add_object(stream)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_pdf_receipts_are_sent_as_text_not_images():
    pdf = text_pdf("COSTCO WHOLESALE BELLEVUE", "KS ORG A2 MILK 12.99", "SUBTOTAL 12.99")
    [part] = file_to_content(pdf, "Receipt.PDF")  # extension match is case-insensitive
    assert part["type"] == "text" and part["text"].startswith("Receipt text:\n")
    assert "KS ORG A2 MILK 12.99" in part["text"]

    seen = {}

    class FakeExtractor:
        def with_structured_output(self, schema):
            return self

        def invoke(self, messages):
            seen["content"] = messages[1].content
            return ReceiptOut(
                store_name="Costco Wholesale Bellevue",
                purchased_at="2026-11-20",
                subtotal=12.99,
                lines=[ReceiptLineOut(raw_text="KS ORG A2 MILK", item="A2 Milk", line_total=12.99)],
            ).model_dump()  # a dict, as some providers return: validated by the agent

    r = extract_receipt(pdf, "r.pdf", FakeExtractor(), list(CHAINS.values()))
    assert [c["type"] for c in seen["content"]] == ["text", "text"]  # no image part for a PDF
    assert r.chain_id == "costco" and r.reconciled is True and r.lines[0].item == "a2 milk"


def test_pdf_text_is_capped_and_textless_pdfs_are_refused():
    [part] = file_to_content(text_pdf(*(["X" * 90] * 300)), "long.pdf")
    assert len(part["text"]) <= len("Receipt text:\n") + 20000
    with pytest.raises(ValueError, match="no text layer"):
        file_to_content(text_pdf(blank=True), "scan.pdf")


@pytest.mark.parametrize(
    ("name", "mime"),
    [("a.webp", "image/webp"), ("a.JPG", "image/jpeg"), ("a.jpeg", "image/jpeg"), ("a.png", "image/png")],
)
def test_image_receipts_get_the_right_mime_type(name, mime):
    [part] = file_to_content(b"img", name)
    assert part["image_url"]["url"].startswith(f"data:{mime};base64,")


# --- market factories -----------------------------------------------------------------------------------


def test_build_market_service_offline_has_no_agents_and_no_kroger(tmp_path):
    svc = build_market_service(Settings(state_dir=tmp_path, max_brands=4), list(CHAINS.values()))
    assert isinstance(svc, MarketService)
    assert svc.search_llm is None and svc.extract_llm is None and svc.kroger_factory is None
    assert svc.max_brands == 4 and set(svc.chains) == set(CHAINS)
    assert svc.discovery.cache_dir == tmp_path / "cache"
    assert svc.cache is not None and (tmp_path / "market.sqlite").exists()


def test_build_market_service_live_wires_models_kroger_and_ttl(tmp_path, monkeypatch):
    made = []
    monkeypatch.setattr("cartroute.llm.search_model", lambda s, *a, **k: made.append("search") or "S")
    monkeypatch.setattr("cartroute.llm.chat_model", lambda role, s, *a, **k: made.append(role) or "X")
    s = Settings(
        llm_provider="openai",
        openai_api_key="sk-fake",
        kroger_client_id="id",
        kroger_client_secret="secret",
        state_dir=tmp_path,
    )
    svc = build_market_service(s, CHAINS, ttl_s=60)  # a dict of chains works too
    assert svc.extract_llm == "X" and made == ["extractor"]  # search models are built per domain set
    assert svc.search_llm.for_domains(["safeway.com"]) == "S" and made == ["extractor", "search"]
    assert svc.search_llm.for_domains(["safeway.com"]) == "S" and made.count("search") == 1  # reused
    assert svc.cache.ttl_s == 60
    kroger = svc.kroger_factory()  # a fresh client per scan; nothing is fetched until it's used
    try:
        assert kroger.client_id == "id" and kroger.client_secret == "secret"
    finally:
        kroger.close()
    no_kroger = build_market_service(replace(s, kroger_client_secret=None), CHAINS)
    assert no_kroger.kroger_factory is None


class RecordingService:
    def __init__(self):
        self.calls = []

    def view(self, home, radius, items, area, hints=None, receipt_prices=(), preferred=()):
        self.calls.append(
            {
                "home": home,
                "radius": radius,
                "items": items,
                "area": area,
                "hints": hints,
                "rp": receipt_prices,
                "preferred": set(preferred),
            }
        )
        return "VIEW"


def test_planner_market_passes_area_hints_and_receipt_prices(tmp_path):
    from langgraph.store.memory import InMemoryStore

    from cartroute.memory.history import remember_explicit

    class History:
        def receipts(self, user_id):
            return [{"chain_id": "costco"}, {"chain_id": None}]

        def recent_prices(self, user_id, items):
            return [{"item": i, "user": user_id} for i in items]

    store = InMemoryStore()
    remember_explicit(store, "u1", "milk", "A2 whole milk", "chat")
    svc = RecordingService()
    market = planner_market(svc, "u1", "Bellevue, WA", store, History(), memberships=("costco", "sams"))
    assert market(["milk", "eggs"], (47.6, -122.2), 5.0) == "VIEW"
    call = svc.calls[0]
    assert call["area"] == "Bellevue, WA" and call["radius"] == 5.0 and call["items"] == ["milk", "eggs"]
    assert set(call["hints"]) == {"milk"} and call["hints"]["milk"]["preference"] == "A2 whole milk"
    assert call["rp"] == [{"item": "milk", "user": "u1"}, {"item": "eggs", "user": "u1"}]
    assert call["preferred"] == {"costco", "sams"}  # memberships + chains on receipts are always scanned

    bare = planner_market(svc, "u2", "Seattle")
    bare(["milk"], (0.0, 0.0), 1.0)
    assert svc.calls[1]["hints"] is None and svc.calls[1]["rp"] == ()  # no memory: no hints, no receipts


# --- evals.results --------------------------------------------------------------------------------------


def test_headline_edge_cases():
    assert headline("") == ""
    assert headline("# Title\n\nNo numbers here.\nNor here.") == "No numbers here."  # fallback: first line
    summary = "\n".join(
        [
            "| arm | recall |",
            "|---|:---:|",  # a table rule is never a headline
            "- **A** 3/4",
            "Human labels: 0/50 so far",  # instructions, not results
            "> B 50%",
            "κ = 0.8",
            "C 9/9",
        ]
    )
    assert headline(summary) == "A 3/4<br>B 50%<br>κ = 0.8"
    assert headline(summary, max_lines=1) == "A 3/4"


def test_render_handles_missing_folders_summaries_and_models(tmp_path):
    root = tmp_path / "runs"
    assert collect(root) == []  # neither runs/ nor runs/synthetic/ exists
    d = root / "synthetic" / "20261201T000000000000Z_e4"
    d.mkdir(parents=True)
    d.joinpath("meta.json").write_text(json.dumps({"experiment": "e4", "any_synthetic": True}))
    (root / "not-a-run").mkdir()  # folders without meta.json are ignored
    out = render(root)
    assert "| e4 | synthetic | none (deterministic) |  | `runs/synthetic/20261201T000000000000Z_e4` |" in out
    assert out.count("\n| e") == 1
    path = write_results(root, tmp_path / "RESULTS.md")
    assert path.read_text() == out
