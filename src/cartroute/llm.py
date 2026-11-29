"""Single place where chat models are created. Everything else depends on `BaseChatModel` only."""

from __future__ import annotations

from collections.abc import Sequence

from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from cartroute.config import Settings


class LLMConfigError(RuntimeError):
    pass


def chat_model(role: str, settings: Settings, fake_responses: Sequence[str] | None = None) -> BaseChatModel:
    """Return the chat model for `role` ("router" | "planner").

    provider "fake" returns scripted responses — for tests and offline demos only. Results produced
    with it are blocked from reports by `evals.harness.check_runs`.
    """
    if settings.llm_provider == "fake":
        return FakeListChatModel(responses=list(fake_responses or ['{"intent": "question"}']))
    if settings.llm_provider == "openai":
        if not settings.openai_api_key:
            raise LLMConfigError(
                "CARTROUTE_LLM_PROVIDER=openai but OPENAI_API_KEY is not set (see .env.example)"
            )
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as e:  # optional dependency
            raise LLMConfigError("install the OpenAI extra: uv sync --extra openai") from e
        model = {"router": settings.model_router, "planner": settings.model_planner}.get(role)
        if model is None:
            raise LLMConfigError(f"unknown model role {role!r}")
        return ChatOpenAI(model=model, api_key=settings.openai_api_key)
    raise LLMConfigError(f"unknown CARTROUTE_LLM_PROVIDER {settings.llm_provider!r}")


def model_id(model: BaseChatModel) -> str:
    """Identifier recorded in run folders."""
    if isinstance(model, FakeListChatModel):
        return "fake-list-chat-model"
    return str(getattr(model, "model_name", None) or getattr(model, "model", None) or type(model).__name__)
