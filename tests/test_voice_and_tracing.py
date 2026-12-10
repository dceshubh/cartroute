"""Voice transcription wrapper and LangSmith tracing switch (no network)."""

from __future__ import annotations

import os
import threading

import pytest

from cartroute.config import Settings
from cartroute.llm import LLMConfigError
from cartroute.observability import (
    configure_tracing,
    in_current_context,
    tracing_destination,
    tracing_enabled,
)
from cartroute.voice import audio_fingerprint, transcribe


def test_fingerprint_is_stable_and_distinct():
    assert audio_fingerprint(b"abc") == audio_fingerprint(b"abc") != audio_fingerprint(b"abd")


def test_transcribe_needs_a_key_and_skips_empty_audio(monkeypatch):
    with pytest.raises(LLMConfigError):
        transcribe(b"x", Settings(llm_provider="fake"))
    assert transcribe(b"", Settings(llm_provider="openai", openai_api_key="sk-test")) == ""


def test_transcribe_sends_audio_with_configured_model(monkeypatch):
    seen = {}

    class FakeTranscriptions:
        def create(self, model, file, prompt):
            seen.update(model=model, name=file.name, data=file.read(), prompt=prompt)
            return type("R", (), {"text": "  milk and eggs \n"})()

    class FakeClient:
        def __init__(self, api_key):
            self.audio = type("A", (), {"transcriptions": FakeTranscriptions()})()

    monkeypatch.setattr("openai.OpenAI", FakeClient)
    s = Settings(llm_provider="openai", openai_api_key="sk-test", model_transcribe="gpt-4o-transcribe")
    assert transcribe(b"RIFF", s) == "milk and eggs"
    assert seen["model"] == "gpt-4o-transcribe" and seen["name"] == "speech.wav" and seen["data"] == b"RIFF"
    assert "Costco" in seen["prompt"]


def test_tracing_turns_on_only_with_a_key(monkeypatch):
    installed = []
    monkeypatch.setattr(
        "cartroute.observability.install_redacting_client", lambda key, url=None: installed.append(key)
    )
    for k in LANGSMITH_VARS:
        monkeypatch.delenv(k, raising=False)
    assert configure_tracing(None) is False and not tracing_enabled()
    monkeypatch.delenv("LANGSMITH_TRACING", raising=False)
    assert configure_tracing("lsv2_test", "cartroute-test") is True and tracing_enabled()
    assert os.environ["LANGSMITH_PROJECT"] == "cartroute-test"
    assert tracing_destination() == "project cartroute-test"
    assert installed == ["lsv2_test"]  # every export goes through the PII-masking client


LANGSMITH_VARS = (
    "LANGSMITH_API_KEY",
    "LANGSMITH_TRACING",
    "LANGSMITH_PROJECT",
    "LANGCHAIN_PROJECT",
    "LANGSMITH_ENDPOINT",
    "LANGSMITH_AGENT_ID",
    "LANGSMITH_AGENT_ENVIRONMENT",
)


def test_tracing_to_an_agent_address_clears_any_project(monkeypatch):
    """The SDK stops tracing when an agent address and a project are both set; the address must win."""
    urls = []
    monkeypatch.setattr(
        "cartroute.observability.install_redacting_client", lambda key, url=None: urls.append(url)
    )
    for k in LANGSMITH_VARS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LANGSMITH_PROJECT", "left-over")
    on = configure_tracing(
        "lsv2_test", "cartroute", endpoint="https://api.smith.langchain.com",
        agent_id="cartroute-agent", agent_environment="local",
    )  # fmt: skip
    assert on and "LANGSMITH_PROJECT" not in os.environ
    assert tracing_destination() == "agent cartroute-agent (local)"
    assert urls == ["https://api.smith.langchain.com"]


def test_settings_read_the_langsmith_agent_address(monkeypatch, tmp_path):
    from cartroute.config import load_settings

    for k in LANGSMITH_VARS:
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    env.write_text("LANGSMITH_AGENT_ID=cartroute-agent\nLANGSMITH_AGENT_ENVIRONMENT=local\n")
    s = load_settings(env)
    assert (s.langsmith_agent_id, s.langsmith_agent_environment) == ("cartroute-agent", "local")
    assert s.langsmith_project is None and s.langsmith_endpoint == "https://api.smith.langchain.com"


def test_in_current_context_carries_context_into_threads():
    import contextvars

    var = contextvars.ContextVar("v", default="unset")
    var.set("parent")
    out = []
    t = threading.Thread(target=in_current_context(lambda: out.append(var.get())))
    t.start()
    t.join()
    assert out == ["parent"]


def test_transcription_cost_is_charged_to_the_current_run(tmp_path):
    from types import SimpleNamespace

    from cartroute.monitoring import Monitor
    from cartroute.voice import charge_transcription

    usage = SimpleNamespace(
        model_dump=lambda: {
            "type": "tokens",
            "input_tokens": 1000,
            "input_token_details": {"audio_tokens": 1000},
            "output_tokens": 50,
        }
    )
    m = Monitor(
        tmp_path / "mon.sqlite",
        prices={"gpt-4o-transcribe": {"input": 2.5, "audio_input": 2.5, "output": 10}},
    )
    with m.run("voice.transcribe", "alice", evals=False) as run:
        usd = charge_transcription(SimpleNamespace(text="milk", usage=usage), "gpt-4o-transcribe")
        run.observe({"reply": "milk"})
    [r] = m.runs()
    assert usd == pytest.approx((1000 * 2.5 + 50 * 10) / 1e6)
    assert r["audio_usd"] == pytest.approx(usd) and r["cost_usd"] == pytest.approx(usd)
