"""Chat graph skeleton: intent routing + persistent thread state.

Only the router and the running-list logger do real work today. The other intents return an
explicit "not implemented yet" reply so that nothing pretends to plan, parse receipts, or
update profiles before those features exist.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.graph.state import CompiledStateGraph

log = logging.getLogger(__name__)


class Intent(StrEnum):
    LOG_ITEMS = "log_items"
    PLAN_TRIP = "plan_trip"
    RECEIPT = "receipt"
    PROFILE_CHANGE = "profile_change"
    EDIT = "edit"
    QUESTION = "question"


ROUTER_PROMPT = (
    "You classify one message from a grocery-planning chat into exactly one intent.\n"
    "Intents: log_items (user lists things to buy), plan_trip (asks for a shopping plan/itinerary), "
    "receipt (uploads or describes a receipt), profile_change (cards, memberships, home, preferences), "
    "edit (changes the current plan), question (anything else).\n"
    'Reply with JSON only: {"intent": "<one of the intents>"}'
)


def _append_unique(left: list[str], right: list[str]) -> list[str]:
    """Append-only, de-duplicated. Removal ("drop milk") will need an explicit reset/overwrite path."""
    out = list(left)
    out.extend(x for x in right if x not in out)
    return out


class ChatState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    intent: str
    running_list: Annotated[list[str], _append_unique]


_JSON_OBJ = re.compile(r"\{.*\}", re.DOTALL)


def parse_intent(text: str) -> Intent:
    """Parse the router's JSON reply; anything malformed falls back to QUESTION (never guesses an action)."""
    m = _JSON_OBJ.search(text or "")
    if m:
        try:
            value = json.loads(m.group(0)).get("intent")
            return Intent(value)
        except (json.JSONDecodeError, ValueError, AttributeError):
            pass
    log.warning("router returned unparseable output; falling back to 'question'")
    return Intent.QUESTION


def _last_human(state: ChatState) -> str:
    for m in reversed(state.get("messages", [])):
        if isinstance(m, HumanMessage):
            return str(m.content)
    return ""


def split_items(text: str) -> list[str]:
    """Naive comma/newline/'and' splitter for logged items. Replaced by LLM parsing + catalog resolution."""
    text = re.sub(r"^(add|buy|need|get|i need)\b\s*:?\s*", "", text.strip(), flags=re.IGNORECASE)
    parts = re.split(r",|\n|\band\b", text)
    return [p.strip(" .;").lower() for p in parts if p.strip(" .;")]


def build_chat_graph(
    router_model: BaseChatModel, checkpointer: BaseCheckpointSaver | None = None
) -> CompiledStateGraph:
    def router(state: ChatState) -> dict[str, Any]:
        reply = router_model.invoke([SystemMessage(ROUTER_PROMPT), HumanMessage(_last_human(state))])
        # `.text` flattens content-block lists (e.g. Responses API / reasoning models) into plain text.
        return {"intent": parse_intent(reply.text).value}

    def log_items(state: ChatState) -> dict[str, Any]:
        items = split_items(_last_human(state))
        current = _append_unique(state.get("running_list", []), items)
        msg = f"Added {len(items)} item(s). Running list: {', '.join(current) or '(empty)'}."
        return {"running_list": items, "messages": [AIMessage(msg)]}

    def not_yet(state: ChatState) -> dict[str, Any]:
        return {
            "messages": [
                AIMessage(f"Intent '{state['intent']}' recognised, but this feature is not implemented yet.")
            ]
        }

    g = StateGraph(ChatState)
    g.add_node("router", router)
    g.add_node("log_items", log_items)
    g.add_node("not_yet", not_yet)
    g.add_edge(START, "router")
    g.add_conditional_edges(
        "router",
        lambda s: "log_items" if s["intent"] == Intent.LOG_ITEMS else "not_yet",
        {"log_items": "log_items", "not_yet": "not_yet"},
    )
    g.add_edge("log_items", END)
    g.add_edge("not_yet", END)
    return g.compile(checkpointer=checkpointer)


@contextmanager
def sqlite_checkpointer(path: Path) -> Iterator[SqliteSaver]:
    """SQLite-backed thread persistence; the connection is closed when the block exits.

    `check_same_thread=False` is safe: SqliteSaver serialises access with its own lock.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    try:
        yield SqliteSaver(conn)
    finally:
        conn.close()
