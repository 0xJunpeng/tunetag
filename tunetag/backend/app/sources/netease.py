"""网易云音乐（华语主力源）。

只用匿名可用的三个接口：

- 搜索   ``/api/search/get``        → id / 曲名 / 艺人 / 专辑名 / 时长(ms)
- 详情   ``/api/song/detail``       → 封面、发行时间、专辑内序号（搜索接口的
  ``album.picUrl`` 常年为空，P0 实测，所以封面必须走这一跳）
- 歌词   ``/api/song/lyric``        → LRC（带时间轴）

不引第三方 SDK：这些接口的参数少且稳定，多一层依赖反而在接口变动时更被动。
"""

from __future__ import annotations

import time

from .base import Candidate, SourceUnavailable, TrackQuery
from .http import get_json

API = "https://music.163.com"
HEADERS = {"Referer": "https://music.163.com/", "Origin": "https://music.163.com"}
COVER_PARAM = "?param=1000y1000"


def _artists(song: dict) -> list[str]:
    out: list[str] = []
    for key in ("artists", "ar"):
        for item in song.get(key) or []:
            name = (item or {}).get("name")
            if name:
                out.append(str(name).strip())
        if out:
            break
    return out


def _album(song: dict) -> dict:
    return song.get("album") or song.get("al") or {}


def _year_from_ms(value) -> int | None:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return time.gmtime(ms / 1000).tm_year


class NeteaseSource:
    name = "netease"
    label = "网易云"
    capabilities = {"search", "detail", "cover", "lyric"}
    credential_fields = [
        {
            "name": "cookie",
            "label": "Cookie",
            "secret": True,
            "placeholder": "MUSIC_U=...",
            "help": "匿名也能搜；配 cookie 才能稳定拿到高清封面，并降低被风控概率",
        }
    ]

    def __init__(self, cookie: str = "") -> None:
        self.cookie = cookie.strip()
        self.headers = dict(HEADERS)
        if self.cookie:
            self.headers["Cookie"] = self.cookie

    async def _get(self, path: str, params: dict) -> dict:
        return await get_json(self.name, f"{API}{path}", params=params, headers=self.headers)

    async def search(self, q: TrackQuery, limit: int = 8) -> list[Candidate]:
        body = await self._get("/api/search/get", {"s": q.text, "type": 1, "limit": limit, "offset": 0})
        code = body.get("code")
        if code not in (200, None):
            raise SourceUnavailable(f"搜索返回 code={code}")
        songs = ((body.get("result") or {}).get("songs")) or []
        out: list[Candidate] = []
        for s in songs:
            album = _album(s)
            duration_ms = s.get("duration") or s.get("dt")
            cover = (album.get("picUrl") or album.get("picUrl") or "") or None
            cand = Candidate(
                source=self.name,
                source_id=str(s.get("id")),
                title=str(s.get("name") or "").strip(),
                artists=_artists(s),
                album=(album.get("name") or None),
                duration=round(duration_ms / 1000, 3) if duration_ms else None,
                cover_url=(cover + COVER_PARAM) if cover else None,
                raw=s,
                field_origin={"title": "search", "artists": "search", "album": "search", "duration": "search"},
            )
            if cover:
                cand.field_origin["cover"] = "search"
            out.append(cand)
        return out

    async def detail(self, source_id: str) -> Candidate | None:
        body = await self._get("/api/song/detail", {"ids": f"[{source_id}]"})
        songs = body.get("songs") or []
        if not songs:
            return None
        s = songs[0]
        album = _album(s)
        duration_ms = s.get("duration") or s.get("dt")
        cover = album.get("picUrl") or None
        artists = _artists(s)
        cand = Candidate(
            source=self.name,
            source_id=str(s.get("id") or source_id),
            title=str(s.get("name") or "").strip(),
            artists=artists,
            album=(album.get("name") or None),
            album_artist=((album.get("artist") or {}).get("name") or None),
            duration=round(duration_ms / 1000, 3) if duration_ms else None,
            # 网易云的 ``no`` 字段不可信：实测「演员」在《初学者》里它给 4（对），
            # 在《绅士》里给 1（实际是第 2 首），像是搜索结果序号而非专辑序号。
            # 写错音轨号用户几乎发现不了，所以宁可不给。
            track_no=None,
            year=_year_from_ms(album.get("publishTime")),
            cover_url=(cover + COVER_PARAM) if cover else None,
            isrc=s.get("isrc") or None,
            raw=s,
            field_origin={"title": "detail", "artists": "detail", "album": "detail", "duration": "detail"},
        )
        for key in ("album_artist", "year", "isrc"):
            if getattr(cand, key):
                cand.field_origin[key] = "detail"
        if cover:
            cand.field_origin["cover"] = "detail"

        # 歌词单独一跳，失败不影响元数据
        try:
            lyric = await self._get("/api/song/lyric", {"id": source_id, "lv": -1, "kv": -1, "tv": -1})
            text = ((lyric.get("lrc") or {}).get("lyric")) or ""
            if text.strip():
                cand.lyrics = text
                cand.field_origin["lyrics"] = "lyric"
        except Exception:  # noqa: BLE001 - 歌词拿不到不是错误
            pass
        return cand

    async def cover(self, url: str) -> bytes:
        import httpx

        from .http import bucket_for, client_for

        await bucket_for(self.name).acquire()
        client = await client_for(self.name, self.headers)
        resp = await client.get(url)
        if resp.status_code != 200:
            raise SourceUnavailable(f"封面下载失败 HTTP {resp.status_code}")
        return resp.content

    async def close(self) -> None:
        return None
