"""Compaction + memory writer and the E3 harness, offline with fakes. Conversations are SYNTHETIC."""

from __future__ import annotations

from langchain_core.messages import AIMessage
from langgraph.store.memory import InMemoryStore

from cartroute.evals.e3_memory import make_session, memory_context, run_session
from cartroute.memory.compaction import KEEP_LAST, Fact, Facts, compact, needs_compaction
from cartroute.memory.history import preferences


class FakeMemoryLLM:
    """Writer returns the preference statements it sees; summariser returns a fixed summary."""

    def with_structured_output(self, schema):
        outer = self

        class Runner:
            def invoke(self, messages):
                text = messages[1].content.lower()
                facts = []
                if "a2 milk" in text:
                    facts.append(Fact(item="milk", preference="A2 milk"))
                elif "organic whole milk" in text:
                    facts.append(Fact(item="milk", preference="organic whole milk"))
                if "amul" in text:
                    facts.append(Fact(item="paneer", preference="Amul"))
                return Facts(facts=facts)

        del outer
        return Runner()

    def invoke(self, messages):
        return AIMessage(content="- list: bananas, onions\n- Saturday, max 2 stores")


class FakeAnswerLLM:
    """Answers from whatever context it is given: finds the latest mention of the asked-about thing."""

    def invoke(self, messages):
        ctx, q = messages[1].content.lower(), messages[2].content.lower()
        topic = next(t for t in ("milk", "paneer", "produce", "bread", "rice") if t in q)
        lines = [ln for ln in ctx.splitlines() if topic in ln]
        answer = lines[-1] if lines else "I don't know"
        return AIMessage(
            content=answer,
            usage_metadata={
                "input_tokens": len(ctx) // 4,
                "output_tokens": 5,
                "total_tokens": len(ctx) // 4 + 5,
            },
        )


def test_compaction_writes_memory_first_and_keeps_recent_turns():
    turns = [("user", "I only buy organic whole milk " + "x" * 2000), ("assistant", "ok")] * 6
    turns += [("user", "for paneer we always get Amul"), ("assistant", "ok")] * 3
    assert needs_compaction(turns)
    store = InMemoryStore()
    c = compact(turns, FakeMemoryLLM(), store, "u")
    assert len(c.recent) == KEEP_LAST and c.compacted_turns == len(turns) - KEEP_LAST
    assert preferences(store, "u")["milk"]["preference"] == "organic whole milk" and c.summary.startswith(
        "- list"
    )
    short = [("user", "hi"), ("assistant", "hello")]
    assert not needs_compaction(short) and compact(short, FakeMemoryLLM()).recent == short


def test_sessions_are_deterministic_and_plant_then_correct_facts():
    a, probes = make_session(1)
    assert make_session(1) == (a, probes) and len(a) > 360 and 3 <= len(probes) <= 5
    users = [t for r, t in a if r == "user"]
    for _question, keyword in probes:
        assert any(keyword in u.lower() for u in users)  # the expected (latest) fact is stated somewhere


def test_e3_session_scores_both_arms_and_memory_context_is_smaller():
    rows = run_session(0, FakeAnswerLLM(), FakeMemoryLLM())
    assert len(rows) >= 3 and all(r["b_tokens_per_turn"] < r["a_tokens_per_turn"] for r in rows)
    assert all(r["compacted_turns"] > 0 for r in rows)  # a 6 x 30-turn history crosses the threshold
    assert all(isinstance(r["a_correct"], bool) and isinstance(r["b_correct"], bool) for r in rows)
    ctx = memory_context(InMemoryStore(), "nobody", None, [("user", "hi")])
    assert "Known preferences:\nnone" in ctx


def test_sessions_plant_every_fact_on_its_own_turn():
    from cartroute.evals.e3_memory import FACTS, make_session

    for seed in range(200):
        convo, probes = make_session(seed)
        assert len(probes) == len(FACTS), seed
        said = [t for r, t in convo if r == "user"]
        assert all(sum(t == f[0] for t in said) == 1 for f in FACTS)
        assert all(sum(t == f[1] for t in said) == 1 for f in FACTS if f[1])
