"""音源侧的限速与 HTTP 底座。

限速是硬约束，不是"最好有"：网易云反爬在 2026 年已经会按 IP 封，QQ 匿名
搜索用几次就静默返回空列表（P0 实测）。所以每个源一个令牌桶，默认 3 QPS，
并且**同一源全局共用一个桶**——多曲目并发刮削时，各自的桶会互相叠加。
"""

from __future__ import annotations

import asyncio
import time

import httpx

from .base import AuthExpired, RateLimited, SourceUnavailable

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


class TokenBucket:
    """漏桶：容量 = qps，匀速补充。单进程内有效，够了——单用户站点。"""

    def __init__(self, qps: float = 3.0) -> None:
        self.qps = max(0.1, qps)
        self.capacity = max(1.0, self.qps)
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.qps)
                self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                await asyncio.sleep((1.0 - self._tokens) / self.qps)


_BUCKETS: dict[str, TokenBucket] = {}
_CLIENTS: dict[str, httpx.AsyncClient] = {}

_client_locks: dict[str, asyncio.Lock] = {}


def bucket_for(name: str, qps: float = 3.0) -> TokenBucket:
    if name not in _BUCKETS:
        _BUCKETS[name] = TokenBucket(qps)
    return _BUCKETS[name]


def set_qps(name: str, qps: float) -> None:
    _BUCKETS[name] = TokenBucket(qps)


async def client_for(name: str, headers: dict[str, str] | None = None) -> httpx.AsyncClient:
    lock = _client_locks.setdefault(name, asyncio.Lock())
    async with lock:
        client = _CLIENTS.get(name)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                timeout=httpx.Timeout(12.0, connect=8.0),
                follow_redirects=True,
                headers={"User-Agent": UA, **(headers or {})},
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            )
            _CLIENTS[name] = client
        return client


async def close_all() -> None:
    for client in list(_CLIENTS.values()):
        if not client.is_closed:
            await client.aclose()
    _CLIENTS.clear()


async def get_json(
    source: str,
    url: str,
    *,
    params: dict | None = None,
    headers: dict[str, str] | None = None,
    method: str = "GET",
    json_body: dict | None = None,
    retries: int = 2,
) -> dict:
    """统一的 JSON 请求。

    429/5xx → ``RateLimited``（可退避）；401/403 → ``AuthExpired``（不重试）；
    其他非 200 → ``SourceUnavailable``。返回体不是 JSON 也归到后者——
    接口改版时最常见的表现就是回一段 HTML。
    """
    client = await client_for(source, headers)
    bucket = bucket_for(source)
    last: Exception | None = None
    for attempt in range(retries + 1):
        await bucket.acquire()
        try:
            resp = await client.request(method, url, params=params, json=json_body)
        except httpx.HTTPError as exc:
            last = exc
            if attempt < retries:
                await asyncio.sleep(0.6 * (2**attempt))
                continue
            raise SourceUnavailable(f"网络错误：{type(exc).__name__}") from exc

        if resp.status_code in (401, 403):
            raise AuthExpired(f"鉴权失败 HTTP {resp.status_code}")
        if resp.status_code == 429 or resp.status_code >= 500:
            if attempt < retries:
                await asyncio.sleep(1.0 * (2**attempt))
                continue
            raise RateLimited(f"HTTP {resp.status_code}")
        if resp.status_code != 200:
            raise SourceUnavailable(f"HTTP {resp.status_code}")

        try:
            return resp.json()
        except ValueError as exc:
            raise SourceUnavailable("响应不是 JSON（接口可能改版）") from exc
    raise SourceUnavailable(f"请求失败：{last}")
