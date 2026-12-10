"""Retrieval arms and the ablation harness, with fake embeddings and a fake LLM (no network)."""

import csv
import json
from datetime import UTC, datetime

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from cartroute.agents.retrieval import (
    BM25Retriever,
    EmbeddingCache,
    EmbeddingRetriever,
    ExactAliasRetriever,
    HistoryPriorRetriever,
    HybridRetriever,
    LLMRerankRetriever,
    Ranking,
    VocabItem,
    clean_line,
    history_keys,
    item_code,
    load_vocab,
    rrf,
)
from cartroute.evals import retrieval_ablation as ra
from cartroute.evals.label_review import export_csv, import_csv

VOCAB = [
    VocabItem("milk", "milk", "dairy", ("whole milk",)),
    VocabItem("a2_milk", "a2 milk", "dairy", ()),
    VocabItem("tomatoes", "tomatoes", "produce", ("roma tomatoes",)),
    VocabItem("broccoli", "broccoli", "produce", ()),
    VocabItem("blueberries", "blueberries", "produce", ("blueberry",)),
    VocabItem("bread", "bread", "bakery", ("sandwich bread",)),
    VocabItem("clothing", "clothing", "non_grocery", ("jacket", "pants")),
]


def fake_embed(texts):
    """Deterministic bag-of-letters vectors: similar spellings → similar vectors."""
    vecs = []
    for t in texts:
        v = [0.0] * 26
        for ch in t.lower():
            if "a" <= ch <= "z":
                v[ord(ch) - 97] += 1
        vecs.append(v)
    return vecs, sum(len(t) for t in texts)


def test_clean_line_strips_codes_prices_and_expands_shorthand():
    assert clean_line("1659031 KS ORG A2 4C 2 @ 17.69") == "kirkland organic a2 4c"
    assert clean_line("TOMATO ROMA 000000004087 4.95 lb @ 0.97/lb") == "tomato roma"
    assert clean_line("1129578 AVOCADO OIL 2 @ 25.99 = 51.98, coupon 397049 -12.00") == "avocado oil"
    assert clean_line("365 Spring Water 1 GL 2 @ 1.39, -0.55 promotions") == "365 spring water"
    assert clean_line("SCL FS DRUMSTICKS LB 0.23 lb @ 8.49/lb (sale)") == "scl fs drumsticks lb"
    assert item_code("TOMATO ROMA 000000004087 4.95 lb") == "4087"
    assert item_code("FS LAXMI POHA THICK 4LB") is None


def test_exact_prefers_full_match_then_longest_phrase():
    ex = ExactAliasRetriever(VOCAB)
    assert ex.rank("A2 MILK 59 fl oz").items[0] == "a2_milk"  # longer phrase beats "milk"
    assert ex.rank("TOMATO ROMA 000000004087").items == ["tomatoes"]  # plural folding
    assert ex.rank("ROMA TOMATOES").items[0] == "tomatoes"
    assert ex.rank("KS ORG BROCI").items == []  # abbreviations are not exact
    assert ex.rank("KS ORG BROCI").top1 is None


def test_bm25_char_ngrams_handle_abbreviations():
    bm = BM25Retriever(VOCAB)
    assert bm.rank("1217608 KS ORG BROCI").items[0] == "broccoli"
    assert bm.rank("1519778 CF ORG BLBRY").items[0] == "blueberries"
    assert bm.rank("32D FZ JKT").items == [] or bm.rank("32D FZ JKT").items[0] != "milk"
    # scores are non-increasing along the ranking, and zero-score items are dropped
    sc = dict(zip(bm.ids, bm.scores("whole milk"), strict=True))
    r = bm.rank("whole milk").items
    assert [sc[i] for i in r] == sorted((sc[i] for i in r), reverse=True) and r[0] == "milk"


def test_embedding_arm_caches_vocab_and_queries(tmp_path):
    cache = EmbeddingCache(tmp_path / "e.json")
    calls = []

    def counting(texts):
        calls.append(list(texts))
        return fake_embed(texts)

    emb = EmbeddingRetriever(VOCAB, counting, "fake-embed", cache)
    assert len(calls) == 1 and len(calls[0]) == len(VOCAB)
    r = emb.rank("KS BROCCOLI")
    assert r.items[0] == "broccoli" and r.info["embed_cache_hit"] is False
    assert emb.rank("KS BROCCOLI").info["embed_cache_hit"] is True
    # a new retriever reuses the on-disk cache: no API call at all
    cache.save()
    calls.clear()
    emb2 = EmbeddingRetriever(VOCAB, counting, "fake-embed", EmbeddingCache(tmp_path / "e.json"))
    assert emb2.rank("KS BROCCOLI").items[0] == "broccoli" and calls == []
    # cache_queries=False always calls the API for the query (honest latency)
    emb3 = EmbeddingRetriever(
        VOCAB, counting, "fake-embed", EmbeddingCache(tmp_path / "e.json"), cache_queries=False
    )
    emb3.rank("KS BROCCOLI")
    assert calls == [["kirkland broccoli"]]


def test_rrf_fuses_rankings():
    assert rrf([["a", "b", "c"], ["b", "a", "d"]])[:2] in (["a", "b"], ["b", "a"])
    assert rrf([["a", "b"], ["b", "c"]])[0] == "b"  # in both lists beats one first place
    assert set(rrf([["a"], ["z"]])) == {"a", "z"}


class Fixed:
    def __init__(self, items, name="fixed"):
        self.items, self.name = items, name

    def rank(self, raw):
        return Ranking(list(self.items), info={"from": self.name})


def test_hybrid_and_history_prior():
    h = HybridRetriever([Fixed(["milk", "bread"]), Fixed(["bread", "tomatoes"])])
    assert h.rank("x").items[0] == "bread"
    hist = HistoryPriorRetriever(Fixed(["milk", "bread", "a2_milk"]))
    assert hist.rank("1659031 KS ORG A2 4C").items[0] == "milk"
    hist.remember("1659031 KS ORG A2 4C", "a2_milk")
    r = hist.rank("1659031 KS ORG A2 4C 2 @ 17.69")  # same item code, different quantity
    assert r.items == ["a2_milk", "milk", "bread"] and r.info["history_hit"]
    assert hist.rank("KS ORG A2 4C").items[0] == "a2_milk"  # same cleaned text, no code
    assert history_keys("FS LAXMI POHA THICK 4LB") == ["text:laxmi poha thick"]


def test_llm_rerank_pick_abstain_and_invalid():
    base = Fixed(["milk", "a2_milk", "bread"])
    llm = FakeListChatModel(
        responses=['{"pick": "a2_milk"}', '{"pick": "ABSTAIN"}', '{"pick": "tomatoes"}', "?"]
    )
    r = LLMRerankRetriever(base, VOCAB, llm, top_k=2)
    got = r.rank("KS ORG A2 4C")
    assert got.items == ["a2_milk", "milk", "bread"] and got.top1 == "a2_milk" and not got.abstained
    ab = r.rank("BK SOUND")
    assert ab.abstained and ab.top1 is None and ab.items == ["milk", "a2_milk", "bread"]
    bad = r.rank("x")  # pick outside the top-k candidates → abstain, flagged
    assert bad.abstained and bad.info["invalid_pick"]
    assert r.rank("y").abstained  # unparsable reply
    prompt = r.prompt("KS ORG A2 4C, coupon 1 -2", ["milk"])
    assert "coupon" not in prompt[1][1] and "milk" in prompt[1][1]


def test_score_line_and_abstention_quality():
    row = {"gold": "a2_milk", "also_acceptable": ["milk"]}
    s = ra.score_line(row, Ranking(["bread", "milk"]))
    assert not s["top1"] and s["recall5"] and s["rr"] == 0.5
    assert not ra.score_line(row, Ranking(["a2_milk"], abstained=True))["top1"]
    rows = [
        {"gold": "unknown", "abstained": True, "should_abstain": True, "top1": False},
        {"gold": "milk", "abstained": True, "should_abstain": False, "top1": False},
        {"gold": "milk", "abstained": False, "should_abstain": False, "top1": True},
        {"gold": "bread", "abstained": False, "should_abstain": True, "top1": False},
    ]
    q = ra.abstention_quality(rows)
    assert q["abstain_precision"] == 0.5 and q["abstain_recall"] == 0.5
    assert q["answered_accuracy"] == 0.5 and q["wrong_picks"] == 1


def test_bootstrap_ci_and_decision_rule():
    p, lo, hi = ra.bootstrap_ci([1.0] * 80 + [0.0] * 20)
    assert p == 0.8 and lo < 0.8 < hi and lo > 0.65 and hi < 0.95
    assert ra.bootstrap_ci([1.0] * 10) == (1.0, 1.0, 1.0)

    def st(x):
        return {"top1": (x, 0, 0)}

    # simplest arm within 2 points of the best
    assert ra.choose_arm({"exact": st(0.60), "bm25": st(0.785), "embed": st(0.80), "llm": st(0.80)}) == "bm25"
    assert ra.choose_arm({"exact": st(0.60), "bm25": st(0.70), "llm": st(0.80)}) == "llm"
    assert ra.choose_arm({"bm25": st(0.78), "exact": st(0.80)}) == "exact"  # order, not dict order


def _labels(tmp_path):
    rows = [
        ("r1", "2026-11-01T10:00:00-08:00", "1659031 KS ORG A2 4C", "a2_milk"),
        ("r1", "2026-11-01T10:00:00-08:00", "KS ORG BROCI", "broccoli"),
        ("r2", "2026-11-08T10:00:00-08:00", "1659031 KS ORG A2 4C 2 @ 17.69", "a2_milk"),
        ("r2", "2026-11-08T10:00:00-08:00", "BK SOUND", "unknown"),
    ]
    p = tmp_path / "labels.jsonl"
    p.write_text(
        "".join(
            json.dumps(
                {
                    "line_id": f"{rid}#{i}",
                    "receipt_id": rid,
                    "purchased_at": at,
                    "raw_text": raw,
                    "gold": g,
                    "also_acceptable": [],
                    "labelled_by": "claude-draft",
                    "needs_human_review": True,
                }  # fmt: skip
            )
            + "\n"
            for i, (rid, at, raw, g) in enumerate(rows)
        )
    )
    v = tmp_path / "vocab.yaml"
    v.write_text(
        "items:\n"
        + "".join(f"  - {{id: {it.item_id}, name: {it.name}, category: {it.category}}}\n" for it in VOCAB)
    )
    return p, v


def test_ablation_end_to_end_with_fakes(tmp_path):
    labels, vocab = _labels(tmp_path)
    llm = FakeListChatModel(
        responses=['{"pick": "a2_milk"}', '{"pick": "broccoli"}', '{"pick": "ABSTAIN"}'] * 4
    )
    out = ra.run_ablation(
        tmp_path / "runs", fake_embed, "fake-embed", llm, "fake-rerank", tmp_path / "c.json", labels, vocab
    )
    meta = json.loads((out / "meta.json").read_text())
    assert meta["config"]["labels_ai_drafted"] and meta["config"]["labels_needing_human_review"] == 4
    assert meta["any_synthetic"] is False
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    lines = [r for r in rows if r["kind"] == "line"]
    assert len(lines) == 4 * len(ra.ARM_ORDER)
    # history prior only knows r1 when resolving r2, and never its own receipt
    hist = {r["line_id"]: r for r in lines if r["arm"] == "history"}
    assert hist["r1#0"]["history_hit"] is False and hist["r2#2"]["history_hit"] is True
    assert hist["r2#2"]["top5"][0] == "a2_milk"
    summary = (out / "summary.md").read_text()
    assert "AI-drafted" in summary and "chosen" in summary and "Abstention" in summary


def test_ablation_offline_runs_only_local_arms(tmp_path):
    labels, vocab = _labels(tmp_path)
    out = ra.run_ablation(tmp_path / "runs", None, None, None, None, None, labels, vocab)
    arms = {json.loads(x).get("arm") for x in (out / "results.jsonl").read_text().splitlines()}
    assert arms - {None} == {"exact", "bm25"}


def test_label_review_round_trip(tmp_path):
    labels, vocab = _labels(tmp_path)
    csv_path = tmp_path / "review.csv"
    assert export_csv(csv_path, labels, vocab) == 4
    rows = list(csv.DictReader(csv_path.open()))
    rows[0]["ok"] = "y"
    rows[3]["correct_to"] = "clothing"
    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    counts = import_csv(csv_path, "reviewer1", labels, vocab, now=datetime(2026, 12, 6, tzinfo=UTC))
    assert counts == {"confirmed": 1, "corrected": 1, "skipped": 2}
    got = [json.loads(x) for x in labels.read_text().splitlines()]
    assert got[0]["labelled_by"] == "reviewer1" and got[0]["needs_human_review"] is False
    assert got[3]["gold"] == "clothing" and got[3]["draft_gold"] == "unknown"
    assert got[1]["labelled_by"] == "claude-draft" and got[1]["needs_human_review"] is True
    rows[1]["correct_to"] = "not_an_item"
    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    with pytest.raises(ValueError, match="not a vocabulary id"):
        import_csv(csv_path, "reviewer1", labels, vocab)
    with pytest.raises(ValueError, match="human reviewer"):
        import_csv(csv_path, "claude-draft", labels, vocab)


def test_committed_labels_cover_every_receipt_line_and_are_marked_ai_drafted():
    vocab_ids = {v.item_id for v in load_vocab()}
    labels = ra.load_labels()
    from pathlib import Path

    receipts = sorted(
        (Path(__file__).resolve().parents[1] / "data" / "receipts" / "extracted").glob("*.json")
    )
    n_lines = sum(len(json.loads(p.read_text())["lines"]) for p in receipts)
    assert len(labels) == n_lines and len({lab["line_id"] for lab in labels}) == n_lines
    for lab in labels:
        assert lab["gold"] in vocab_ids | {"unknown"}
        assert set(lab["also_acceptable"]) <= vocab_ids
        if lab["labelled_by"] == "claude-draft":
            assert lab["needs_human_review"] is True
        assert lab["source"]
