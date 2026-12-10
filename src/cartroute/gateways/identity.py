"""Who the current agent run acts for, as a hashed id that the gateways use for per-user limits and budgets.

The raw user id never leaves the app process: gateways see only `user_tag(user_id)`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

USER_HEADER = "X-CartRoute-User"
ANONYMOUS = "anonymous"
_ACTING_USER: ContextVar[str | None] = ContextVar("cartroute_acting_user", default=None)


def user_tag(user_id: str) -> str:
    """Stable, non-reversible 16-hex tag for a user id (same id → same tag across processes)."""
    return hashlib.sha256(f"cartroute-user:{user_id}".encode()).hexdigest()[:16]


@contextmanager
def acting_for(user_id: str | None) -> Iterator[None]:
    """Mark the code inside as running for `user_id` (None = no user, e.g. a system job)."""
    token = _ACTING_USER.set(user_tag(user_id) if user_id else None)
    try:
        yield
    finally:
        _ACTING_USER.reset(token)


def set_acting_user(user_id: str | None) -> None:
    """Set the acting user for the rest of this thread's current unit of work (one Streamlit script run)."""
    _ACTING_USER.set(user_tag(user_id) if user_id else None)


def current_user_tag() -> str:
    return _ACTING_USER.get() or ANONYMOUS
