"""Card-research eval: does the research agent produce the rates a card really earns in grocery stores?

End-to-end: run the live research agent (web search, extraction, validation) for each gold card, accept every
rule it proposes (as a user pressing "Save all" would), then ask the rules engine what each card earns at each
chain, and compare with the gold set (evals/datasets/real/card_rates_gold.yaml). Scores what matters to the
planner: the effective in-store rate, not the wording of the research.
"""

from __future__ import annotations

import time
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import Runnable

from cartroute.agents.offers import research_cards
from cartroute.domain.models import Card, CardNetwork, Chain, RewardRule
from cartroute.evals.harness import DatasetRef, RunWriter
from cartroute.solver.rules import card_accepted, reward_detail

GOLD = Path(__file__).resolve().parents[3] / "evals" / "datasets" / "real" / "card_rates_gold.yaml"


def load_gold(path: Path = GOLD) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


def cases(gold: dict[str, Any]) -> list[dict[str, Any]]:
    out = [
        {"card_id": cid, "chain_id": chain, "memberships": ["costco", "prime"], "x": x}
        for cid, by_chain in gold["expected"].items()
        for chain, x in by_chain.items()
    ]
    return out + [dict(v) for v in gold.get("variants", [])]


def effective_x(
    card: Card, chain: Chain, rules: list[RewardRule], memberships: frozenset[str], on: date
) -> float | None:
    """Points (or % back) per $1 CartRoute would count; None if the card isn't accepted there."""
    if not card_accepted(card, chain):
        return None
    rate, _ = reward_detail(card, chain, rules, on, memberships)
    return round(rate * 100 / card.cents_per_point, 4)


def score(
    gold: dict[str, Any], cards: list[Card], rules: list[RewardRule], chains: dict[str, Chain], on: date
) -> list[dict[str, Any]]:
    by_id = {c.card_id: c for c in cards}
    rows = []
    for c in cases(gold):
        got = effective_x(by_id[c["card_id"]], chains[c["chain_id"]], rules, frozenset(c["memberships"]), on)
        want = c["x"]
        ok = (got is None and want is None) or (
            got is not None and want is not None and abs(got - want) < 1e-6
        )
        rows.append({**c, "got": got, "correct": ok})
    return rows


def run_card_eval(
    search_llm: Runnable,
    extract_llm: BaseChatModel,
    chains: list[Chain],
    out_root: Path,
    models: dict[str, str],
    on: date | None = None,
) -> Path:
    on = on or date.today()
    gold = load_gold()
    cards = [
        Card(card_id=c["card_id"], name=c["name"], network=CardNetwork(c["network"])) for c in gold["cards"]
    ]
    t = time.perf_counter()
    results = research_cards(cards, chains, search_llm, extract_llm)
    seconds = time.perf_counter() - t
    rules: list[RewardRule] = []
    researched: list[Card] = []
    for card in cards:
        res = results[card.card_id]
        rules += [p.rule for p in res.proposals]
        researched.append(
            card.model_copy(update={"cents_per_point": res.cents_per_point or card.cents_per_point})
        )
    rows = score(gold, researched, rules, {c.chain_id: c for c in chains}, on)
    run = RunWriter(
        "card_research_eval",
        out_root,
        config={"plan_date": on.isoformat(), "gold": gold["dataset_id"]},
        models=models,
        datasets=[
            DatasetRef(
                gold["dataset_id"],
                synthetic=bool(gold["synthetic"]),
                source=str(GOLD.relative_to(GOLD.parents[3])),
            )
        ],
    )
    for r in rows:
        run.add({"kind": "case", **r})
    for card in cards:
        res = results[card.card_id]
        run.add(
            {
                "kind": "research",
                "card_id": card.card_id,
                "error": res.error,
                "rules": [p.rule.rule_id for p in res.proposals],
                "dropped": res.dropped,
                "citations": res.citations,
            }
        )
    return run.write(summary(rows, results, seconds))


def summary(rows: list[dict[str, Any]], results: dict[str, Any], seconds: float) -> str:
    total = sum(r["correct"] for r in rows)
    lines = [
        "# Card research eval (in-store grocery rates)",
        "",
        f"**Correct effective rates: {total}/{len(rows)} ({total / len(rows):.0%})** · research wall-clock "
        f"{seconds:.0f}s for {len(results)} cards in parallel",
        "",
        "| Card | Correct | Wrong cases (chain: got vs gold) |",
        "|---|---|---|",
    ]
    for cid in dict.fromkeys(r["card_id"] for r in rows):
        mine = [r for r in rows if r["card_id"] == cid]
        wrong = [
            f"{r['chain_id']}{'' if len(r['memberships']) == 2 else ' (no Prime)'}: {r['got']} vs {r['x']}"
            for r in mine
            if not r["correct"]
        ]
        lines.append(f"| {cid} | {sum(r['correct'] for r in mine)}/{len(mine)} | {'; '.join(wrong) or '—'} |")
    lines += [
        "",
        "Gold: real issuer facts compiled 2026-11-30 by an AI research agent; not yet human-verified.",
    ]
    return "\n".join(lines) + "\n"
