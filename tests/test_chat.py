import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import HumanMessage

from cartroute.config import Settings
from cartroute.graph.chat_graph import (
    Intent,
    build_chat_graph,
    parse_intent,
    split_items,
    sqlite_checkpointer,
)
from cartroute.llm import LLMConfigError, chat_model, model_id


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"intent": "plan_trip"}', Intent.PLAN_TRIP),
        ('Sure! {"intent": "log_items"} hope that helps', Intent.LOG_ITEMS),
        ('{"intent": "buy_stuff"}', Intent.QUESTION),
        ("not json", Intent.QUESTION),
        ("", Intent.QUESTION),
    ],
)
def test_parse_intent_never_guesses(text, expected):
    assert parse_intent(text) is expected


def test_split_items():
    assert split_items("add milk, eggs and bread.") == ["milk", "eggs", "bread"]
    assert split_items("needles, getaway snacks") == [
        "needles",
        "getaway snacks",
    ]  # prefixes need a word boundary


def test_graph_routes_and_persists_across_reopen(tmp_path):
    db = tmp_path / "t.sqlite"
    cfg = {"configurable": {"thread_id": "t1"}}
    model = FakeListChatModel(
        responses=['{"intent": "log_items"}', '{"intent": "log_items"}', '{"intent": "plan_trip"}']
    )
    with sqlite_checkpointer(db) as saver:
        g = build_chat_graph(model, saver)
        g.invoke({"messages": [HumanMessage("milk, eggs")]}, cfg)
        s = g.invoke({"messages": [HumanMessage("eggs, paneer")]}, cfg)
        assert s["running_list"] == ["milk", "eggs", "paneer"]  # de-duplicated
        s = g.invoke({"messages": [HumanMessage("plan saturday")]}, cfg)
        assert s["intent"] == "plan_trip" and "not implemented yet" in s["messages"][-1].content

    with sqlite_checkpointer(db) as saver:
        reopened = build_chat_graph(FakeListChatModel(responses=["{}"]), saver)
        snap = reopened.get_state(cfg)
        assert snap.values["running_list"] == ["milk", "eggs", "paneer"]
        assert len(snap.values["messages"]) == 6
        assert not reopened.get_state({"configurable": {"thread_id": "t2"}}).values  # threads are isolated


def test_router_reads_content_block_replies():
    """Responses-API / reasoning models return a list of content blocks, not a string."""
    from langchain_core.messages import AIMessage

    class BlockModel(FakeListChatModel):
        def invoke(self, *a, **k):  # type: ignore[override]
            return AIMessage(content=[{"type": "text", "text": '{"intent": "plan_trip"}'}])

    g = build_chat_graph(BlockModel(responses=["x"]))
    assert g.invoke({"messages": [HumanMessage("plan it")]})["intent"] == "plan_trip"


def test_llm_factory():
    assert model_id(chat_model("router", Settings(llm_provider="fake"))) == "fake-list-chat-model"
    with pytest.raises(LLMConfigError, match="OPENAI_API_KEY"):
        chat_model("router", Settings(llm_provider="openai", openai_api_key=None))
    with pytest.raises(LLMConfigError, match="unknown"):
        chat_model("router", Settings(llm_provider="nope"))
    assert "sk-secret" not in repr(Settings(openai_api_key="sk-secret", kroger_client_secret="ks"))
