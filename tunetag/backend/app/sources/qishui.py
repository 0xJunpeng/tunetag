"""汽水音乐（抖音热歌补充源）。

**为什么不是"直连官方接口"**：实测官方 H5 接口对未签名请求回 ``200`` + 空
body（``content-length: 0``，见计划 §9.4）。真正可用的直连需要 ``a_bogus`` /
``msToken`` 这类运行时生成的签名参数，等于把一份会随时改的混淆 JS 搬进
Python——这正是计划 R3 里"汽水逆向失效概率高"的那条路。

所以这里走**代理模式**：用户自己跑一个汽水 API 代理（社区里有多份实现），
把 ``base_url`` 填进来。适配器只依赖"给我一个 JSON，里面有一串曲目"这件事，
并按别名自适应不同代理的字段命名——代理换实现不用改代码。

未配置 ``base_url`` 时抛 ``SourceUnavailable`` 而不是静默返回空：前者在 UI 上
显示"汽水需要配置代理地址"，后者会让人以为"汽水没有这首歌"。这个源默认关闭
（``DEFAULT_ENABLED``），符合"永不作为唯一来源"的定位。
"""

from __future__ import annotations

from .base import Candidate, SourceUnavailable, TrackQuery
from .http import get_json

# 字段别名。代理实现五花八门，但都逃不出这几类命名。
ALIASES: dict[str, tuple[str, ...]] = {
    "id": ("id", "track_id", "trackId", "song_id", "songId", "mid", "songmid", "item_id"),
    "title": ("name", "title", "song_name", "songName", "track_name", "trackName"),
    "artists": ("singer", "singers", "artists", "artist", "author", "authorName"),
    "album": ("album", "album_name", "albumName", "album_title", "albumTitle"),
    "duration": ("duration", "interval", "dt", "length", "duration_ms", "durationMs"),
    "cover": ("cover", "img", "pic", "cover_url", "coverUrl", "album_pic", "albumPic", "image"),
    "lyrics": ("lyric", "lyrics", "lrc", "lyric_text"),
    "year": ("year", "publish_year", "release_year", "releaseDate"),
}

# 找"曲目数组"的候选键：不同代理把这些放在不同层级
LIST_KEYS = ("list", "songs", "tracks", "data", "items", "result", "results", "medias")


def _pick(item: dict, field: str):
    for key in ALIASES[field]:
        if key in item and item[key] not in (None, "", []):
            return item[key]
    return None


def _artists(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        # 汽水的 singer 常写成 "周杰伦/杨瑞代"。这里单独处理 "/"：``split_list``
        # 故意不把 "/" 当分隔符（标题里 "AC/DC" 太常见），艺人字段才安全。
        for sep in ("/", "&", "、", ",", " feat. "):
            if sep in value:
                return [v.strip() for v in value.split(sep) if v.strip()]
        return [value.strip()] if value.strip() else []
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            name = item.get("name") or item.get("title") or item.get("nickname")
            if name:
                out.append(str(name))
    return out


def _duration(value) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    # 代理有的给秒、有的给毫秒。>2 小时就一定是毫秒（单曲不可能那么长）
    return round(num / 1000, 3) if num > 7200 else round(num, 3)


def _find_items(payload) -> list[dict]:
    """在任意层级的 JSON 里找"看起来像曲目列表"的那个数组。

    判据：list[dict]，且元素里能同时找到 id 和标题类字段。深度优先，最多 6 层。
    """

    def looks_like_tracks(value) -> bool:
        if not isinstance(value, list) or not value or not isinstance(value[0], dict):
            return False
        keys = set(value[0].keys())
        has_title = any(k in keys for k in ALIASES["title"])
        has_id = any(k in keys for k in ALIASES["id"])
        return has_title and has_id

    stack: list[tuple[int, object]] = [(0, payload)]
    while stack:
        depth, node = stack.pop(0)
        if depth > 6:
            continue
        if looks_like_tracks(node):
            return [x for x in node if isinstance(x, dict)]
        if isinstance(node, dict):
            for key in LIST_KEYS:
                if key in node:
                    stack.append((depth + 1, node[key]))
            # 未命中已知键就全扫一遍（有的代理把结果包在 data.data.list 里）
            for key, value in node.items():
                if key not in LIST_KEYS and isinstance(value, (dict, list)):
                    stack.append((depth + 1, value))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append((depth + 1, item))
    return []


class QishuiSource:
    name = "qishui"
    label = "汽水音乐"
    capabilities = {"search", "cover", "lyric"}
    DEFAULT_ENABLED = False

    credential_fields = [
        {
            "name": "base_url",
            "label": "代理地址",
            "placeholder": "http://127.0.0.1:3000",
            "help": "汽水官方接口需要动态签名，无法直连。填一个自建/社区的汽水 API 代理根地址即可，"
            "适配器会自动识别返回结构。",
        },
        {"name": "token", "label": "访问令牌（可选）", "secret": True},
    ]

    def __init__(self, base_url: str = "", token: str = "", cookie: str = "") -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.token = (token or "").strip()

    @classmethod
    def from_credentials(cls, creds: dict) -> "QishuiSource":
        return cls(base_url=str(creds.get("base_url") or ""), token=str(creds.get("token") or ""))

    async def _get(self, path: str, params: dict) -> dict:
        if not self.base_url:
            raise SourceUnavailable("汽水需要配置代理地址（音源设置里填 base_url）")
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return await get_json(self.name, f"{self.base_url}{path}", params=params, headers=headers)

    async def search(self, q: TrackQuery, limit: int = 8) -> list[Candidate]:
        # 两种路径都试：``/search`` 是最常见的，``/luna/pc/search/track`` 是照
        # 搬官方路径的代理。第一次失败就记住可用的那个，省一次往返。
        path = getattr(self, "_path", None)
        if path is None:
            try:
                body = await self._get("/search", {"keyword": q.text, "q": q.text, "limit": limit})
                self._path = "/search"
            except SourceUnavailable:
                body = await self._get("/luna/pc/search/track", {"q": q.text, "limit": limit})
                self._path = "/luna/pc/search/track"
        else:
            key = "keyword" if path == "/search" else "q"
            body = await self._get(path, {key: q.text, "limit": limit})

        out: list[Candidate] = []
        for item in _find_items(body)[: max(limit, 1)]:
            sid = _pick(item, "id")
            title = _pick(item, "title")
            if not sid or not title:
                continue
            year = _pick(item, "year")
            out.append(
                Candidate(
                    source=self.name,
                    source_id=str(sid),
                    title=str(title).strip(),
                    artists=_artists(_pick(item, "artists")),
                    album=(str(_pick(item, "album")) if _pick(item, "album") else None),
                    duration=_duration(_pick(item, "duration")),
                    year=int(year) if isinstance(year, (int, str)) and str(year)[:4].isdigit() else None,
                    cover_url=_pick(item, "cover"),
                    lyrics=_pick(item, "lyrics"),
                    raw=item,
                    field_origin={name: "search" for name in ("title", "artists") if _pick(item, name)},
                )
            )
        return out

    async def detail(self, source_id: str) -> Candidate | None:
        """代理多数没有稳定的详情接口；搜索阶段已经把封面和歌词带回来了。
        直接返回 None 让上层保留搜索结果，是这里最诚实的做法。"""
        return None

    async def close(self) -> None:
        return None
