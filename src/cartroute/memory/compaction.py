"""Conversation compaction with a memory writer that runs first.

When a thread's older turns pass COMPACT_AT of the token budget, two things happen, in this order:
  1. memory writer: one batched extraction pulls durable facts (preferences) out of the turns about to be
     summarised and stores them in long-term memory, so no fact depends on the summary surviving;
  2. compaction: those turns become a short running summary; only the summary + the last KEEP_LAST turns are
     sent to the model from then on.
The full transcript stays in SQLite (nothing is deleted); only what the model sees shrinks.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.store.base import BaseStore
from pydantic import BaseModel, Field

from cartroute.memory.history import remember_explicit
from cartroute.observability import traced

TOKEN_BUDGET = 4000  # tokens of conversation the planner may see
COMPACT_AT = 0.6  # compact at the first turn boundary past 60% of the budget
KEEP_LAST = 6


def approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class Fact(BaseModel):
    item: str = Field(description="Grocery item the fact is about")
    preference: str = Field(description="The lasting preference, in the user's words")


class Facts(BaseModel):
    facts: list[Fact] = []


WRITER_PROMPT = (
    "From this shopping conversation, list LASTING product preferences the user stated (brands, "
    "organic, sizes, "
    "stores they avoid for an item). Latest statement wins when they changed their mind. Skip "
    "one-off list items."
)
SUMMARY_PROMPT = (
    "Summarise this shopping conversation in at most 6 short bullet points for the assistant's own "
    "memory: the "
    "current list, trip constraints (day, store limits), and any corrections. Keep numbers exact."
)


@dataclass
class Compacted:
    summary: str | None
    recent: list[tuple[str, str]]
    compacted_turns: int = 0
    facts_written: int = 0


def unsummarized(
    transcript: Sequence[tuple[str, str]], total: int, summarized_count: int
) -> list[tuple[str, str]]:
    """The turns of `transcript` not yet folded into the summary.

    `transcript` is the newest `len(transcript)` of `total` messages (the store caps what it returns), while
    `summarized_count` counts from the very first message, so it is shifted by the messages left out.
    """
    offset = total - len(transcript)
    return list(transcript[max(0, summarized_count - offset) :])


def needs_compaction(turns: Sequence[tuple[str, str]], budget: int = TOKEN_BUDGET) -> bool:
    return sum(approx_tokens(t) for _, t in turns) > COMPACT_AT * budget and len(turns) > KEEP_LAST


@traced("memory.compact")
def compact(
    turns: Sequence[tuple[str, str]],
    llm: BaseChatModel,
    store: BaseStore | None = None,
    user_id: str | None = None,
    previous_summary: str | None = None,
) -> Compacted:
    if not needs_compaction(turns):
        return Compacted(previous_summary, list(turns))
    older, recent = list(turns[:-KEEP_LAST]), list(turns[-KEEP_LAST:])
    text = "\n".join(f"{r}: {t}" for r, t in older)
    written = 0
    if store is not None and user_id:
        raw = llm.with_structured_output(Facts).invoke([SystemMessage(WRITER_PROMPT), HumanMessage(text)])
        facts = raw if isinstance(raw, Facts) else Facts.model_validate(raw)
        for f in facts.facts:
            remember_explicit(store, user_id, f.item, f.preference, "conversation (before compaction)")
            written += 1
    prior = f"Earlier summary:\n{previous_summary}\n\n" if previous_summary else ""
    summary = llm.invoke([SystemMessage(SUMMARY_PROMPT), HumanMessage(prior + text)]).text.strip()
    return Compacted(summary, recent, len(older), written)
