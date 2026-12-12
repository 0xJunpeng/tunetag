"""QQ 音乐（华语主力源）。

P0 实测的三条路里只有一条稳（见计划 §7.3）：

- ``client_search_cp``            → code=0 但列表为空（已废弃）
- ``musicu.fcg`` SearchCgiService → 前几次可用，随后静默返回空（匿名风控）
- ``smartbox_new.fcg``            → 稳定，但只有 mid / 曲名 / 歌手

所以搜索走 smartbox，元数据补 ``music.pf_song_detail_svr`` 一跳。smartbox
**不给时长**，而时长是打分里最硬的判据之一（同名不同版本全靠它区分），
于是 ``search()`` 返回的是"半成品候选"，由上层挑前几条补 detail 后再算分。
"""

from __future__ import annotations

from .base import Candidate, SourceUnavailable, TrackQuery
from .http import get_json

SEARCH = "https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg"
DETAIL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
LYRIC = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"

HEADERS = {"Referer": "https://y.qq.com/", "Origin": "https://y.qq.com"}
COVER_TPL = "https://y.qq.com/music/photo_new/T002R800x800M000{}.jpg"


def _split_singer(value: str | None) -> list[str]:
    if not value:
        return []
    for sep in ("/", "、", "&", "；", ";"):
        if sep in value:
            return [v.strip() for v in value.split(sep) if v.strip()]
    return [value.strip()]


class QQSource:
    name = "qq"
    label = "QQ 音乐"
    capabilities = {"search", "detail", "cover", "lyric"}
    credential_fields = [
        {
            "name": "cookie",
            "label": "Cookie",
            "secret": True,
            "placeholder": "uin=...; qqmusic_key=...",
            "help": "匿名可搜；cookie 只用来降低 smartbox 被风控的概率",
        }
    ]

    def __init__(self, cookie: str = "") -> None:
        self.headers = dict(HEADERS)
        if cookie.strip():
            self.headers["Cookie"] = cookie.strip()

    async def search(self, q: TrackQuery, limit: int = 8) -> list[Candidate]:
        body = await get_json(
            self.name,
            SEARCH,
            params={"key": q.text, "format": "json", "inCharset": "utf8", "outCharset": "utf-8"},
            headers=self.headers,
        )
        items = ((body.get("data") or {}).get("song") or {}).get("itemlist") or []
        out: list[Candidate] = []
        for item in items[:limit]:
            mid = item.get("mid")
            if not mid:
                continue
            out.append(
                Candidate(
                    source=self.name,
                    source_id=str(mid),
                    title=str(item.get("name") or "").strip(),
                    artists=_split_singer(item.get("singer")),
                    # 只有标题/艺人是 search 阶段真拿到的
                    field_origin={"title": "search", "artists": "search"},
                    raw=item,
                )
            )
        return out

    async def detail(self, source_id: str) -> Candidate | None:
        body = await get_json(
            self.name,
            DETAIL,
            method="POST",
            json_body={
                "comm": {"ct": "24", "cv": "4747474", "uin": "0"},
                "req": {
                    "module": "music.pf_song_detail_svr",
                    "method": "get_song_detail",
                    "param": {"song_mid": source_id},
                },
            },
            headers=self.headers,
        )
        info = ((body.get("req") or {}).get("data") or {}).get("track_info") or {}
        if not info:
            return None

        album = info.get("album") or {}
        singers = [s.get("name") for s in (info.get("singer") or []) if s.get("name")]
        interval = info.get("interval")
        year = None
        public = info.get("time_public") or ""
        if len(public) >= 4 and public[:4].isdigit():
            year = int(public[:4])

        cand = Candidate(
            source=self.name,
            source_id=str(info.get("mid") or source_id),
            title=str(info.get("name") or "").strip(),
            artists=singers,
            album=(album.get("name") or None),
            duration=float(interval) if interval else None,
            track_no=info.get("index_album") or None,
            disc_no=info.get("index_cd") or None,
            year=year,
            cover_url=COVER_TPL.format(album["mid"]) if album.get("mid") else None,
            raw=info,
            field_origin={
                "title": "detail",
                "artists": "detail",
                "album": "detail",
                "duration": "detail",
            },
        )
        for key in ("track_no", "disc_no", "year"):
            if getattr(cand, key):
                cand.field_origin[key] = "detail"
        if cand.cover_url:
            cand.field_origin["cover"] = "detail"

        try:
            lyric = await get_json(
                self.name,
                LYRIC,
                params={"songmid": source_id, "format": "json", "nobase64": "1", "g_tk": "5381"},
                headers={"Referer": "https://y.qq.com/portal/player.html"},
            )
            text = lyric.get("lyric") or ""
            if text.strip():
                cand.lyrics = text
                cand.field_origin["lyrics"] = "lyric"
        except Exception:  # noqa: BLE001
            pass
        return cand

    async def cover(self, url: str) -> bytes:
        from .http import bucket_for, client_for

        await bucket_for(self.name).acquire()
        client = await client_for(self.name, self.headers)
        resp = await client.get(url)
        if resp.status_code != 200:
            raise SourceUnavailable(f"封面下载失败 HTTP {resp.status_code}")
        return resp.content

    async def close(self) -> None:
        return None
