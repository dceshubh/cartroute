"""Monitoring page: run metrics, online evals, alarms and recent runs with links to their traces."""

from __future__ import annotations

import os

import streamlit as st

from cartroute.observability import tracing_destination, tracing_enabled
from cartroute.ui import theme
from cartroute.ui.state import monitor, require_profile

PART_LABELS = {
    "tokens_usd": "Model tokens (incl. search content)",
    "search_usd": "Web-search calls ($10 / 1k)",
    "judge_usd": "Sampled price judge",
    "audio_usd": "Speech-to-text",
}
HOSTING_NOTE = (
    "Not per query: data APIs (Kroger, OpenStreetMap, Nominatim) are free tiers, $0. Hosting is a fixed fee: "
    "$0 in local mode; aws mode on one Lightsail instance is $12–24/month for 2–4 GB (deploy/aws/README.md)."
)
WINDOWS = {"Last hour": 1.0, "Last 24 hours": 24.0, "Last 7 days": 168.0}


def _fmt(value: float | None, kind: str = "") -> str:
    if value is None:
        return "—"
    if kind == "pct":
        return f"{value:.0%}"
    if kind == "s":
        return f"{value:.1f} s"
    if kind == "usd":
        return f"${value:.4f}" if value < 1 else f"${value:.2f}"
    return f"{value:,}"


def page() -> None:
    require_profile()
    theme.page_header(
        "Monitoring",
        "How the agent is doing",
        "Every chat turn, list confirmation, scheduled re-plan, card research, receipt, voice clip and "
        "memory compaction is recorded with its outcome, latency, tokens and full cost; planner runs are "
        "also checked by online evals. Alarms fire on crossed thresholds.",
    )
    window = st.segmented_control("Window", list(WINDOWS), default="Last 24 hours") or "Last 24 hours"
    hours = WINDOWS[window]
    mon = monitor()
    m = mon.metrics(hours)
    firing = mon.check_alarms(hours)
    if firing:
        for a in firing:
            theme.banner(
                f"ALARM {a['name']} ({a['severity']}): {a['help']}. {a['metric']} = {a['value']} "
                f"(threshold {a['op']} {a['threshold']}).",
                "amber",
            )
    else:
        theme.banner("No alarms firing in this window.")
    theme.stats_row(
        [
            theme.stat("Runs", _fmt(m["runs"]), hint=f"{m['errors']} errors"),
            theme.stat("Error rate", _fmt(m["error_rate"], "pct"), good=(m["error_rate"] or 0) <= 0.1),
            theme.stat(
                "Latency p50 / p95", f"{_fmt(m['latency_p50_s'], 's')} / {_fmt(m['latency_p95_s'], 's')}"
            ),
            theme.stat(
                "Items priced", _fmt(m["price_coverage"], "pct"), hint="share of listed items with a price"
            ),
        ]
    )
    theme.stats_row(
        [
            theme.stat("Store scans failed", _fmt(m["brand_failure_rate"], "pct")),
            theme.stat("Tokens", _fmt(m["tokens"])),
            theme.stat(
                "AI cost, end to end",
                _fmt(m["cost_usd"], "usd"),
                hint=f"tokens + {m['search_calls']:,} web searches + judge + speech; "
                f"{_fmt(m['cost_per_run_usd'], 'usd')} per run"
                + (f"; {m['cost_unknown_runs']} runs unpriced" if m["cost_unknown_runs"] else ""),
            ),
            theme.stat("Online evals failing", _fmt(m["online_eval_fail_rate"], "pct")),
        ]
    )

    theme.section("Where the money goes")
    parts = m["cost_parts"]
    total = sum(parts.values())
    if total:
        import altair as alt

        money = st.column_config.NumberColumn(format="$%.4f")
        rows = [
            {"component": PART_LABELS[k], "cost": round(v, 4), "share": f"{v / total:.0%}"}
            for k, v in sorted(parts.items(), key=lambda kv: -kv[1])
        ]
        left, right = st.columns(2)
        with left:
            st.dataframe(
                [*rows, {"component": "Total", "cost": round(total, 4), "share": "100%"}],
                hide_index=True,
                width="stretch",
                column_config={"cost": money},
            )
        with right:
            st.dataframe(
                [
                    {
                        "run kind": k,
                        "runs": v["runs"],
                        "cost": v["cost_usd"],
                        "per run": round(v["cost_usd"] / v["runs"], 4) if v["runs"] else None,
                    }
                    for k, v in sorted(m["cost_by_kind"].items(), key=lambda kv: -kv[1]["cost_usd"])
                ],
                hide_index=True,
                width="stretch",
                column_config={"cost": money, "per run": money},
            )
        bars = (
            alt.Chart(alt.Data(values=rows))
            .mark_bar(color="#0f7a5c", cornerRadiusEnd=3)
            .encode(
                y=alt.Y("component:N", sort="-x", title=None, axis=alt.Axis(labelLimit=320)),
                x=alt.X("cost:Q", title="cost (USD)", axis=alt.Axis(format="$.2f")),
                tooltip=["component:N", alt.Tooltip("cost:Q", format="$.4f"), "share:N"],
            )
        )
        labels = bars.mark_text(align="left", dx=4, color="#5b6b63").encode(text="share:N")
        st.altair_chart((bars + labels).properties(height=170), width="stretch")
    else:
        st.caption("No cost recorded in this window yet.")
    st.caption(HOSTING_NOTE)

    theme.section("Online evals")
    if m["online_evals"]:
        st.dataframe(
            [
                {
                    "check": k,
                    "passed": v["passed"],
                    "runs": v["n"],
                    "pass rate": f"{v['passed'] / v['n']:.0%}",
                }
                for k, v in m["online_evals"].items()
            ],
            hide_index=True,
            width="stretch",
        )
        failed = [e for e in mon.evals(hours) if not e["passed"]][:20]
        if failed:
            with st.expander(f"{len(failed)} most recent failures"):
                st.dataframe(
                    [{"when": e["at"][:19], "check": e["check_name"], "detail": e["detail"]} for e in failed],
                    hide_index=True,
                    width="stretch",
                )
    else:
        st.caption("No online evals in this window yet.")

    theme.section("Recent runs")
    org = os.environ.get("LANGSMITH_ORG_URL", "https://smith.langchain.com")
    st.caption(
        f"Tracing: {tracing_destination()}" if tracing_enabled() else "Tracing is off (no LANGSMITH_API_KEY)."
    )
    runs = mon.runs(hours, limit=50)
    if runs:
        st.dataframe(
            [
                {
                    "when": r["started_at"][:19].replace("T", " "),
                    "kind": r["kind"],
                    "status": r["status"],
                    "outcome": r["outcome"],
                    "stop reason": r["stop_reason"],
                    "latency s": r["latency_s"],
                    "LLM calls": r["llm_calls"],
                    "tokens": (r["tokens_in"] or 0) + (r["tokens_out"] or 0),
                    "cost $": r["cost_usd"],
                    "web searches": r.get("search_calls") or 0,
                    "priced": f"{r['items_priced']}/{r['items']}" if r["items"] else "",
                    "stores failed": f"{r['brands_failed']}/{r['brands']}" if r["brands"] else "",
                    "trace id": r["trace_id"] or "",
                }
                for r in runs
            ],
            hide_index=True,
            width="stretch",
        )
        st.caption(
            f"Open a trace in LangSmith ({org}) by searching its trace id under agent cartroute-agent."
        )
    else:
        st.caption("No runs recorded in this window yet.")
    if m["outcomes"]:
        st.caption("Outcomes: " + ", ".join(f"{k} {v}" for k, v in sorted(m["outcomes"].items())))
