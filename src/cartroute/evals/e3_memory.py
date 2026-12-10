"""E3: full conversation history vs compaction + structured memory.

SYNTHETIC conversations (generated from templates, labelled synthetic): each session plants lasting facts
(preferences, a store to avoid), corrects one of them later, and buries them among ordinary list turns. At the
end, probe questions check recall. Both arms answer with the same model:

  A. full history: every turn goes into the prompt;
  B. compaction + memory: the memory writer + compaction (cartroute.memory.compaction) run as the conversation
     grows; the prompt holds long-term preferences + summary + last turns.

Metrics: probe recall (keyword match), prompt tokens per turn (what each arm sends every turn), and
the provider cached-token share on probe calls. Pre-registered rule (PLAN §4): adopt B if recall is no worse
and tokens per turn drop by ≥ 30%.
"""

from __future__ import annotations

import random
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.store.memory import InMemoryStore

from cartroute.evals.harness import DatasetRef, RunWriter
from cartroute.memory.compaction import approx_tokens, compact, needs_compaction
from cartroute.memory.history import preferences

FILLER = [
    "add bananas and bread",
    "what's on my list?",
    "remove eggs",
    "add 2 onions",
    "plan it for Saturday",
    "skip Target this week",
    "add cilantro and ginger",
    "max 2 stores please",
    "add yogurt",
    "thanks!",
    "add rice",
    "how much will it cost?",
    "remove bread",
    "add potatoes",
    "add apples",
    "any store is fine",
]
FACTS = [  # (statement, later correction or None, probe, expected keyword after correction)
    (
        "I only buy organic whole milk",
        "actually switch the milk to A2 milk from now on",
        "Which milk do I buy?",
        "a2",
    ),
    ("for paneer we always get Amul", None, "Which paneer brand do we buy?", "amul"),
    ("please never send me to Walmart for produce", None, "Which store do I avoid for produce?", "walmart"),
    ("we like Dave's Killer Bread", "we switched bread to Franz", "Which bread brand do I like?", "franz"),
    ("for rice, only Royal basmati", None, "Which rice do I buy?", "royal"),
]


PLAN_REPLY = (
    "I checked live prices at {n} grocery brands near you ({k} stores). Here's the cheapest plan: 2 stop(s), "
    "you pay ${cost:.2f}.\n1. QFC: bananas, bread, onions (pay with Costco Anywhere Visa, 1% back at "
    "everything else)\n2. Whole Foods Market: yogurt, paneer (pay with Amazon Prime Visa, 5% back with "
    "Prime, 20% store discount)\nSay things like 'skip Walmart' or 'max 2 stores' to change it."
)


def make_session(
    seed: int, sessions: int = 6, turns: int = 30
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """One shopper's history: `sessions` conversations of `turns` turns each (PLAN P3: ~6 x ~30).

    Every fact is planted in an early session; corrections come in a later one; filler everywhere else.
    Assistant replies mimic the real planner (plan summaries are ~100 tokens). Returns (history, probes).
    """
    rnd = random.Random(seed)
    total = sessions * turns
    convo: list[tuple[str, str]] = []
    # Distinct turns, so two facts (or two corrections) never land on the same turn and overwrite each other.
    plant_at = dict(zip(rnd.sample(range(0, total // 3), len(FACTS)), FACTS, strict=True))
    fixes = [f for f in FACTS if f[1]]
    fix_at = dict(zip(rnd.sample(range(total // 2, total - 5), len(fixes)), fixes, strict=True))
    for t in range(total):
        if t % turns == 0 and t:
            convo.append(("assistant", f"(new session, day {t // turns + 1})"))
        user = rnd.choice(FILLER)
        if t in plant_at:
            user = plant_at[t][0]
        elif t in fix_at:
            user = fix_at[t][1]
        if "plan" in user or "cost" in user or rnd.random() < 0.4:
            reply = PLAN_REPLY.format(n=rnd.randint(10, 15), k=rnd.randint(60, 130), cost=rnd.uniform(20, 90))
        else:
            reply = "Got it. " + rnd.choice(["Updated your list.", "Noted.", "Okay."])
        convo += [("user", user), ("assistant", reply)]
    planted = {f[2] for f in plant_at.values()}
    return convo, [(f[2], f[3]) for f in FACTS if f[2] in planted]


ANSWER_PROMPT = (
    "You are a grocery assistant. Answer the user's question from what you know about them, in one line."
)


def _ask(llm: BaseChatModel, context: str, question: str) -> tuple[str, dict[str, int]]:
    msg = llm.invoke([SystemMessage(ANSWER_PROMPT), SystemMessage(context), HumanMessage(question)])
    usage = getattr(msg, "usage_metadata", None) or {}
    cached = (usage.get("input_token_details") or {}).get("cache_read", 0)
    return msg.text, {"prompt": usage.get("input_tokens", 0), "cached": cached}


def full_context(convo: list[tuple[str, str]]) -> str:
    return "Conversation so far:\n" + "\n".join(f"{r}: {t}" for r, t in convo)


def run_session(seed: int, answer_llm: BaseChatModel, memory_llm: BaseChatModel) -> list[dict[str, Any]]:
    convo, probes = make_session(seed)
    store, uid = InMemoryStore(), f"e3-{seed}"
    summary, done = None, 0
    tokens_a, tokens_b = [], []
    for k in range(2, len(convo) + 1, 2):  # after every pair of messages, what would each arm send?
        seen = convo[:k]
        tokens_a.append(approx_tokens(full_context(seen)))
        if needs_compaction(seen[done:]):
            c = compact(seen[done:], memory_llm, store, uid, summary)
            summary, done = c.summary, done + c.compacted_turns
        tokens_b.append(approx_tokens(memory_context(store, uid, summary, seen[done:])))
    rows = []
    for question, keyword in probes:
        ans_a, use_a = _ask(answer_llm, full_context(convo), question)
        ans_b, use_b = _ask(answer_llm, memory_context(store, uid, summary, convo[done:]), question)
        rows.append(
            {
                "session": seed,
                "question": question,
                "expected": keyword,
                "a_answer": ans_a,
                "a_correct": keyword in ans_a.lower(),
                "b_answer": ans_b,
                "b_correct": keyword in ans_b.lower(),
                "a_usage": use_a,
                "b_usage": use_b,
                "a_tokens_per_turn": statistics.mean(tokens_a),
                "b_tokens_per_turn": statistics.mean(tokens_b),
                "compacted_turns": done,
            }
        )
    return rows


def memory_context(store: InMemoryStore, uid: str, summary: str | None, recent: list[tuple[str, str]]) -> str:
    prefs = preferences(store, uid)
    lines = [f"- {v['item']}: {v['preference']}" for v in prefs.values()]
    parts = ["Known preferences:\n" + ("\n".join(lines) or "none")]
    if summary:
        parts.append(f"Earlier conversation (summary):\n{summary}")
    parts.append("Recent conversation:\n" + "\n".join(f"{r}: {t}" for r, t in recent))
    return "\n\n".join(parts)


def bootstrap_ci(values: list[float], n: int = 2000, seed: int = 0) -> tuple[float, float]:
    rnd = random.Random(seed)
    means = sorted(statistics.mean(rnd.choices(values, k=len(values))) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n) - 1]


@dataclass
class E3Result:
    out: Path
    recall_a: float
    recall_b: float
    token_drop: float


def run_e3(
    answer_llm: BaseChatModel,
    memory_llm: BaseChatModel,
    out_root: Path,
    models: dict[str, str],
    sessions: int = 4,
) -> E3Result:
    rows = [r for s in range(sessions) for r in run_session(s, answer_llm, memory_llm)]
    run = RunWriter(
        "e3_memory",
        out_root,
        config={"users": sessions, "sessions_per_user": 6, "turns_per_session": 30},
        models=models,
        datasets=[
            DatasetRef("e3_template_sessions", synthetic=True, source="cartroute.evals.e3_memory templates")
        ],
    )
    for r in rows:
        run.add(r)
    ra = [float(r["a_correct"]) for r in rows]
    rb = [float(r["b_correct"]) for r in rows]
    diff = [b - a for a, b in zip(ra, rb, strict=True)]
    per_session = {r["session"]: (r["a_tokens_per_turn"], r["b_tokens_per_turn"]) for r in rows}
    drops = [1 - b / a for a, b in per_session.values()]
    cached = [r["b_usage"]["cached"] / r["b_usage"]["prompt"] for r in rows if r["b_usage"]["prompt"]]
    lo, hi = bootstrap_ci(diff)
    dlo, dhi = bootstrap_ci(drops)
    no_worse = statistics.mean(diff) >= 0 or lo <= 0 <= hi  # "no worse": not significantly below arm A
    adopt = no_worse and statistics.mean(drops) >= 0.30
    tok_a = statistics.mean(a for a, _ in per_session.values())
    tok_b = statistics.mean(b for _, b in per_session.values())
    cache_share = statistics.mean(cached) if cached else 0.0
    decision = "adopt B" if adopt else "keep A"
    summary = (
        "\n".join(
            [
                "# E3: full history vs compaction + structured memory (SYNTHETIC sessions)",
                "",
                f"Probes: {len(rows)} over {sessions} simulated shoppers, each 6 sessions x 30 turns.",
                "",
                "| Arm | Recall | Tokens / turn |",
                "|---|---|---|",
                f"| A. full history | {statistics.mean(ra):.0%} | {tok_a:.0f} |",
                f"| B. compaction + memory | {statistics.mean(rb):.0%} | {tok_b:.0f} |",
                "",
                f"Recall difference B - A: {statistics.mean(diff):+.0%} (95% CI {lo:+.0%} to {hi:+.0%}).",
                f"Token reduction: {statistics.mean(drops):.0%} (95% CI {dlo:.0%} to {dhi:.0%}).",
                f"Cached share of prompt tokens on arm-B probe calls: {cache_share:.0%} "
                "(the provider caches prompt prefixes of 1024+ tokens only).",
                "",
                f"**Pre-registered rule** (recall no worse AND >= 30% fewer tokens): **{decision}**.",
            ]
        )
        + "\n"
    )
    out = run.write(summary)
    return E3Result(out, statistics.mean(ra), statistics.mean(rb), statistics.mean(drops))
