"""Spotify 官方 Web API（欧美/日韩 + ISRC 校验源）。

只用 Client Credentials 流：单用户自托管谈不下 OAuth 授权码那一套，而搜索和
单曲详情恰恰都不需要用户身份。

2026 年的三个限制都写进代码里了，因为它们会直接影响匹配质量：

1. **搜索每页上限 10**，且 Dev Mode 应用只有前 10 条。所以 ``limit`` 一律
   夹到 10，不做"多页翻取"——翻页只会把 QPS 花在越来越不像的候选上。
2. **没有歌词**。官方接口不提供 lyrics，任何"从 Spotify 拿歌词"的实现都是
   抓第三方站点，随时被掐。``capabilities`` 里干脆不声明 lyric。
3. **没有 genre**。曲目对象不带流派，要拿得先查 artist 再查 genres，等于每首
   多一次请求。字段级优先级表里 genre 才把 spotify 放前面——但真拿不到就是
   空，不做额外一跳。

token 缓存在进程内，按 ``client_id`` 分键；401 时清缓存重取一次再重试。
"""

from __future__ import annotations

import base64
import time

from .base import AuthExpired, Candidate, SourceUnavailable, TrackQuery
from .http import bucket_for, client_for, get_json

TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"

# 搜索接口的硬上限（Dev Mode）；写死在这里，避免上层传 20 以为能拿到 20。
SEARCH_MAX = 10

_TOKENS: dict[str, tuple[str, float]] = {}


def _images(album: dict) -> str | None:
    images = album.get("images") or []
    if not images:
        return None
    best = max(images, key=lambda img: int(img.get("width") or 0))
    return best.get("url")


def _year(release_date: str | None) -> int | None:
    if not release_date:
        return None
    head = str(release_date)[:4]
    return int(head) if head.isdigit() else None


def _to_candidate(track: dict, origin: str) -> Candidate:
    album = track.get("album") or {}
    album_artists = [a.get("name") for a in (album.get("artists") or []) if a.get("name")]
    cand = Candidate(
        source="spotify",
        source_id=str(track.get("id") or ""),
        title=str(track.get("name") or "").strip(),
        artists=[a.get("name") for a in (track.get("artists") or []) if a.get("name")],
        album=album.get("name"),
        album_artist=album_artists[0] if album_artists else None,
        duration=round(track["duration_ms"] / 1000, 3) if track.get("duration_ms") else None,
        track_no=track.get("track_number"),
        disc_no=track.get("disc_number"),
        year=_year(album.get("release_date")),
        cover_url=_images(album),
        isrc=(track.get("external_ids") or {}).get("isrc"),
        raw=track,
        field_origin={},
    )
    for name in ("title", "artists", "album", "duration", "track_no", "disc_no", "year", "cover"):
        if getattr(cand, name if name != "cover" else "cover_url", None):
            cand.field_origin[name] = origin
    if cand.isrc:
        cand.field_origin["isrc"] = origin
    if cand.album_artist:
        cand.field_origin["album_artist"] = origin
    return cand


class SpotifySource:
    name = "spotify"
    label = "Spotify"
    capabilities = {"search", "detail", "cover", "isrc"}

    # UI 按这个渲染凭据表单，不用为每个源写一套前端
    credential_fields = [
        {
            "name": "client_id",
            "label": "Client ID",
            "placeholder": "开发者应用里的 Client ID",
            "help": "developer.spotify.com → Create app → 取 Client ID / Secret",
        },
        {"name": "client_secret", "label": "Client Secret", "secret": True},
    ]

    def __init__(self, client_id: str = "", client_secret: str = "", market: str = "", cookie: str = "") -> None:
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.market = (market or "").strip()
        self.headers = {"Accept": "application/json"}

    @classmethod
    def from_credentials(cls, creds: dict) -> "SpotifySource":
        return cls(
            client_id=str(creds.get("client_id") or ""),
            client_secret=str(creds.get("client_secret") or ""),
            market=str(creds.get("market") or ""),
        )

    # ---------- token ----------

    async def _token(self, force: bool = False) -> str:
        if not self.client_id or not self.client_secret:
            raise AuthExpired("Spotify 需要 Client ID / Client Secret")
        cached = _TOKENS.get(self.client_id)
        if cached and not force and cached[1] > time.time() + 30:
            return cached[0]

        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        await bucket_for(self.name).acquire()
        client = await client_for(self.name)
        resp = await client.post(
            TOKEN_URL,
            data={"grant_type": "client_credentials"},
            headers={"Authorization": f"Basic {basic}"},
        )
        if resp.status_code in (400, 401, 403):
            raise AuthExpired("Spotify 凭据无效（Client ID / Secret 检查一下）")
        if resp.status_code != 200:
            raise SourceUnavailable(f"Spotify 取 token 失败 HTTP {resp.status_code}")
        body = resp.json()
        token = body.get("access_token")
        if not token:
            raise AuthExpired("Spotify 未返回 access_token")
        _TOKENS[self.client_id] = (token, time.time() + float(body.get("expires_in") or 3600))
        return token

    async def _get(self, path: str, params: dict | None = None) -> dict:
        token = await self._token()
        try:
            return await get_json(
                self.name,
                f"{API}{path}",
                params=params,
                headers={"Authorization": f"Bearer {token}", **self.headers},
            )
        except AuthExpired:
            # token 可能被服务端提前作废（换 secret、并发刷新）；清缓存重取一次
            token = await self._token(force=True)
            return await get_json(
                self.name,
                f"{API}{path}",
                params=params,
                headers={"Authorization": f"Bearer {token}", **self.headers},
            )

    # ---------- 契约 ----------

    async def search(self, q: TrackQuery, limit: int = 8) -> list[Candidate]:
        params = {"q": q.text, "type": "track", "limit": min(max(limit, 1), SEARCH_MAX)}
        if self.market:
            params["market"] = self.market
        body = await self._get("/search", params)
        items = ((body.get("tracks") or {}).get("items")) or []
        return [_to_candidate(item, "search") for item in items if item and item.get("id")]

    async def detail(self, source_id: str) -> Candidate | None:
        body = await self._get(f"/tracks/{source_id}")
        if not body or not body.get("id"):
            return None
        return _to_candidate(body, "detail")

    async def close(self) -> None:
        return None
