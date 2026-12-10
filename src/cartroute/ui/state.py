"""Shared resources and session helpers for the web app's pages."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import streamlit as st
from langgraph.checkpoint.sqlite import SqliteSaver

from cartroute.accounts.profile import UserProfile
from cartroute.accounts.store import AccountStore
from cartroute.config import load_settings
from cartroute.data.world import DEFAULT_CHAINS, World, load_chains, load_world
from cartroute.domain.models import Chain
from cartroute.llm import llm_available
from cartroute.voice import audio_fingerprint, transcribe

REPO = Path(__file__).resolve().parents[3]
DEMO_WORLD = REPO / "examples" / "demo_world"
NETWORKS = ["visa", "mastercard", "amex", "discover"]


@st.cache_resource
def accounts() -> AccountStore:
    return AccountStore(load_settings().state_dir / "accounts.sqlite")


@st.cache_resource
def chains() -> list[Chain]:
    return list(load_chains(DEFAULT_CHAINS).values())


@st.cache_resource
def demo_world() -> World:
    return load_world(DEMO_WORLD)


@st.cache_resource
def planner_saver() -> SqliteSaver:
    """One SQLite checkpointer for all planner threads (thread id = user id), open for the app's lifetime."""
    path = load_settings().state_dir / "planner.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(str(path), check_same_thread=False))


@st.cache_resource
def market_service() -> Any:
    """Store discovery + parallel price agents + price cache (one per app process)."""
    from cartroute.agents.market import build_market_service

    return build_market_service(load_settings(), chains())


@st.cache_resource
def monitor() -> Any:
    """Run records, online evals and alarms (monitoring.sqlite); the sampled price judge when AI is on."""
    from cartroute.llm import chat_model
    from cartroute.monitoring import enable_online_judge, monitor_for

    settings = load_settings()
    m = monitor_for(settings.state_dir)
    if llm_available(settings):
        enable_online_judge(m, chat_model("judge", settings))
    return m


@st.cache_resource
def history() -> Any:
    """Purchase history from receipts (SQLite)."""
    from cartroute.memory.history import PurchaseHistory

    return PurchaseHistory(load_settings().state_dir / "history.sqlite")


@st.cache_resource
def memory_store() -> Any:
    """Long-term preferences: LangGraph SqliteStore with ("user", uid, "prefs") namespaces."""
    from langgraph.store.sqlite import SqliteStore

    path = load_settings().state_dir / "memory.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    store = SqliteStore(sqlite3.connect(str(path), check_same_thread=False, isolation_level=None))
    store.setup()
    return store


def pages() -> dict[str, Any]:
    """This session's st.Page objects by key (filled by the app shell), for st.switch_page."""
    return st.session_state.setdefault("cr_pages", {})


def flash(message: str) -> None:
    """Show a toast after the next rerun (a toast right before st.rerun() would be lost)."""
    st.session_state["cr_flash"] = message


def show_flash() -> None:
    if message := st.session_state.pop("cr_flash", None):
        st.toast(message)


def planner_thread(user_id: str) -> dict:
    return {"configurable": {"thread_id": f"{user_id}:planner"}}


def ai_on() -> bool:
    return llm_available(load_settings())


def chain_name(chain_id: str | None) -> str:
    return {c.chain_id: c.name for c in chains()}.get(chain_id or "", chain_id or "")


def current_profile() -> UserProfile | None:
    uid = st.session_state.get("user_id")
    return accounts().get_profile(uid) if uid else None


def require_profile() -> UserProfile:
    profile = current_profile()
    if profile is None:  # session expired between reruns
        st.session_state.clear()
        st.rerun()
    assert profile is not None
    return profile


def save(profile: UserProfile) -> None:
    accounts().save_profile(profile)


def voice_input(key: str) -> str | None:
    """Microphone recorder; returns the transcript once per recording (None otherwise)."""
    settings = load_settings()
    if not llm_available(settings):
        return None
    clip = st.audio_input("Or say it", key=key)
    if clip is None:
        return None
    data = clip.getvalue()
    fp = audio_fingerprint(data)
    if st.session_state.get(f"{key}_done") == fp:
        return None
    st.session_state[f"{key}_done"] = fp
    try:
        with (
            st.spinner("Listening…"),
            monitor().run("voice.transcribe", str(st.session_state.get("user_id") or ""), evals=False) as run,
        ):
            text = transcribe(data, settings)
            run.observe({"reply": text})
    except Exception as e:  # most often: the API key lacks the audio permission
        msg = str(e)
        if "api.model.audio" in msg or "insufficient permissions" in msg.lower():
            st.error(
                "Voice needs the **Audio** permission on your OpenAI API key (scope "
                "`api.model.audio.request`). Enable it in the OpenAI dashboard and try again."
            )
        else:
            st.error(f"Couldn't transcribe that: {type(e).__name__}: {e}")
        return None
    if not text:
        st.warning("I didn't catch anything. Try again a little closer to the mic.")
    return text or None
