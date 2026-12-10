"""LLM gateway: the only path from CartRoute's containers to the model provider in deploy mode
(guardrails, permissions, rate limits).

OpenAI-compatible endpoints (/v1/chat/completions, /v1/responses, /v1/audio/transcriptions). Per request:
1. caller identified by its virtual key (app, scheduler); the real provider key lives only here;
2. model must be on the pinned allow-list (no silent upgrades; evals stay valid);
3. no streaming (usage could not be metered);
4. rate limit per caller + user tag; daily spend budgets, global and per user, from metered usage;
5. guardrail: a request whose text holds a payment-card number is refused before it leaves;
6. forwarded with one retry on 429 / 5xx / connection errors;
7. usage row (caller, user tag, model, tokens, web-search calls, cost, status, latency) — never prompt text.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from cartroute.gateways.identity import ANONYMOUS, USER_HEADER
from cartroute.gateways.policy import Caller, RateLimiter, find_card_number, identify
from cartroute.monitoring import price_for

UPSTREAM = "https://api.openai.com"
ENDPOINTS = ("/v1/chat/completions", "/v1/responses", "/v1/audio/transcriptions")
WEB_SEARCH_USD_PER_CALL = 0.01  # OpenAI web search: $10.00 / 1k calls (pricing page, checked 2026-12-08)


RESERVE_USD = 0.05  # provisional charge per in-flight request (a web-search response is ~$0.01–0.06)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


@dataclass
class LlmPolicy:
    callers: list[Caller]
    models: frozenset[str]
    prices: dict[str, dict[str, float]] = field(default_factory=dict)
    per_user_per_minute: int = 30
    daily_budget_usd: float = 10.0
    per_user_daily_budget_usd: float = 2.0
    upstream: str = UPSTREAM
    upstream_key: str = field(default="", repr=False)
    timeout_s: float = 180.0


class UsageLedger:
    """SQLite ledger of every forwarded request (metadata only), used for budgets and reporting."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS usage (ts TEXT, day TEXT, caller TEXT, user TEXT, model TEXT,"
                " endpoint TEXT, status INTEGER, input_tokens INTEGER, cached_tokens INTEGER,"
                " output_tokens INTEGER, web_searches INTEGER, cost_usd REAL, cost_estimated INTEGER,"
                " latency_ms INTEGER, decision TEXT)"
            )
            self._db.commit()

    def record(self, **row: Any) -> None:
        now = datetime.now(UTC)
        row = {"ts": now.isoformat(timespec="seconds"), "day": now.date().isoformat(), **row}
        cols = ",".join(row)
        with self._lock:
            self._db.execute(
                f"INSERT INTO usage ({cols}) VALUES ({','.join('?' * len(row))})", list(row.values())
            )
            self._db.commit()

    def spent_today(self, user: str | None = None) -> float:
        day = datetime.now(UTC).date().isoformat()
        sql, args = "SELECT COALESCE(SUM(cost_usd), 0) FROM usage WHERE day = ?", [day]
        if user is not None:
            sql, args = sql + " AND user = ?", [day, user]
        with self._lock:
            return float(self._db.execute(sql, args).fetchone()[0])

    def rows(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._db.execute("SELECT * FROM usage ORDER BY ts DESC LIMIT ?", (limit,))
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def meter(
    body: dict[str, Any], model: str, prices: dict[str, dict[str, float]], endpoint: str = ""
) -> dict[str, Any]:
    """Tokens, web-search calls and cost of one response (chat completions, Responses API or transcription).

    Audio input tokens are charged at the model's `audio_input` rate (else `input`); duration-billed
    transcription (`usage.type == "duration"`) at `per_minute`. Anything that can't be priced exactly is
    charged at the most expensive known rate, or the reservation for a transcription without usage, and
    flagged as an estimate, so a budget can never be bypassed by an unpriced model or a missing usage
    block."""
    u = body.get("usage") or {}
    price = price_for(model, prices)
    estimated = price is None
    if price is None:
        price = (
            max(prices.values(), key=lambda p: p.get("output", 0)) if prices else {"input": 0, "output": 0}
        )
    if u.get("type") == "duration" or (not u and endpoint.endswith("/audio/transcriptions")):
        if not u:  # no usage block: charge what was reserved for it
            cost, estimated = RESERVE_USD, True
        else:
            per_minute = price.get("per_minute")
            if per_minute is None:  # not priced by duration: the dearest per-minute rate we know
                per_minute = max(
                    (p["per_minute"] for p in prices.values() if "per_minute" in p), default=0.006
                )
                estimated = True
            cost = float(u.get("seconds", 0) or 0) / 60 * per_minute
        return {
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "web_searches": 0,
            "cost_usd": round(cost, 6),
            "cost_estimated": int(estimated),
        }
    tin = int(u.get("input_tokens", u.get("prompt_tokens", 0)) or 0)
    tout = int(u.get("output_tokens", u.get("completion_tokens", 0)) or 0)
    details = (
        u.get("input_tokens_details") or u.get("input_token_details") or u.get("prompt_tokens_details") or {}
    )
    cached = int(details.get("cached_tokens", 0) or 0)
    audio = int(details.get("audio_tokens", 0) or 0)
    searches = sum(1 for item in body.get("output", []) or [] if item.get("type") == "web_search_call")
    cost = (
        (tin - cached - audio) * price.get("input", 0)
        + audio * price.get("audio_input", price.get("input", 0))
        + cached * price.get("cached_input", price.get("input", 0))
        + tout * price.get("output", 0)
    ) / 1e6 + searches * WEB_SEARCH_USD_PER_CALL
    return {
        "input_tokens": tin,
        "cached_tokens": cached,
        "output_tokens": tout,
        "web_searches": searches,
        "cost_usd": round(cost, 6),
        "cost_estimated": int(estimated),
    }


class LlmGateway:
    def __init__(
        self, policy: LlmPolicy, ledger: UsageLedger, transport: httpx.AsyncBaseTransport | None = None
    ):
        self.policy, self.ledger = policy, ledger
        self.limiter = RateLimiter(policy.per_user_per_minute)
        # Budgets are checked before forwarding but charged after the reply: reserve a provisional amount per
        # in-flight request, so a burst of parallel calls (the market fan-out) can't all pass the same check.
        self._reserved: dict[str, float] = {}
        self._budget_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            base_url=policy.upstream, timeout=policy.timeout_s, transport=transport
        )

    async def handle(self, request: Request) -> Response:
        t0 = time.perf_counter()
        endpoint = request.url.path
        caller = identify(self.policy.callers, request.headers.get("authorization"))
        user = (request.headers.get(USER_HEADER) or ANONYMOUS)[:32]

        def refuse(status: int, code: str, message: str, model: str = "") -> JSONResponse:
            self.ledger.record(
                caller=caller.name if caller else None,
                user=user,
                model=model,
                endpoint=endpoint,
                status=status,
                latency_ms=round((time.perf_counter() - t0) * 1000),
                decision=code,
            )
            return JSONResponse(
                {"error": {"message": message, "type": "gateway", "code": code}}, status_code=status
            )

        if caller is None:
            return refuse(401, "unauthorized", "unknown or missing gateway key")
        raw = await request.body()
        content_type = request.headers.get("content-type", "")
        if content_type.startswith("multipart/form-data"):
            form = await request.form()
            names = [k for k, _ in form.multi_items()]
            if len(names) != len(set(names)):  # what we check must be what the provider reads
                return refuse(400, "bad_request", "form repeats a field")
            fmt = str(form.get("response_format") or "json")
            if fmt not in ("json", "verbose_json"):
                return refuse(400, "not_supported", f"response_format {fmt!r} carries no usage to meter")
            payload: dict[str, Any] = {
                "model": str(form.get("model") or ""),
                "prompt": str(form.get("prompt") or ""),
                "stream": str(form.get("stream") or "").lower() in ("true", "1"),
            }
        else:
            try:
                payload = json.loads(raw or b"{}", object_pairs_hook=_no_duplicate_keys)
            except ValueError:  # includes duplicate keys: what we check must be what the provider reads
                return refuse(400, "bad_request", "body is not JSON (or repeats a key)")
            if not isinstance(payload, dict):
                return refuse(400, "bad_request", "body must be a JSON object")
        model = str(payload.get("model") or "")
        if model not in self.policy.models:
            return refuse(403, "model_not_allowed", f"model {model!r} is not on the pinned allow-list", model)
        if payload.get("stream"):
            return refuse(
                400, "stream_not_supported", "streaming is disabled at the gateway (usage metering)", model
            )
        if payload.get("background") or int(payload.get("n") or 1) > 1:
            return refuse(400, "not_supported", "background or multi-choice requests can't be metered", model)
        if not self.limiter.allow(f"{caller.name}:{user}"):
            return refuse(429, "rate_limited", "per-user rate limit reached; retry in a minute", model)
        if find_card_number(payload):
            return refuse(400, "blocked_card_number", "request text contains a payment card number", model)
        async with self._budget_lock:  # check and reserve together ("anonymous" is a budgeted user too)
            pending_all = sum(self._reserved.values())
            if self.ledger.spent_today() + pending_all + RESERVE_USD > self.policy.daily_budget_usd:
                return refuse(429, "budget_exceeded", "daily LLM budget for the service is used up", model)
            mine = self.ledger.spent_today(user) + self._reserved.get(user, 0.0)
            if mine + RESERVE_USD > self.policy.per_user_daily_budget_usd:
                return refuse(
                    429,
                    "user_budget_exceeded",
                    "your daily usage limit is reached; try again tomorrow",
                    model,
                )
            self._reserved[user] = self._reserved.get(user, 0.0) + RESERVE_USD
        try:
            return await self._forward(request, caller, user, model, endpoint, raw, content_type, t0, refuse)
        finally:
            async with self._budget_lock:
                self._reserved[user] = max(0.0, self._reserved.get(user, 0.0) - RESERVE_USD)

    async def _forward(
        self,
        request: Request,
        caller: Any,
        user: str,
        model: str,
        endpoint: str,
        raw: bytes,
        content_type: str,
        t0: float,
        refuse: Any,
    ) -> Response:

        headers = {"Authorization": f"Bearer {self.policy.upstream_key}", "Content-Type": content_type}
        resp: httpx.Response | None = None
        for attempt in range(2):
            try:
                resp = await self._http.post(endpoint, content=raw, headers=headers)
            except httpx.ConnectError:
                resp = None  # never reached the provider: safe to retry
            except httpx.HTTPError:
                # e.g. a read timeout: the provider may still bill it, so don't send it twice
                return refuse(504, "upstream_timeout", "model provider did not answer in time", model)
            if resp is not None and resp.status_code != 429 and resp.status_code < 500:
                break
            if attempt == 0:
                await asyncio.sleep(1.0)
        if resp is None:
            return refuse(502, "upstream_unreachable", "model provider unreachable", model)
        usage: dict[str, Any] = {}
        if resp.status_code == 200 and resp.headers.get("content-type", "").startswith("application/json"):
            try:
                usage = meter(resp.json(), model, self.policy.prices, endpoint)
            except ValueError:
                usage = {}
        self.ledger.record(
            caller=caller.name,
            user=user,
            model=model,
            endpoint=endpoint,
            status=resp.status_code,
            latency_ms=round((time.perf_counter() - t0) * 1000),
            decision="forwarded",
            **usage,
        )
        return Response(
            resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )

    async def healthz(self, _: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "service": "cartroute-llm-gateway",
                "models": sorted(self.policy.models),
                "spent_today_usd": round(self.ledger.spent_today(), 4),
                "daily_budget_usd": self.policy.daily_budget_usd,
            }
        )

    def app(self) -> Starlette:
        routes = [Route(p, self.handle, methods=["POST"]) for p in ENDPOINTS]
        return Starlette(routes=[Route("/healthz", self.healthz), *routes])


def pinned_models(settings: Any) -> frozenset[str]:
    """Exactly the model ids the app is configured with: the allow-list moves only when config moves."""
    return frozenset(
        m
        for m in (
            settings.model_router,
            settings.model_extractor,
            settings.model_planner,
            settings.model_judge,
            settings.model_research,
            settings.model_transcribe,
        )
        if m
    )


def policy_from_env(env: dict[str, str] | None = None) -> LlmPolicy:
    from cartroute.config import load_settings
    from cartroute.monitoring import load_prices

    env = dict(os.environ if env is None else env)
    callers = [Caller(n, env.get(f"CARTROUTE_LLM_KEY_{n.upper()}", "").strip()) for n in ("app", "scheduler")]
    return LlmPolicy(
        callers=[c for c in callers if c.token],
        models=pinned_models(load_settings()),
        prices=load_prices(),
        per_user_per_minute=int(env.get("CARTROUTE_LLM_RATE_PER_MIN", "30")),
        daily_budget_usd=float(env.get("CARTROUTE_LLM_DAILY_BUDGET_USD", "10")),
        per_user_daily_budget_usd=float(env.get("CARTROUTE_LLM_USER_DAILY_BUDGET_USD", "2")),
        upstream=env.get("CARTROUTE_LLM_UPSTREAM", UPSTREAM),
        upstream_key=env.get("OPENAI_API_KEY", ""),
    )


def serve(host: str = "0.0.0.0", port: int = 8820) -> None:  # pragma: no cover - process entry point
    import uvicorn

    policy = policy_from_env()
    if not policy.callers:
        raise SystemExit("set CARTROUTE_LLM_KEY_APP (and/or _SCHEDULER)")
    if not policy.upstream_key:
        raise SystemExit("OPENAI_API_KEY is required in the LLM gateway (and only there)")
    state = Path(os.environ.get("CARTROUTE_STATE_DIR", ".cartroute"))
    gateway = LlmGateway(policy, UsageLedger(state / "llm_gateway.sqlite"))
    uvicorn.run(gateway.app(), host=host, port=port, log_level="info")
