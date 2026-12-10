"""Price providers: one interface, several sources.

A provider returns `PriceObservation` rows with provenance. The planner never sees raw HTML,
API payloads or receipt text — only these validated rows (AGENTS.md → trust boundary).
"""

from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cartroute.domain.models import PriceObservation, PriceSource, Product, Store, _as_utc

log = logging.getLogger(__name__)


class PriceProvider(Protocol):
    name: str

    def get_prices(self, products: Iterable[Product], stores: Iterable[Store]) -> list[PriceObservation]:
        """Return observations for any of `products` at any of `stores` this provider can price."""
        ...


# ---------------------------------------------------------------------------
# Snapshot: frozen, dated rows on disk (the replay/eval source of truth)
# ---------------------------------------------------------------------------


@dataclass
class SnapshotProvider:
    rows: tuple[PriceObservation, ...]
    name: str = "snapshot"

    def get_prices(self, products: Iterable[Product], stores: Iterable[Store]) -> list[PriceObservation]:
        pids = {p.product_id for p in products}
        sids = {s.store_id for s in stores}
        return [r for r in self.rows if r.product_id in pids and r.store_id in sids]


# ---------------------------------------------------------------------------
# Receipts: prices actually paid (ground truth for in-store prices, e.g. Costco warehouse)
# ---------------------------------------------------------------------------


class ReceiptLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    raw_text: str
    product_id: str | None = None  # None = not matched to the catalog (yet)
    packs: int = Field(default=1, ge=1)
    pack_qty: int = Field(default=1, ge=1)
    line_total: float = Field(gt=0, description="Amount paid for this line before card rewards, USD")


class ExtractedReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt_id: str
    store_id: str
    purchased_at: datetime
    source: str = Field(min_length=1, description="e.g. 'paper photo IMG_1234', 'costco app screenshot'")
    labelled_by: str | None = None  # set for hand-labelled gold receipts
    lines: tuple[ReceiptLine, ...]

    _utc = field_validator("purchased_at")(_as_utc)


def load_receipts(directory: Path) -> list[ExtractedReceipt]:
    out: list[ExtractedReceipt] = []
    seen: set[str] = set()
    for f in sorted(directory.glob("*.json")):
        try:
            r = ExtractedReceipt(**json.loads(f.read_text()))
        except (ValueError, TypeError) as e:
            raise ValueError(f"{f}: {e}") from e
        if r.receipt_id in seen:
            raise ValueError(f"{f}: duplicate receipt_id {r.receipt_id}")
        seen.add(r.receipt_id)
        out.append(r)
    return out


@dataclass
class ReceiptPriceProvider:
    receipts: list[ExtractedReceipt]
    name: str = "receipts"

    def observations(self) -> list[PriceObservation]:
        out = []
        for r in self.receipts:
            for n, line in enumerate(r.lines, start=1):
                if line.product_id is None:
                    continue
                out.append(
                    PriceObservation(
                        product_id=line.product_id,
                        store_id=r.store_id,
                        pack_qty=line.pack_qty,
                        price=line.line_total / line.packs,  # unrounded: 3 packs for $5 is $1.666…
                        source=PriceSource.RECEIPT,
                        source_ref=f"{r.receipt_id}#L{n}",
                        captured_at=r.purchased_at,
                    )
                )
        return out

    def get_prices(self, products: Iterable[Product], stores: Iterable[Store]) -> list[PriceObservation]:
        pids = {p.product_id for p in products}
        sids = {s.store_id for s in stores}
        return [o for o in self.observations() if o.product_id in pids and o.store_id in sids]


# ---------------------------------------------------------------------------
# Kroger Public API (QFC, Fred Meyer). Endpoints per https://developer.kroger.com docs.
# NOTE: exercised with mocked responses only until a real client id/secret is configured.
# ---------------------------------------------------------------------------

KROGER_BASE = "https://api.kroger.com/v1"


class KrogerError(RuntimeError):
    pass


@dataclass
class KrogerClient:
    """Minimal client for the Kroger Public API (client-credentials flow, `product.compact` scope).

    Use as a context manager (or call `close()`) to release the HTTP connection pool.
    """

    client_id: str
    client_secret: str = field(repr=False)
    base_url: str = KROGER_BASE
    max_retries: int = 3
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=15.0), repr=False)
    _token: str | None = field(default=None, repr=False)
    _token_expiry: float = 0.0

    def __enter__(self) -> KrogerClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.http.close()

    def _auth_header(self) -> dict[str, str]:
        if not self._token or time.time() >= self._token_expiry - 60:
            basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
            resp = self.http.post(
                f"{self.base_url}/connect/oauth2/token",
                headers={
                    "Authorization": f"Basic {basic}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={"grant_type": "client_credentials", "scope": "product.compact"},
            )
            if resp.status_code != 200:
                raise KrogerError(f"token request failed: HTTP {resp.status_code}")
            try:
                body = resp.json()
                self._token = str(body["access_token"])
            except (ValueError, KeyError, TypeError) as e:
                raise KrogerError("token response missing access_token") from e
            self._token_expiry = time.time() + float(body.get("expires_in", 1800))
        return {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}

    def _get(self, path: str, params: dict[str, Any], allow_404: bool = False) -> dict[str, Any] | None:
        """GET with retry/backoff on 429 and 5xx (honours Retry-After). 404 → None when allowed."""
        for attempt in range(self.max_retries + 1):
            resp = self.http.get(f"{self.base_url}{path}", params=params, headers=self._auth_header())
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError as e:
                    raise KrogerError(f"GET {path}: invalid JSON") from e
            if resp.status_code == 404 and allow_404:
                return None
            if resp.status_code == 401 and attempt == 0:
                self._token = None  # token revoked/expired early: refresh once
                continue
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < self.max_retries:
                retry_after = resp.headers.get("Retry-After", "")
                time.sleep(float(retry_after) if retry_after.isdigit() else 2.0**attempt)
                continue
            raise KrogerError(f"GET {path} failed: HTTP {resp.status_code}")
        raise KrogerError(f"GET {path} failed after {self.max_retries} retries")

    def locations_near_zip(
        self, zip_code: str, radius_miles: int = 10, chain: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "filter.zipCode.near": zip_code,
            "filter.radiusInMiles": radius_miles,
            "filter.limit": limit,
        }
        if chain:
            params["filter.chain"] = chain
        return (self._get("/locations", params) or {}).get("data", [])

    def locations_near_point(
        self, lat: float, lon: float, radius_miles: int = 10, chain: str | None = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Kroger-family stores nearest a point first (`filter.latLong.near`)."""
        params: dict[str, Any] = {
            "filter.latLong.near": f"{lat:.5f},{lon:.5f}",
            "filter.radiusInMiles": radius_miles,
            "filter.limit": limit,
        }
        if chain:
            params["filter.chain"] = chain
        return (self._get("/locations", params) or {}).get("data", [])

    def product_at_location(self, kroger_product_id: str, location_id: str) -> dict[str, Any] | None:
        body = self._get(f"/products/{kroger_product_id}", {"filter.locationId": location_id}, allow_404=True)
        return (body or {}).get("data") or None

    def search_products(self, term: str, location_id: str, limit: int = 10) -> list[dict[str, Any]]:
        body = self._get(
            "/products", {"filter.term": term, "filter.locationId": location_id, "filter.limit": limit}
        )
        return (body or {}).get("data", [])


def kroger_store_from_location(loc: dict[str, Any], chain_id: str) -> Store:
    addr = loc.get("address", {})
    geo = loc.get("geolocation", {})
    return Store(
        store_id=f"kroger-{loc['locationId']}",
        chain_id=chain_id,
        name=loc.get("name", loc["locationId"]),
        lat=float(geo["latitude"]),
        lon=float(geo["longitude"]),
        address=", ".join(
            x
            for x in [addr.get("addressLine1"), addr.get("city"), addr.get("state"), addr.get("zipCode")]
            if x
        ),
        source="kroger:locations",
        external_ids={"kroger": str(loc["locationId"])},
    )


@dataclass
class KrogerProvider:
    client: KrogerClient
    name: str = "kroger_api"

    def get_prices(self, products: Iterable[Product], stores: Iterable[Store]) -> list[PriceObservation]:
        now = datetime.now(UTC)
        out: list[PriceObservation] = []
        kroger_stores = [s for s in stores if s.external_id("kroger")]
        for prod in products:
            kid = prod.external_id("kroger")
            if not kid:
                continue
            for store in kroger_stores:
                loc = store.external_id("kroger") or ""
                try:
                    data = self.client.product_at_location(kid, loc)
                except KrogerError as e:  # one failure must not discard every other price
                    log.warning("kroger price for %s at %s failed: %s", kid, loc, e)
                    continue
                obs = _kroger_observation(data, prod.product_id, store.store_id, now, f"products/{kid}@{loc}")
                if obs is not None:
                    out.append(obs)
        return out


def _kroger_observation(
    data: dict[str, Any] | None, product_id: str, store_id: str, now: datetime, ref: str
) -> PriceObservation | None:
    """Convert a Kroger product payload into an observation. Returns None when no price is offered there."""
    if not data:
        return None
    for item in data.get("items", []):
        if str(item.get("soldBy", "")).lower() == "weight":
            continue  # per-lb pricing does not fit a per-pack observation yet
        price = item.get("price") or {}
        regular = price.get("regular")
        if not regular or float(regular) <= 0:
            continue
        promo = price.get("promo")
        promo_val = float(promo) if promo and 0 < float(promo) < float(regular) else None
        return PriceObservation(
            product_id=product_id,
            store_id=store_id,
            price=float(regular),
            promo_price=promo_val,
            source=PriceSource.KROGER_API,
            source_ref=ref,
            captured_at=now,
        )
    return None
