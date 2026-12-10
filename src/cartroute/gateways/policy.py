"""Policy building blocks shared by both gateways: caller tokens, per-key rate limits, the card-number
guardrail and an append-only audit log."""

from __future__ import annotations

import hmac
import json
import re
import threading
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# 15-16 digit runs (spaces/dashes allowed) that pass the Luhn check and start like a payment card. Narrower
# than security.CARD_RE on purpose: the gateway BLOCKS, so UPC-12 / EAN-13 barcodes and order numbers must
# not trip it.
_CARD_CANDIDATE = re.compile(r"(?<![\d])\d(?:[ .-]?\d){14,15}(?![\d])")
_DATA_URL = re.compile(r"^data:[\w.+/-]+;base64,")
_BASE64_BLOB = re.compile(r"^[A-Za-z0-9+/=\s]{2000,}$")
_CARD_PREFIX = re.compile(r"^(?:4|5[1-5]|2[2-7]|3[47]|6011|65)")
_SKIP_KEYS = frozenset({"file_data", "b64_json"})  # always binary; other values are checked by content


def luhn_ok(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def find_card_number(obj: Any, _depth: int = 0) -> bool:
    """True if any text field in a JSON-like object holds something that looks like a real card number.
    Binary payloads (base64 data URLs and blobs) are skipped; dict keys are checked too."""
    if _depth > 40:
        return False
    if isinstance(obj, str):
        if _DATA_URL.match(obj) or _BASE64_BLOB.match(obj):
            return False
        for m in _CARD_CANDIDATE.finditer(obj):
            digits = re.sub(r"\D", "", m.group())
            if _CARD_PREFIX.match(digits) and luhn_ok(digits):
                return True
        return False
    if isinstance(obj, dict):
        return any(
            find_card_number(k, _depth + 1) or (k not in _SKIP_KEYS and find_card_number(v, _depth + 1))
            for k, v in obj.items()
        )
    if isinstance(obj, list | tuple):
        return any(find_card_number(v, _depth + 1) for v in obj)
    return False


@dataclass(frozen=True)
class Caller:
    name: str
    token: str


def identify(callers: Iterable[Caller], authorization: str | None) -> Caller | None:
    """The caller whose token matches `Authorization: Bearer <token>` (constant-time compare), or None."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    presented = authorization[7:].strip()
    match = None
    for c in callers:
        if c.token and hmac.compare_digest(c.token, presented):
            match = c
    return match


class RateLimiter:
    """Sliding one-minute window per key. Thread-safe; in-memory (one gateway instance per host)."""

    def __init__(self, per_minute: int, clock: Any = time.monotonic) -> None:
        self.per_minute, self.clock = per_minute, clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        if self.per_minute <= 0:
            return True
        now = self.clock()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and now - q[0] >= 60.0:
                q.popleft()
            if len(q) >= self.per_minute:
                return False
            q.append(now)
            return True


class AuditLog:
    """JSON-lines audit trail (one line per decision). Never logs arguments or prompts, only metadata."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._lock = threading.Lock()
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, **event: Any) -> None:
        if not self.path:
            return
        line = json.dumps({"ts": datetime.now(UTC).isoformat(timespec="seconds"), **event}, sort_keys=True)
        with self._lock, self.path.open("a") as f:
            f.write(line + "\n")
