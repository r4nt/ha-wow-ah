"""Strictly read-only Battle.net WoW EU Game Data API client with OAuth2 & rate limiting."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.security.vault import BlizzardCredentialStore

logger = logging.getLogger(__name__)

BLIZZARD_OAUTH_URL = "https://oauth.battle.net/token"


class BlizzardAPIError(RuntimeError):
    """Raised when Battle.net API returns an unrecoverable error or missing credentials."""


class BlizzardNotFoundError(BlizzardAPIError):
    """Raised when Battle.net returns HTTP 404 for a non-existent static resource."""


@dataclass(frozen=True)
class ConditionalFetchResult:
    not_modified: bool
    last_modified: datetime | None
    last_modified_raw: str | None
    payload: dict[str, Any] | None


def parse_http_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except Exception:
        return None


class RollingRateLimiter:
    """Exact rolling-window async rate limiter enforcing Blizzard's per-sec & per-hour caps.

    Defaults keep total traffic strictly below 80 req/sec (Blizzard cap: 100/sec) and
    29,500 req/hour (Blizzard cap: 36,000/hr). Background tasks (e.g. continuous item
    hydration) additionally yield once hourly usage passes `background_hourly_cap` (27,000/hr)
    and pace themselves to `background_per_sec` (7.5 req/sec) so foreground AH polls never stall.
    """

    def __init__(
        self,
        *,
        max_per_second: int = 80,
        max_per_hour: int = 29_500,
        background_hourly_cap: int = 27_000,
        background_per_second: float = 7.5,
    ) -> None:
        self._max_per_second = max(1, max_per_second)
        self._max_per_hour = max(10, max_per_hour)
        self._bg_hourly_cap = max(1, min(background_hourly_cap, self._max_per_hour))
        self._bg_min_interval = 1.0 / max(0.5, background_per_second)
        self._lock = asyncio.Lock()
        self._timestamps_1h: deque[float] = deque()
        self._timestamps_1s: deque[float] = deque()
        self._last_bg_ts: float = 0.0

    def _prune(self, now: float) -> None:
        cutoff_1h = now - 3600.0
        while self._timestamps_1h and self._timestamps_1h[0] <= cutoff_1h:
            self._timestamps_1h.popleft()
        cutoff_1s = now - 1.0
        while self._timestamps_1s and self._timestamps_1s[0] <= cutoff_1s:
            self._timestamps_1s.popleft()

    def stats(self) -> dict[str, int]:
        now = time.monotonic()
        self._prune(now)
        return {
            "requests_last_hour": len(self._timestamps_1h),
            "requests_last_second": len(self._timestamps_1s),
            "hourly_limit": self._max_per_hour,
            "per_second_limit": self._max_per_second,
        }

    async def acquire(self, *, background: bool = False) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                self._prune(now)

                wait_sec = 0.0
                hourly_limit = self._bg_hourly_cap if background else self._max_per_hour
                if len(self._timestamps_1h) >= hourly_limit:
                    wait_sec = max(wait_sec, (self._timestamps_1h[0] + 3600.0) - now + 0.05)

                if len(self._timestamps_1s) >= self._max_per_second:
                    wait_sec = max(wait_sec, (self._timestamps_1s[0] + 1.0) - now + 0.02)

                if background and self._last_bg_ts > 0.0:
                    bg_wait = (self._last_bg_ts + self._bg_min_interval) - now
                    if bg_wait > wait_sec:
                        wait_sec = bg_wait

                if wait_sec <= 0.0:
                    self._timestamps_1h.append(now)
                    self._timestamps_1s.append(now)
                    if background:
                        self._last_bg_ts = now
                    return

            await asyncio.sleep(min(wait_sec, 5.0))


class BlizzardClient:
    """Async read-only client for Retail WoW EU Game Data API."""

    def __init__(
        self,
        credential_store: BlizzardCredentialStore,
        *,
        region: str = "eu",
        locale: str = "en_GB",
        max_concurrency: int = 6,
        timeout_sec: float = 45.0,
        rate_limiter: RollingRateLimiter | None = None,
    ) -> None:
        self._creds = credential_store
        self._region = region.lower()
        self._locale = locale
        self._base_url = f"https://{self._region}.api.blizzard.com"
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._rate = rate_limiter or RollingRateLimiter()
        self._token_lock = asyncio.Lock()
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0
        self._timeout = timeout_sec
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=15.0),
                follow_redirects=False,
                headers={"Accept-Encoding": "gzip, deflate"},
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def is_configured(self) -> bool:
        return self._creds.is_configured()

    def invalidate_token(self) -> None:
        self._access_token = None
        self._token_expires_at = 0.0

    def rate_stats(self) -> dict[str, int]:
        return self._rate.stats()

    async def _ensure_token(self) -> str:
        now = time.monotonic()
        if self._access_token and now < self._token_expires_at - 60.0:
            return self._access_token

        async with self._token_lock:
            now = time.monotonic()
            if self._access_token and now < self._token_expires_at - 60.0:
                return self._access_token

            creds = self._creds.get_credentials()
            if not creds:
                raise BlizzardAPIError(
                    "Battle.net API credentials not configured (set in Ingress Setup tab)"
                )
            client_id, client_secret = creds
            client = await self._get_client()
            resp = await client.post(
                BLIZZARD_OAUTH_URL,
                data={"grant_type": "client_credentials"},
                auth=(client_id, client_secret),
            )
            if resp.status_code != 200:
                raise BlizzardAPIError(
                    f"Battle.net OAuth token request failed (HTTP {resp.status_code})"
                )
            body = resp.json()
            token = str(body.get("access_token") or "")
            expires_in = float(body.get("expires_in") or 3600)
            if not token:
                raise BlizzardAPIError("Battle.net OAuth response missing access_token")
            self._access_token = token
            self._token_expires_at = time.monotonic() + expires_in
            return token

    async def _get_json(
        self,
        path: str,
        *,
        namespace_prefix: str,
        if_modified_since: str | None = None,
        retries: int = 3,
        background: bool = False,
    ) -> ConditionalFetchResult:
        namespace = f"{namespace_prefix}-{self._region}"
        url = f"{self._base_url}{path}"
        params = {"namespace": namespace, "locale": self._locale}

        for attempt in range(retries + 1):
            token = await self._ensure_token()
            headers: dict[str, str] = {
                "Authorization": f"Bearer {token}",
                "Battlenet-Namespace": namespace,
            }
            if if_modified_since:
                headers["If-Modified-Since"] = if_modified_since

            await self._rate.acquire(background=background)
            async with self._sem:
                client = await self._get_client()
                resp = await client.get(url, params=params, headers=headers)

            if resp.status_code == 304:
                raw_lm = resp.headers.get("Last-Modified") or if_modified_since
                return ConditionalFetchResult(
                    not_modified=True,
                    last_modified=parse_http_datetime(raw_lm),
                    last_modified_raw=raw_lm,
                    payload=None,
                )

            if resp.status_code == 404:
                raise BlizzardNotFoundError(f"GET {path} returned HTTP 404")

            if resp.status_code == 401 and attempt < retries:
                self._access_token = None
                continue

            if resp.status_code in {429, 500, 502, 503, 504} and attempt < retries:
                retry_after = float(resp.headers.get("Retry-After") or (1.5 * (2**attempt)))
                await asyncio.sleep(min(retry_after, 15.0))
                continue

            if resp.status_code != 200:
                raise BlizzardAPIError(f"GET {path} failed with HTTP {resp.status_code}")

            raw_lm = resp.headers.get("Last-Modified")
            return ConditionalFetchResult(
                not_modified=False,
                last_modified=parse_http_datetime(raw_lm),
                last_modified_raw=raw_lm,
                payload=resp.json(),
            )

        raise BlizzardAPIError(f"GET {path} exhausted retries")

    async def test_connection(self) -> dict[str, Any]:
        """Verify Battle.net OAuth credentials and return connected realm count."""
        res = await self._get_json("/data/wow/connected-realm/index", namespace_prefix="dynamic")
        realms = (res.payload or {}).get("connected_realms") or []
        return {"ok": True, "region": self._region, "connected_realm_count": len(realms)}

    async def fetch_commodities(
        self, *, if_modified_since: str | None = None
    ) -> ConditionalFetchResult:
        return await self._get_json(
            "/data/wow/auctions/commodities",
            namespace_prefix="dynamic",
            if_modified_since=if_modified_since,
        )

    async def fetch_connected_realm_ids(self) -> list[int]:
        res = await self._get_json("/data/wow/connected-realm/index", namespace_prefix="dynamic")
        ids: list[int] = []
        for entry in (res.payload or {}).get("connected_realms") or []:
            href = str(entry.get("href") or "")
            tail = href.split("/connected-realm/")[-1].split("?")[0]
            if tail.isdigit():
                ids.append(int(tail))
        return sorted(set(ids))

    async def fetch_connected_realm(self, connected_realm_id: int) -> dict[str, Any]:
        res = await self._get_json(
            f"/data/wow/connected-realm/{connected_realm_id}",
            namespace_prefix="dynamic",
        )
        return res.payload or {}

    async def fetch_realm_auctions(
        self, connected_realm_id: int, *, if_modified_since: str | None = None
    ) -> ConditionalFetchResult:
        return await self._get_json(
            f"/data/wow/connected-realm/{connected_realm_id}/auctions",
            namespace_prefix="dynamic",
            if_modified_since=if_modified_since,
        )

    async def fetch_item(self, item_id: int, *, background: bool = True) -> dict[str, Any]:
        res = await self._get_json(
            f"/data/wow/item/{item_id}",
            namespace_prefix="static",
            background=background,
        )
        return res.payload or {}

    async def fetch_professions_index(self) -> list[dict[str, Any]]:
        res = await self._get_json(
            "/data/wow/profession/index", namespace_prefix="static", background=True
        )
        return list((res.payload or {}).get("professions") or [])

    async def fetch_profession(self, profession_id: int) -> dict[str, Any]:
        res = await self._get_json(
            f"/data/wow/profession/{profession_id}", namespace_prefix="static", background=True
        )
        return res.payload or {}

    async def fetch_skill_tier(self, profession_id: int, skill_tier_id: int) -> dict[str, Any]:
        res = await self._get_json(
            f"/data/wow/profession/{profession_id}/skill-tier/{skill_tier_id}",
            namespace_prefix="static",
            background=True,
        )
        return res.payload or {}

    async def fetch_recipe(self, recipe_id: int) -> dict[str, Any]:
        res = await self._get_json(
            f"/data/wow/recipe/{recipe_id}", namespace_prefix="static", background=True
        )
        return res.payload or {}
