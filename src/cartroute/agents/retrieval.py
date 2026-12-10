"""Receipt-line → canonical-item retrieval: the arms compared by the retrieval ablation.

Task: map a raw receipt line ("KS ORG A2 4C", "TOMATO ROMA 000000004087 4.95 lb @ 0.97/lb") to one item of
the shopper's canonical vocabulary (evals/datasets/real/canonical_items.yaml). Every arm takes the raw
line and returns a `Ranking` over vocabulary ids, best first.

Arms (simplest first, the order the pre-registered rule uses to break near-ties):
    exact      normalised exact / alias-phrase match
    bm25       Okapi BM25 over name + aliases, word tokens plus character 3-grams (handles "BROCI", "CSHW")
    embed      cosine similarity of OpenAI embeddings (cached on disk)
    hybrid     reciprocal-rank fusion of bm25 and embed
    history    hybrid, with a prior from previously confirmed mappings (same item code / same line text)
    llm        an LLM picks one of hybrid's top-k candidates, or abstains
    history_llm  the LLM picks from history's top-k

Trust boundary: the receipt text only reaches the reranker model inside this module; what leaves is an item id
that has been checked against the candidate list.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

VOCAB = Path(__file__).resolve().parents[3] / "evals" / "datasets" / "real" / "canonical_items.yaml"


@dataclass(frozen=True)
class VocabItem:
    item_id: str
    name: str
    category: str
    aliases: tuple[str, ...] = ()

    @property
    def phrases(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)

    @property
    def doc_text(self) -> str:
        """Text indexed for BM25 and embeddings."""
        return f"{self.name}; " + ", ".join(self.aliases) if self.aliases else self.name


def load_vocab(path: Path = VOCAB) -> list[VocabItem]:
    raw = yaml.safe_load(path.read_text())
    items = [
        VocabItem(i["id"], i["name"], i["category"], tuple(i.get("aliases") or ())) for i in raw["items"]
    ]
    ids = [i.item_id for i in items]
    dupes = {x for x in ids if ids.count(x) > 1}
    if dupes:
        raise ValueError(f"{path}: duplicate item ids {sorted(dupes)}")
    return items


# --- normalisation (shared by every arm) ---------------------------------------------------------------

# Generic receipt shorthand that is not item-specific: store brands, "organic", scale/produce prefixes.
_EXPAND = {"org": "organic", "ks": "kirkland", "gv": "great value"}
# Tokens that carry no item identity once expanded.
_STOP = {
    "organic", "kirkland", "great", "value", "365", "conventional", "fs", "scl", "lb", "pc", "the", "and",
    "of", "a", "with", "style",
}  # fmt: skip

_SIZE = re.compile(r"\b\d+(?:\.\d+)?\s?(?:fl oz|oz|lbs?|gl|pt|ct|kg|g)\b", re.I)
_QTY = re.compile(r"\s\d+(?:\.\d+)?\s?(?:@|at)\s.*$", re.I)  # "2 @ 17.69", "0.23 lb @ 8.49/lb", "2 AT 1 FOR"
_WEIGHT = re.compile(r"\s\d+(?:\.\d+)?\s?lb\s?@.*$", re.I)
_CODE = re.compile(r"\b\d{4,}\b")  # Costco item numbers, UPCs, PLUs


def item_code(raw: str) -> str | None:
    """Store item number / UPC / PLU in the line, if any (the strongest key for the history prior)."""
    m = _CODE.search(raw.split(",")[0])
    return m.group(0).lstrip("0") or None if m else None


def clean_line(raw: str) -> str:
    """Lower-cased line without codes, prices, quantities, sizes, coupons and promotions."""
    s = raw.split(",")[0]  # ", coupon 397049 -12.00", ", 7.09 - 1.42 promotions"
    s = _WEIGHT.sub("", s)
    s = _QTY.sub("", s)
    s = _SIZE.sub(" ", s)
    s = _CODE.sub(" ", s)
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"[^a-z0-9%]+", " ", s.lower())
    return " ".join(_EXPAND.get(t, t) for t in s.split())


def _stem(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 4 and tok.endswith(("oes", "ches", "shes")):
        return tok[:-2]
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok


def words(text: str) -> list[str]:
    """Content words of `text`: normalised, stop words removed, plurals folded."""
    return [_stem(t) for t in clean_line(text).split() if t not in _STOP]


def char_ngrams(tok: str, n: int = 3) -> list[str]:
    padded = f"#{tok}#"
    return [padded[i : i + n] for i in range(max(1, len(padded) - n + 1))]


# --- rankings ---------------------------------------------------------------------------------------------


@dataclass
class Ranking:
    items: list[str]  # vocabulary ids, best first
    abstained: bool = False  # LLM arms: no confident match
    info: dict[str, Any] = field(default_factory=dict)  # tokens, cache hits, the LLM's pick, ...

    @property
    def top1(self) -> str | None:
        return None if self.abstained or not self.items else self.items[0]


class Retriever(Protocol):
    name: str

    def rank(self, raw: str) -> Ranking: ...


class ExactAliasRetriever:
    """(a) The whole cleaned line equals a name/alias, or a name/alias appears in it as a whole phrase.

    Longer phrases win ("a2 milk" beats "milk"). Returns an empty ranking when nothing matches.
    """

    name = "exact"

    def __init__(self, vocab: Sequence[VocabItem]):
        self.phrases: list[tuple[tuple[str, ...], str]] = []
        for it in vocab:
            for p in it.phrases:
                toks = tuple(words(p))
                if toks:
                    self.phrases.append((toks, it.item_id))

    def rank(self, raw: str) -> Ranking:
        q = tuple(words(raw))
        scored: dict[str, tuple[int, int]] = {}
        for toks, iid in self.phrases:
            if toks == q:
                score = (1, len(toks))
            elif any(q[i : i + len(toks)] == toks for i in range(len(q) - len(toks) + 1)):
                score = (0, len(toks))
            else:
                continue
            scored[iid] = max(scored.get(iid, (-1, 0)), score)
        return Ranking(sorted(scored, key=lambda i: scored[i], reverse=True))


class BM25Retriever:
    """(b) Okapi BM25; each document is one item's name + aliases.

    Terms are content words plus character 3-grams of each word (with word-boundary markers), so receipt
    abbreviations such as "broci" or "blbry" still share terms with "broccoli" / "blueberry".
    """

    name = "bm25"

    def __init__(self, vocab: Sequence[VocabItem], k1: float = 1.2, b: float = 0.75, ngram: int = 3):
        self.ids = [it.item_id for it in vocab]
        self.k1, self.b, self.ngram = k1, b, ngram
        self.docs = [Counter(self.terms(it.doc_text)) for it in vocab]
        self.lens = [sum(d.values()) for d in self.docs]
        self.avg = sum(self.lens) / len(self.lens)
        df: Counter[str] = Counter()
        for d in self.docs:
            df.update(d.keys())
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def terms(self, text: str) -> list[str]:
        out: list[str] = []
        for w in words(text):
            out.append("w:" + w)
            out += ["c:" + g for g in char_ngrams(w, self.ngram)]
        return out

    def scores(self, raw: str) -> list[float]:
        q = set(self.terms(raw))
        out = []
        for d, dl in zip(self.docs, self.lens, strict=True):
            s = 0.0
            for t in q:
                f = d.get(t)
                if f:
                    s += (
                        self.idf[t]
                        * f
                        * (self.k1 + 1)
                        / (f + self.k1 * (1 - self.b + self.b * dl / self.avg))
                    )
            out.append(s)
        return out

    def rank(self, raw: str) -> Ranking:
        sc = self.scores(raw)
        order = sorted((i for i in range(len(sc)) if sc[i] > 0), key=lambda i: -sc[i])
        return Ranking([self.ids[i] for i in order])


# --- embeddings ---------------------------------------------------------------------------------------------

EmbedFn = Callable[[list[str]], tuple[list[list[float]], int]]  # texts -> (vectors, tokens used)


class EmbeddingCache:
    """On-disk cache {sha256(model + text): vector}; one JSON file per model."""

    def __init__(self, path: Path | None):
        self.path = path
        self.data: dict[str, list[float]] = {}
        if path and path.exists():
            self.data = json.loads(path.read_text())

    @staticmethod
    def key(model: str, text: str) -> str:
        return hashlib.sha256(f"{model}\n{text}".encode()).hexdigest()

    def save(self) -> None:
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data))


def openai_embed_fn(model: str, api_key: str | None) -> EmbedFn:
    from openai import OpenAI

    client = OpenAI(api_key=api_key)

    def embed(texts: list[str]) -> tuple[list[list[float]], int]:
        r = client.embeddings.create(model=model, input=texts)
        return [d.embedding for d in r.data], int(r.usage.total_tokens)

    return embed


class EmbeddingRetriever:
    """(c) Cosine similarity between the cleaned line and each item's name + aliases."""

    name = "embed"

    def __init__(
        self,
        vocab: Sequence[VocabItem],
        embed: EmbedFn,
        model: str,
        cache: EmbeddingCache | None = None,
        cache_queries: bool = True,
    ):
        self.ids = [it.item_id for it in vocab]
        self.embed, self.model = embed, model
        self.cache = cache or EmbeddingCache(None)
        self.cache_queries = cache_queries
        self.tokens = 0
        texts = [it.doc_text for it in vocab]
        missing = [t for t in texts if self.cache.key(model, t) not in self.cache.data]
        if missing:
            vecs, toks = embed(missing)
            self.tokens += toks
            for t, v in zip(missing, vecs, strict=True):
                self.cache.data[self.cache.key(model, t)] = v
            self.cache.save()
        self.vectors = [self.cache.data[self.cache.key(model, t)] for t in texts]
        self.norms = [math.sqrt(sum(x * x for x in v)) or 1.0 for v in self.vectors]

    def query_vector(self, raw: str) -> tuple[list[float], dict[str, Any]]:
        text = clean_line(raw) or raw.lower()
        k = self.cache.key(self.model, text)
        if self.cache_queries and k in self.cache.data:
            return self.cache.data[k], {"embed_cache_hit": True, "embed_tokens": 0}
        vecs, toks = self.embed([text])
        self.tokens += toks
        self.cache.data[k] = vecs[0]  # persisted by cache.save(), outside the timed path
        return vecs[0], {"embed_cache_hit": False, "embed_tokens": toks}

    def rank(self, raw: str) -> Ranking:
        q, info = self.query_vector(raw)
        nq = math.sqrt(sum(x * x for x in q)) or 1.0
        sims = [
            sum(x * y for x, y in zip(q, v, strict=True)) / (nq * n)
            for v, n in zip(self.vectors, self.norms, strict=True)
        ]
        order = sorted(range(len(sims)), key=lambda i: -sims[i])
        return Ranking([self.ids[i] for i in order], info=info)


# --- fusion, history prior, LLM rerank ----------------------------------------------------------------------


def rrf(rankings: Sequence[Sequence[str]], k: int = 60, depth: int = 50) -> list[str]:
    """Reciprocal-rank fusion: score(d) = sum over rankings of 1 / (k + rank)."""
    score: dict[str, float] = {}
    for r in rankings:
        for pos, iid in enumerate(r[:depth], start=1):
            score[iid] = score.get(iid, 0.0) + 1.0 / (k + pos)
    return sorted(score, key=lambda i: -score[i])


class HybridRetriever:
    """(d) RRF of BM25 and embeddings."""

    name = "hybrid"

    def __init__(self, parts: Sequence[Retriever], k: int = 60):
        self.parts, self.k = list(parts), k

    def rank(self, raw: str) -> Ranking:
        rs = [p.rank(raw) for p in self.parts]
        info: dict[str, Any] = {}
        for r in rs:
            info.update(r.info)
        return Ranking(rrf([r.items for r in rs], self.k), info=info)


def history_keys(raw: str) -> list[str]:
    code = item_code(raw)
    keys = [f"code:{code}"] if code else []
    text = " ".join(words(raw))
    return [*keys, f"text:{text}"] if text else keys


class HistoryPriorRetriever:
    """(f) Previously confirmed mappings first (same item number / UPC, else same cleaned text), then `base`.

    `history` maps `history_keys(raw)` entries to item ids. In the ablation it holds only lines from receipts
    dated strictly before the one being resolved, so it never sees the answer for the current receipt.
    """

    name = "history"

    def __init__(self, base: Retriever, history: dict[str, str] | None = None):
        self.base = base
        self.history: dict[str, str] = dict(history or {})

    def remember(self, raw: str, item_id: str) -> None:
        for k in history_keys(raw):
            self.history[k] = item_id

    def rank(self, raw: str) -> Ranking:
        r = self.base.rank(raw)
        prior = next((self.history[k] for k in history_keys(raw) if k in self.history), None)
        if prior is None:
            return Ranking(r.items, info={**r.info, "history_hit": False})
        return Ranking([prior, *(i for i in r.items if i != prior)], info={**r.info, "history_hit": True})


RERANK_SYSTEM = """You map one line of a grocery-store receipt to the shopper's canonical item list.
Receipt lines are abbreviated: KS = Kirkland Signature (Costco), GV = Great Value (Walmart), 365 = Whole
Foods' brand, ORG = organic, FS / SCL are store prefixes; brand names often stand for the product.
Pick exactly one candidate id that names what was bought. If no candidate is a confident match (the product is
unclear, or none of the candidates fits), answer ABSTAIN. Non-food items have non_grocery candidates.
Reply with JSON only: {"pick": "<candidate id or ABSTAIN>"}"""


def _parse_pick(content: Any) -> str | None:
    text = content if isinstance(content, str) else json.dumps(content)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        pick = json.loads(m.group(0)).get("pick")
    except (ValueError, AttributeError):
        return None
    return pick if isinstance(pick, str) else None


class LLMRerankRetriever:
    """(e) An LLM picks one of `base`'s top-k candidates, or abstains.

    The pick is moved to rank 1; the rest keep `base`'s order. An abstention keeps `base`'s order and sets
    `abstained` (so top-1 counts as no answer). A pick outside the candidate list is treated as an abstention.
    """

    def __init__(
        self, base: Retriever, vocab: Sequence[VocabItem], llm: Any, top_k: int = 10, name: str = "llm"
    ):
        self.base, self.llm, self.top_k, self.name = base, llm, top_k, name
        self.by_id = {it.item_id: it for it in vocab}

    def prompt(self, raw: str, candidates: Sequence[str]) -> list[tuple[str, str]]:
        lines = [
            f"- {c}: {self.by_id[c].name} ({self.by_id[c].category}"
            + (f"; also: {', '.join(self.by_id[c].aliases)})" if self.by_id[c].aliases else ")")
            for c in candidates
        ]
        user = f"Receipt line: {raw.split(',')[0]!r}\nCandidates:\n" + "\n".join(lines)
        return [("system", RERANK_SYSTEM), ("human", user)]

    def rank(self, raw: str) -> Ranking:
        base = self.base.rank(raw)
        cands = base.items[: self.top_k]
        t = time.perf_counter()
        msg = self.llm.invoke(self.prompt(raw, cands))
        usage = getattr(msg, "usage_metadata", None) or {}
        pick = _parse_pick(msg.content)
        info = {
            **base.info,
            "llm_ms": round((time.perf_counter() - t) * 1000, 1),
            "llm_pick": pick,
            "llm_input_tokens": usage.get("input_tokens"),
            "llm_output_tokens": usage.get("output_tokens"),
            "candidates": cands,
        }
        if pick is None or pick == "ABSTAIN" or pick not in cands:
            info["invalid_pick"] = pick not in (None, "ABSTAIN") and pick not in cands
            return Ranking(base.items, abstained=True, info=info)
        return Ranking([pick, *(i for i in base.items if i != pick)], info=info)
