"""Visual layer for the Streamlit app: fonts, colours and small HTML components.

Every dynamic string is HTML-escaped before it is placed in markup, so user input and LLM output can
never inject HTML or scripts into the page. Links are only rendered for http(s) URLs.
"""

from __future__ import annotations

import re
from html import escape
from pathlib import Path

import streamlit as st

FONTS = (
    "https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700"
    "&family=Inter:wght@400;500;600;700&display=swap"
)
STYLE = Path(__file__).with_name("style.css")

__all__ = ["escape"]


def _minified_css() -> str:
    """One line, no comments: a blank line would end Streamlit's HTML block and print the CSS as text."""
    css = re.sub(r"/\*.*?\*/", "", STYLE.read_text(), flags=re.S)
    return re.sub(r"\s+", " ", css).strip()


def panel():  # noqa: ANN201 - returns Streamlit's container context manager
    """A white, bordered card. Keyed so CSS can style it (Streamlit gives keyed containers a class)."""
    n = st.session_state.get("_cr_panel", 0) + 1
    st.session_state["_cr_panel"] = n
    return st.container(border=True, key=f"crpanel_{n}")


def inject() -> None:
    st.session_state["_cr_panel"] = 0  # panel keys restart every run, so they stay stable across reruns
    st.markdown(
        f'<link href="{FONTS}" rel="stylesheet"><style>{_minified_css()}</style>', unsafe_allow_html=True
    )


def html(markup: str) -> None:
    st.markdown(markup, unsafe_allow_html=True)


def link(url: str | None, text: str = "source") -> str:
    if not url or not url.startswith(("http://", "https://")):
        return ""
    return f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener">{escape(text)}</a>'


def page_header(eyebrow: str, title: str, subtitle: str = "") -> None:
    sub = f"<p>{escape(subtitle)}</p>" if subtitle else ""
    html(
        f'<div class="cr-head"><div '
        f'class="cr-eyebrow">{escape(eyebrow)}</div><h1>{escape(title)}</h1>{sub}</div>'
    )


def hero(title: str, subtitle: str) -> None:
    html(f'<div class="cr-hero"><h1>{escape(title)}</h1><p>{escape(subtitle)}</p></div>')


def section(title: str) -> None:
    html(f'<div class="cr-section">{escape(title)}</div>')


def eyebrow(text: str) -> None:
    html(f'<div class="cr-eyebrow">{escape(text)}</div>')


def chips(items: list[tuple[str, str]]) -> str:
    """[(text, tone)] → HTML; tone in {"", "amber", "blue", "grey", "red"}."""
    return "".join(f'<span class="cr-chip {escape(t)}">{escape(x)}</span>' for x, t in items)


def feature(n: int, title: str, body: str) -> str:
    return (
        f'<div class="cr-feature"><div class="n">{n}</div>'
        f"<div><b>{escape(title)}</b><span>{escape(body)}</span></div></div>"
    )


def kv(rows: list[tuple[str, str]]) -> str:
    """Key/value rows; values may contain pre-built (already escaped) chip HTML."""
    return "".join(
        f'<div class="cr-kv"><span class="k">{escape(k)}</span><span>{v}</span></div>' for k, v in rows
    )


def card(inner_html: str) -> None:
    html(f'<div class="cr-card">{inner_html}</div>')


def stop_header(n: int, store: str, sub: str) -> None:
    html(
        f'<div class="cr-stop"><div class="badge">{n}</div><div><div class="title">{escape(store)}</div>'
        f'<div class="sub">{escape(sub)}</div></div></div>'
    )


def stat(label: str, value: str, good: bool = False, hint: str = "") -> str:
    h = f'<div class="hint">{escape(hint)}</div>' if hint else ""
    return (
        f'<div class="cr-stat{" good" if good else ""}"><div class="label">{escape(label)}</div>'
        f'<div class="value">{escape(value)}</div>{h}</div>'
    )


def stats_row(items: list[str]) -> None:
    for col, markup in zip(st.columns(len(items)), items, strict=True):
        col.markdown(markup, unsafe_allow_html=True)


def banner(text: str, tone: str = "") -> None:
    html(f'<div class="cr-banner {escape(tone)}">{escape(text)}</div>')


def sidebar_me(name: str, pills: list[str]) -> None:
    initials = "".join(w[0] for w in name.split()[:2]).upper() or "?"
    pill_html = "".join(f'<span class="cr-pill">{escape(p)}</span>' for p in pills)
    html(
        '<div class="cr-brand"><span class="dot">🛒</span>CartRoute</div>'
        f'<div class="cr-me"><div class="cr-avatar">{escape(initials)}</div>'
        f'<div><div class="nm">{escape(name)}</div><div>{pill_html}</div></div></div>'
    )


def credit_card(name: str, network: str, meta: list[tuple[str, str]], checked: str, stale: bool) -> str:
    net = network.lower()
    cls = net if net in {"visa", "mastercard", "amex", "discover"} else "visa"
    m = "".join(f"<span><b>{escape(v)}</b> {escape(k)}</span>" for k, v in meta)
    return (
        f'<div class="cr-cc {cls}"><div class="net">{escape(network.upper())}</div>'
        f'<div class="nm">{escape(name)}</div><div class="meta">{m}</div>'
        f'<span class="chk{" stale" if stale else ""}">{escape(checked)}</span></div>'
    )


def offer_list(rows: list[tuple[str, str, str, str | None, bool]]) -> str:
    """rows: (title, detail, status in {used, hold, ignored}, source url, is_limited_time_offer)."""
    out = []
    for title, detail, status, url, offer in rows:
        tag = '<span class="cr-tag">OFFER</span>' if offer else ""
        src = f" · {link(url)}" if link(url) else ""
        out.append(
            f'<div class="cr-offer {escape(status)}"><span class="dot"></span><div>'
            f'<div class="t">{escape(title)}{tag}</div><div class="d">{escape(detail)}{src}</div></div></div>'
        )
    return f'<div class="cr-offers">{"".join(out)}</div>'


def checklist(steps: list[tuple[str, bool]]) -> str:
    return "".join(
        f'<div class="cr-step{" done" if done else ""}"><span class="ic">{"✓" if done else i}</span>'
        f'<span class="tx">{escape(text)}</span></div>'
        for i, (text, done) in enumerate(steps, start=1)
    )
