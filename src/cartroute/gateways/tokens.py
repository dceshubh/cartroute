"""Short-lived, single-use tool tokens: the MCP gateway mints one per tool call (caller + user + tool + a hash
of the exact arguments + a random id + expiry), signed with a key shared only with the tool server. The tool
server refuses any call whose token is missing, for another tool, for other arguments, expired, or already
used.

So the tool server trusts the gateway's policy decision, not the caller: a container that reaches the tool
server directly, swaps the arguments the gateway approved, or replays a token, is refused.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from typing import Any

TOKEN_HEADER = "X-CartRoute-Tool-Token"
DEFAULT_TTL_S = 60


class TokenError(PermissionError):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def args_digest(args: dict[str, Any] | None) -> str:
    """Hash of the tool arguments, canonical JSON, so the token covers exactly what the gateway checked."""
    canon = json.dumps(args or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canon.encode()).hexdigest()


class ReplayGuard:
    """Token ids already accepted, kept until they expire: each token works once."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def claim(self, jti: str, exp: float, now: float) -> bool:
        with self._lock:
            for k in [k for k, e in self._seen.items() if e < now]:
                del self._seen[k]
            if jti in self._seen:
                return False
            self._seen[jti] = exp
            return True


def mint(
    key: bytes,
    caller: str,
    user: str,
    tool: str,
    args: dict[str, Any] | None = None,
    ttl_s: float = DEFAULT_TTL_S,
    now: float | None = None,
) -> str:
    if not key:
        raise TokenError("no signing key configured")
    claims = {
        "caller": caller,
        "user": user,
        "tool": tool,
        "args": args_digest(args),
        "jti": secrets.token_urlsafe(12),
        "exp": int((now or time.time()) + ttl_s),
    }
    body = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    sig = _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify(
    key: bytes,
    token: str | None,
    tool: str,
    args: dict[str, Any] | None = None,
    now: float | None = None,
    replay: ReplayGuard | None = None,
) -> dict[str, Any]:
    """Claims of a valid token for `tool` called with `args`; raises TokenError otherwise.
    With `replay`, a token is accepted only once."""
    if not key:
        raise TokenError("no signing key configured")
    if not token or token.count(".") != 1:
        raise TokenError("missing or malformed tool token")
    body, sig = token.split(".")
    expected = _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        raise TokenError("bad tool token signature")
    try:
        claims = json.loads(_unb64(body))
    except ValueError as e:
        raise TokenError("unreadable tool token") from e
    if claims.get("tool") != tool:
        raise TokenError(f"tool token is for {claims.get('tool')!r}, not {tool!r}")
    if claims.get("args") != args_digest(args):
        raise TokenError("tool token was issued for different arguments")
    now = now or time.time()
    if float(claims.get("exp", 0)) < now:
        raise TokenError("tool token expired")
    if replay is not None and not replay.claim(str(claims.get("jti", "")), float(claims["exp"]), now):
        raise TokenError("tool token already used")
    return claims
