"""Purchase history and learned preferences.

* History (one row per receipt line) lives in a plain SQLite table: a time series needing range queries.
* Preferences live in the LangGraph `Store` under tuple namespaces ``("user", uid, "prefs")``, keyed by item.
  Each record carries ``source``, ``updated_at`` and ``confidence`` (PLAN P3 write policy):
    - explicit statements ("I only buy organic milk") are written immediately; the latest explicit one wins;
    - inferred preferences need 3+ purchases of the item and never overwrite an explicit one.
* Receipt prices are offered back to the live market as dated observations.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from langgraph.store.base import BaseStore

from cartroute.agents.receipts import ParsedReceipt
from cartroute.data.world import normalize, singular

MIN_PURCHASES_FOR_INFERENCE = 3


def prefs_ns(user_id: str) -> tuple[str, ...]:
    return ("user", user_id, "prefs")


class PurchaseHistory:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS receipts_v2 (
                    receipt_id TEXT NOT NULL, user_id TEXT NOT NULL, store_name TEXT, chain_id TEXT,
                    purchased_at TEXT, total REAL, reconciled INTEGER, added_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, receipt_id)
                );
                CREATE TABLE IF NOT EXISTS purchases (
                    receipt_id TEXT NOT NULL, user_id TEXT NOT NULL, chain_id TEXT, store_name TEXT,
                    purchased_at TEXT, item TEXT, product TEXT, raw_text TEXT, quantity REAL,
                    by_weight INTEGER,
                    line_total REAL
                );
                CREATE INDEX IF NOT EXISTS purchases_by_user_item ON purchases (user_id, item, purchased_at);
                """
            )
            # v1 keyed receipts globally, so a second user couldn't add the same receipt: migrate, keep data.
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipts'").fetchone():
                c.execute("INSERT OR IGNORE INTO receipts_v2 SELECT * FROM receipts")
                c.execute("DROP TABLE receipts")

    def add(self, user_id: str, receipt_id: str, r: ParsedReceipt) -> int:
        when = (r.purchased_at or datetime.now(UTC)).isoformat()
        with sqlite3.connect(self.path) as c:
            if c.execute(
                "SELECT 1 FROM receipts_v2 WHERE user_id = ? AND receipt_id = ?", (user_id, receipt_id)
            ).fetchone():
                return 0  # the same receipt uploaded twice by this user
            c.execute(
                "INSERT INTO receipts_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    receipt_id,
                    user_id,
                    r.store_name,
                    r.chain_id,
                    when,
                    r.total,
                    None if r.reconciled is None else int(r.reconciled),
                    datetime.now(UTC).isoformat(),
                ),
            )
            c.executemany(
                "INSERT INTO purchases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        receipt_id,
                        user_id,
                        r.chain_id,
                        r.store_name,
                        when,
                        ln.item,
                        ln.product,
                        ln.raw_text,
                        ln.quantity,
                        int(ln.by_weight),
                        ln.line_total,
                    )
                    for ln in r.lines
                ],
            )
        return len(r.lines)

    def receipts(self, user_id: str) -> list[dict[str, Any]]:
        with sqlite3.connect(self.path) as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT * FROM receipts_v2 WHERE user_id = ? ORDER BY purchased_at DESC", (user_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def purchases(self, user_id: str, item: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM purchases WHERE user_id = ?"
        args: list[Any] = [user_id]
        if item is not None:
            q += " AND item = ?"
            args.append(normalize(item))
        with sqlite3.connect(self.path) as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(q + " ORDER BY purchased_at", args).fetchall()]

    def recent_prices(
        self, user_id: str, items: Sequence[str], max_age_days: int = 60
    ) -> list[dict[str, Any]]:
        """Latest paid unit price per (item, chain) within `max_age_days`, for the live market."""
        since = (datetime.now(UTC) - timedelta(days=max_age_days)).isoformat()
        wanted = {normalize(i): i for i in items}
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for p in self.purchases(user_id):
            item = wanted.get(normalize(p["item"] or ""))
            if item is None or not p["chain_id"] or p["purchased_at"] < since or not p["quantity"]:
                continue
            unit = round(p["line_total"] / p["quantity"], 2)
            out[(item, p["chain_id"])] = {
                "item": item,
                "chain_id": p["chain_id"],
                "product_name": p["product"] or p["raw_text"],
                "price": unit,
                "per": "lb" if p["by_weight"] else "each",
                "purchased_at": p["purchased_at"],
                "receipt_id": p["receipt_id"],
                "store_name": p["store_name"],
            }
        return list(out.values())


# --- preferences (LangGraph Store) ----------------------------------------------------------------------


def remember_explicit(store: BaseStore, user_id: str, item: str, preference: str, source: str) -> None:
    store.put(
        prefs_ns(user_id),
        normalize(item),
        {
            "item": item,
            "preference": preference,
            "kind": "explicit",
            "source": source,
            "updated_at": datetime.now(UTC).isoformat(),
            "confidence": 1.0,
        },
    )


def readable(line: str) -> str:
    """'E 1659031 KS ORG A2 4C 17.69 N' → 'KS ORG A2 4C': drop item codes, flags and trailing prices."""
    words = [w for w in line.split() if not re.fullmatch(r"\d{4,}|\$?\d+\.\d{2}|[A-Z]", w)]
    return " ".join(words) or line


def infer_preferences(store: BaseStore, history: PurchaseHistory, user_id: str) -> list[dict[str, Any]]:
    """Items bought 3+ times → usual product and store. Never overwrites an explicit preference."""
    by_item: dict[str, list[dict[str, Any]]] = {}
    for p in history.purchases(user_id):
        if p["item"]:
            by_item.setdefault(p["item"], []).append(p)
    written = []
    for item, rows in by_item.items():
        if len(rows) < MIN_PURCHASES_FOR_INFERENCE:
            continue
        existing = store.get(prefs_ns(user_id), normalize(item))
        if existing is not None and existing.value.get("kind") == "explicit":
            continue
        product, n = Counter(readable(r["product"] or r["raw_text"]) for r in rows).most_common(1)[0]
        chain, _ = (
            Counter(r["chain_id"] for r in rows if r["chain_id"]).most_common(1)[0]
            if any(r["chain_id"] for r in rows)
            else (None, 0)
        )
        record = {
            "item": item,
            "preference": product,
            "usual_chain": chain,
            "kind": "inferred",
            "source": f"{len(rows)} purchases on receipts",
            "updated_at": datetime.now(UTC).isoformat(),
            "confidence": round(n / len(rows), 2),
        }
        store.put(prefs_ns(user_id), normalize(item), record)
        written.append(record)
    return written


def preferences(store: BaseStore, user_id: str) -> dict[str, dict[str, Any]]:
    return {i.key: i.value for i in store.search(prefs_ns(user_id), limit=500)}


def _key_words(text: str) -> tuple[str, ...]:
    return tuple(singular(w) for w in normalize(text).split())


def hints_for(store: BaseStore, user_id: str, items: Sequence[str]) -> dict[str, dict[str, str]]:
    """Item → {"preference", "kind"} for the price agents, e.g. 'a2 milk' → Kirkland Organic A2, inferred.

    `kind` matters downstream: only an explicit preference may filter products; an inferred one only ranks.
    A preference applies to a list item when
      * it is for the same item (ignoring plurals: "tomatoes" ↔ "tomato"), or
      * every word of the preference's item is in the list item AND both end in the same word, so a learned
        "a2 milk" covers a list's "organic a2 milk".
    Never the other way round: "milk" must not take an "almond milk" preference. The same-last-word rule keeps
    a learned "rice" off "rice flour" (a different product). Trade-off: a learned "milk" does apply to "almond
    milk"; we accept that, as the list item is the more specific of the two.
    """
    prefs = {_key_words(k): v for k, v in preferences(store, user_id).items()}
    out: dict[str, dict[str, str]] = {}
    for i in items:
        words = _key_words(i)
        if not words:
            continue
        pick = prefs.get(words)
        if pick is None:
            hits = [
                (len(k), v.get("confidence", 0), v)
                for k, v in prefs.items()
                if k and set(k) <= set(words) and k[-1] == words[-1]
            ]
            if hits:
                # A preference for a broader item ("milk") only ranks results for a narrower one ("almond
                # milk"); it never filters them out, even if it was stated explicitly.
                pick = {**max(hits, key=lambda h: (h[0], h[1]))[2], "kind": "inferred"}
        if pick is not None:
            out[i] = {"preference": pick["preference"], "kind": pick.get("kind", "inferred")}
    return out
