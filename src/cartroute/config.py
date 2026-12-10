"""Runtime settings from environment variables (optionally loaded from a local `.env`)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

DEPLOY_MODES = ("local", "aws")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    # "local": one process calls OpenAI / Kroger / OSM directly with keys from .env (development; default).
    # "aws": the container stack (deploy/compose.yaml): OpenAI only via the LLM gateway, tools only via the
    # MCP gateway; this process holds no provider or Kroger keys (ADR-027).
    deploy_mode: str = "local"
    openai_base_url: str | None = None  # the LLM gateway in aws mode, e.g. http://llm-gateway:8820/v1
    mcp_gateway_url: str | None = None  # e.g. http://mcp-gateway:8810/mcp
    mcp_gateway_token: str | None = field(default=None, repr=False)
    llm_provider: str = "fake"  # "openai", or "fake" (offline tests/demos; default when no API key is set)
    openai_api_key: str | None = field(default=None, repr=False)
    # Defaults chosen by the model bake-off (docs/DECISIONS.md ADR-011); override in .env.
    model_router: str = "gpt-6-luna"
    model_extractor: str = "gpt-6.2-sol"
    model_planner: str = "gpt-6.2-sol"
    model_judge: str = "gpt-5.5"  # price-faithfulness judge: a different model from the extractor (ADR-022)
    model_research: str = "gpt-6-luna"  # web-search step; must support the hosted web-search tool
    web_search_tool: str = "web_search"
    model_transcribe: str = "gpt-4o-transcribe"
    max_brands: int = 15  # store brands the live market scans per trip (nearest first)
    router_backend: str = "llm"  # "llm" or "decisions" (OpenAI Decisions API; needs api.decisions.write)
    langsmith_api_key: str | None = field(default=None, repr=False)
    # Where traces go: an agent address (LANGSMITH_AGENT_ID + LANGSMITH_AGENT_ENVIRONMENT) or, without one, a
    # project. The SDK refuses to trace when both are set, so the project is only used without an address.
    langsmith_project: str | None = None
    langsmith_endpoint: str = "https://api.smith.langchain.com"
    langsmith_agent_id: str | None = None
    langsmith_agent_environment: str | None = None
    kroger_client_id: str | None = None
    kroger_client_secret: str | None = field(default=None, repr=False)
    state_dir: Path = field(default_factory=lambda: Path(".cartroute"))

    @property
    def kroger_configured(self) -> bool:
        return bool(self.kroger_client_id and self.kroger_client_secret)


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or Path(".env"), override=False)

    def env(name: str) -> str | None:
        v = os.environ.get(name, "").strip()
        return v or None

    key = env("OPENAI_API_KEY")
    mode = (env("CARTROUTE_DEPLOY_MODE") or "local").lower()
    if mode not in DEPLOY_MODES:
        raise ConfigError(f"CARTROUTE_DEPLOY_MODE must be one of {DEPLOY_MODES}, not {mode!r}")
    base_url, mcp_url, mcp_token = (
        env("OPENAI_BASE_URL"),
        env("CARTROUTE_MCP_GATEWAY_URL"),
        env("CARTROUTE_MCP_TOKEN"),
    )
    if mode == "aws":
        missing = [
            name
            for name, value in (
                ("OPENAI_BASE_URL (the LLM gateway)", base_url),
                ("OPENAI_API_KEY (the app's LLM-gateway key)", key),
                ("CARTROUTE_MCP_GATEWAY_URL", mcp_url),
                ("CARTROUTE_MCP_TOKEN", mcp_token),
            )
            if not value
        ]
        if missing:
            raise ConfigError("CARTROUTE_DEPLOY_MODE=aws needs " + ", ".join(missing))
        if key and key.startswith("sk-"):
            raise ConfigError("aws mode: OPENAI_API_KEY must be the LLM-gateway key, not a provider key")
    return Settings(
        deploy_mode=mode,
        openai_base_url=base_url,
        mcp_gateway_url=mcp_url,
        mcp_gateway_token=mcp_token,
        llm_provider=env("CARTROUTE_LLM_PROVIDER") or ("openai" if key else "fake"),
        openai_api_key=key,
        model_router=env("CARTROUTE_MODEL_ROUTER") or Settings.model_router,
        model_extractor=env("CARTROUTE_MODEL_EXTRACTOR") or Settings.model_extractor,
        model_planner=env("CARTROUTE_MODEL_PLANNER") or Settings.model_planner,
        model_research=env("CARTROUTE_MODEL_RESEARCH") or Settings.model_research,
        model_judge=env("CARTROUTE_MODEL_JUDGE") or Settings.model_judge,
        web_search_tool=env("CARTROUTE_WEB_SEARCH_TOOL") or "web_search",
        model_transcribe=env("CARTROUTE_MODEL_TRANSCRIBE") or Settings.model_transcribe,
        router_backend=env("CARTROUTE_ROUTER_BACKEND") or Settings.router_backend,
        max_brands=int(env("CARTROUTE_MAX_BRANDS") or Settings.max_brands),
        langsmith_api_key=env("LANGSMITH_API_KEY"),
        langsmith_project=env("LANGSMITH_PROJECT"),
        langsmith_endpoint=env("LANGSMITH_ENDPOINT") or Settings.langsmith_endpoint,
        langsmith_agent_id=env("LANGSMITH_AGENT_ID"),
        langsmith_agent_environment=env("LANGSMITH_AGENT_ENVIRONMENT"),
        kroger_client_id=env("KROGER_CLIENT_ID"),
        kroger_client_secret=env("KROGER_CLIENT_SECRET"),
        state_dir=Path(env("CARTROUTE_STATE_DIR") or ".cartroute"),
    )
