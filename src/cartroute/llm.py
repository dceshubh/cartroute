"""Single place where chat models are created. Everything else depends on LangChain interfaces only."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.runnables import Runnable

from cartroute.config import Settings


class LLMConfigError(RuntimeError):
    pass


def llm_available(settings: Settings) -> bool:
    return settings.llm_provider == "openai" and bool(settings.openai_api_key)


def chat_model(role: str, settings: Settings, fake_responses: Sequence[str] | None = None) -> BaseChatModel:
    """Return the chat model for `role` ("router" | "planner" | "extractor" | "judge").

    provider "fake" returns scripted responses, for tests and offline demos only. Results produced with
    it are blocked from reports by `evals.harness.check_runs`.
    """
    if settings.llm_provider == "fake":
        return FakeListChatModel(responses=list(fake_responses or ['{"intent": "question"}']))
    if settings.llm_provider == "openai":
        if not settings.openai_api_key:
            raise LLMConfigError(
                "CARTROUTE_LLM_PROVIDER=openai but OPENAI_API_KEY is not set (see .env.example)"
            )
        from langchain_openai import ChatOpenAI

        model = {
            "router": settings.model_router,
            "planner": settings.model_planner,
            "extractor": settings.model_extractor,
            "judge": settings.model_judge,
        }.get(role)
        if model is None:
            raise LLMConfigError(f"unknown model role {role!r}")
        # A stable per-role cache key helps the provider reuse the cached prompt prefix across calls.
        return ChatOpenAI(
            model=model,
            api_key=settings.openai_api_key,
            model_kwargs={"prompt_cache_key": f"cartroute-{role}"},
            **gateway_kwargs(settings),
        )
    raise LLMConfigError(f"unknown CARTROUTE_LLM_PROVIDER {settings.llm_provider!r}")


def search_model(
    settings: Settings, timeout: float | None = None, allowed_domains: Sequence[str] | None = None
) -> Runnable:
    """A Responses-API model bound to OpenAI's hosted web-search tool (returns cited answers).

    `allowed_domains` restricts the search to those sites (and their subdomains): the price agents use it to
    enforce their source order (the store's own website, then delivery apps).

    `timeout` (seconds per request) lets experiments give competing arms the same time budget.
    """
    if not llm_available(settings):
        raise LLMConfigError("web research needs CARTROUTE_LLM_PROVIDER=openai and OPENAI_API_KEY")
    from langchain_openai import ChatOpenAI

    llm = ChatOpenAI(
        model=settings.model_research,
        api_key=settings.openai_api_key,
        use_responses_api=True,
        timeout=timeout,
        **gateway_kwargs(settings),
    )
    tool: dict[str, Any] = {"type": settings.web_search_tool}
    if allowed_domains:
        tool["filters"] = {"allowed_domains": sorted(set(allowed_domains))}
    return llm.bind_tools([tool])


class DomainSearch:
    """Web-search models restricted to given domains, built on first use and reused."""

    def __init__(self, make: Callable[[tuple[str, ...]], Runnable]) -> None:
        self.make, self._models = make, {}

    def for_domains(self, domains: Sequence[str]) -> Runnable:
        key = tuple(sorted(set(domains)))
        if key not in self._models:
            self._models[key] = self.make(key)
        return self._models[key]


def gateway_kwargs(settings: Settings) -> dict[str, Any]:
    """In aws mode, point the OpenAI client at the LLM gateway and tag each request with the acting
    user's hashed id (for per-user limits). In local mode: nothing, the client talks to OpenAI directly."""
    if settings.deploy_mode != "aws" or not settings.openai_base_url:
        return {}
    import httpx

    from cartroute.gateways.identity import USER_HEADER, current_user_tag

    def tag(request: httpx.Request) -> None:
        request.headers[USER_HEADER] = current_user_tag()

    async def atag(request: httpx.Request) -> None:
        tag(request)

    return {
        "base_url": settings.openai_base_url,
        "http_client": httpx.Client(timeout=180.0, event_hooks={"request": [tag]}),
        "http_async_client": httpx.AsyncClient(timeout=180.0, event_hooks={"request": [atag]}),
    }


def model_id(model: BaseChatModel) -> str:
    """Identifier recorded in run folders."""
    if isinstance(model, FakeListChatModel):
        return "fake-list-chat-model"
    return str(getattr(model, "model_name", None) or getattr(model, "model", None) or type(model).__name__)
