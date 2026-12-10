"""LangSmith tracing: on when LANGSMITH_API_KEY is set, a no-op otherwise. PII is masked before export.

LangChain / LangGraph calls are traced automatically once tracing is enabled. Our own agent steps are wrapped
with `traced(...)` so a whole user turn appears as one tree: turn → extraction → completeness check →
per-card research agents (run in parallel threads, still attached to their parent trace).

Redaction (cartroute.security.redact: card-number-like digit runs, emails, phones, street addresses):
  * `traced` spans: inputs and outputs pass through `process_inputs` / `process_outputs` → redact.
  * Everything else, including LangChain's auto-traced LLM calls (full prompts and completions): those runs
    don't go through `traced`, so `configure_tracing` installs a global LangSmith `Client(anonymizer=...)`
    (via `langsmith.configure(client=...)`; LangChain's tracer uses the same cached client). The prompt text
    is still exported, with PII masked. Set LANGSMITH_HIDE_INPUTS=true / LANGSMITH_HIDE_OUTPUTS=true to drop
    run inputs / outputs entirely (LangSmith's own switch; it takes precedence over the anonymizer).
"""

from __future__ import annotations

import contextvars
import os
from collections.abc import Callable
from typing import Any, TypeVar

from langsmith import traceable

from cartroute.security import redact

F = TypeVar("F", bound=Callable[..., Any])
DEFAULT_PROJECT = "cartroute"
DEFAULT_ENDPOINT = "https://api.smith.langchain.com"


def _redacted_dict(obj: Any) -> dict[str, Any]:
    out = redact(obj)
    return out if isinstance(out, dict) else {"output": out}


def install_redacting_client(api_key: str, api_url: str | None = None) -> Any:
    """Make every LangSmith export (our spans and LangChain's LLM runs) go through `redact`."""
    import langsmith
    from langsmith import Client

    client = Client(api_key=api_key, api_url=api_url, anonymizer=_redacted_dict)
    langsmith.configure(client=client)
    return client


def configure_tracing(
    api_key: str | None,
    project: str | None = None,
    *,
    endpoint: str | None = None,
    agent_id: str | None = None,
    agent_environment: str | None = None,
) -> bool:
    """Enable LangSmith tracing for this process if a key is available. Returns whether tracing is on.

    Destination: an agent address (`agent_id` + `agent_environment`, or LANGSMITH_AGENT_ID /
    LANGSMITH_AGENT_ENVIRONMENT) if one is set, else `project` (default "cartroute"). The SDK leaves runs
    untraced when an address and a project are both configured, so with an address any project is cleared.
    """
    if not api_key:
        os.environ.setdefault("LANGSMITH_TRACING", "false")
        return False
    os.environ["LANGSMITH_API_KEY"] = api_key
    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGSMITH_ENDPOINT"] = endpoint or os.environ.get("LANGSMITH_ENDPOINT") or DEFAULT_ENDPOINT
    if agent_id:
        os.environ["LANGSMITH_AGENT_ID"] = agent_id
    if agent_environment:
        os.environ["LANGSMITH_AGENT_ENVIRONMENT"] = agent_environment
    if agent_address() is not None:
        for name in ("LANGSMITH_PROJECT", "LANGCHAIN_PROJECT"):
            os.environ.pop(name, None)
    else:
        os.environ["LANGSMITH_PROJECT"] = project or os.environ.get("LANGSMITH_PROJECT") or DEFAULT_PROJECT
    from langsmith import utils as ls_utils

    ls_utils.get_env_var.cache_clear()  # the SDK memoises env lookups; make it see the values set above
    install_redacting_client(api_key, os.environ["LANGSMITH_ENDPOINT"])
    return True


def agent_address() -> dict[str, str] | None:
    """The validated LangSmith agent address from the environment, or None (raises if only half is set)."""
    from langsmith.address import agent_address as make_address

    # Read os.environ directly: the SDK's env lookups are memoised, so they miss values set after first use.
    agent_id = os.environ.get("LANGSMITH_AGENT_ID", "").strip()
    environment = os.environ.get("LANGSMITH_AGENT_ENVIRONMENT", "").strip()
    if not agent_id and not environment:
        return None
    if not (agent_id and environment):
        raise ValueError("LANGSMITH_AGENT_ID and LANGSMITH_AGENT_ENVIRONMENT must be set together")
    return dict(make_address(agent_id, environment))


def tracing_destination() -> str:
    """Human-readable destination of traces, e.g. "agent cartroute-agent (local)"; "" when tracing is off."""
    if not tracing_enabled():
        return ""
    address = agent_address()
    if address:
        return f"agent {address.get('id')} ({str(address.get('environment', '')).lower()})"
    return f"project {os.environ.get('LANGSMITH_PROJECT', DEFAULT_PROJECT)}"


def tracing_enabled() -> bool:
    return os.environ.get("LANGSMITH_TRACING", "").lower() == "true" and bool(
        os.environ.get("LANGSMITH_API_KEY")
    )


def redacting_processors(
    process_inputs: Callable[[dict], dict] | None = None,
    process_outputs: Callable[..., Any] | None = None,
) -> tuple[Callable[[dict], dict], Callable[..., dict]]:
    """Input/output processors that apply any caller-supplied processor first, then mask PII."""

    def inputs(d: dict) -> dict:
        return _redacted_dict(process_inputs(d) if process_inputs else d)

    def outputs(o: Any) -> dict:
        return _redacted_dict(process_outputs(o) if process_outputs else o)

    return inputs, outputs


def traced(name: str, run_type: str = "chain", **kwargs: Any) -> Callable[[F], F]:
    """Name a step in the trace tree, e.g. @traced("onboarding.extract"). Cheap when tracing is off.

    Inputs and outputs are PII-masked before export (see module docstring); a `process_inputs` /
    `process_outputs` passed here runs first (e.g. to drop a large catalog), then redaction.
    """
    pin, pout = redacting_processors(kwargs.pop("process_inputs", None), kwargs.pop("process_outputs", None))
    return traceable(name=name, run_type=run_type, process_inputs=pin, process_outputs=pout, **kwargs)  # type: ignore[return-value]


def in_current_context(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a function so it runs in a copy of the caller's context: worker threads keep the parent trace."""
    ctx = contextvars.copy_context()

    def run(*args: Any, **kw: Any) -> Any:
        return ctx.copy().run(fn, *args, **kw)

    return run


def configure_tracing_from(settings: Any) -> bool:
    """`configure_tracing` with every LangSmith field of a `Settings`."""
    return configure_tracing(
        settings.langsmith_api_key,
        settings.langsmith_project,
        endpoint=settings.langsmith_endpoint,
        agent_id=settings.langsmith_agent_id,
        agent_environment=settings.langsmith_agent_environment,
    )
