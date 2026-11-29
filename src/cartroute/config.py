"""Runtime settings from environment variables (optionally loaded from a local `.env`)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    llm_provider: str = "fake"  # "fake" (offline, tests/demos) or "openai"
    openai_api_key: str | None = field(default=None, repr=False)
    model_router: str = "gpt-5-nano"
    model_planner: str = "gpt-5-mini"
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

    return Settings(
        llm_provider=env("CARTROUTE_LLM_PROVIDER") or "fake",
        openai_api_key=env("OPENAI_API_KEY"),
        model_router=env("CARTROUTE_MODEL_ROUTER") or "gpt-5-nano",
        model_planner=env("CARTROUTE_MODEL_PLANNER") or "gpt-5-mini",
        kroger_client_id=env("KROGER_CLIENT_ID"),
        kroger_client_secret=env("KROGER_CLIENT_SECRET"),
        state_dir=Path(env("CARTROUTE_STATE_DIR") or ".cartroute"),
    )
