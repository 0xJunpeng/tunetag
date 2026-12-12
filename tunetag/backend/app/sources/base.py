"""音源适配层契约（计划 §7.3）。

设计要点，都是踩过的坑反推出来的：

1. **一个源的 ``search()`` 允许内部两跳**（QQ 的 smartbox 只给 mid，元数据要再
   查详情），但 ``search()`` 里**不许顺手抓封面**——批量刮削时 QPS 会翻倍。
   封面留给 ``cover()`` 按需取。
2. **字段缺失必须带来源**：网易云搜索接口的 ``album.picUrl`` 常为空，封面在
   ``/api/song/detail``。如果 Candidate 只说"没封面"，调用方会误判成"该源没
   封面"，于是不去取。``field_origin`` 就是用来区分"这个字段确实没有"和
   "这个字段在另一个接口里有，只是这一跳没取"。
3. **错误分三类**：``RateLimited`` 退避重试、``AuthExpired`` 不重试直接报、
   ``SourceUnavailable`` 该源本轮跳过（不影响其他源）。全部不抛原有异常类型，
   否则上层要为每个源写一套 except。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

# 内部统一字段。顺序即 UI 三列表的行序，别随手改。
FIELDS: tuple[str, ...] = (
    "title",
    "artists",
    "album",
    "album_artist",
    "track_no",
    "disc_no",
    "year",
    "genre",
    "composer",
    "isrc",
    "lyrics",
)

FIELD_LABELS = {
    "title": "标题",
    "artists": "艺人",
    "album": "专辑",
    "album_artist": "专辑艺人",
    "track_no": "音轨号",
    "disc_no": "碟号",
    "year": "年份",
    "genre": "风格",
    "composer": "作曲",
    "isrc": "ISRC",
    "lyrics": "歌词",
    "cover": "封面",
}

# 多值字段用这个分隔符在 DB 里存文本（TrackTag.value 是 TEXT）
LIST_SEP = " / "


def join_list(values: list[str] | None) -> str | None:
    if not values:
        return None
    cleaned = [v.strip() for v in values if v and v.strip()]
    return LIST_SEP.join(cleaned) if cleaned else None


def split_list(value: str | None) -> list[str]:
    if not value:
        return []
    for sep in (LIST_SEP, ";", "；", "、", ",", "&", " feat. ", " Feat. "):
        if sep in value:
            return [v.strip() for v in value.split(sep) if v.strip()]
    return [value.strip()] if value.strip() else []


class SourceError(RuntimeError):
    code = "source.error"
    retryable = True

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class SourceUnavailable(SourceError):
    """该源本轮不可用：网络挂、接口下线、被风控。不重试，跳过。"""

    code = "source.unavailable"
    retryable = False


class RateLimited(SourceError):
    code = "source.rate_limited"
    retryable = True


class AuthExpired(SourceError):
    code = "source.auth_expired"
    retryable = False


@dataclass(slots=True)
class TrackQuery:
    """一次查询的输入。全部来自「文件名 + 现有标签」，没有任何外部输入。"""

    title: str
    artists: list[str] = field(default_factory=list)
    album: str | None = None
    duration: float | None = None
    track_no: int | None = None
    year: int | None = None
    isrc: str | None = None

    @property
    def text(self) -> str:
        """给搜索引擎的关键词：宁可多给，让源自己排序。"""
        parts = [self.title]
        if self.artists:
            parts.append(self.artists[0])
        return " ".join(p for p in parts if p)


@dataclass
class Candidate:
    source: str
    source_id: str
    title: str
    artists: list[str] = field(default_factory=list)
    album: str | None = None
    album_artist: str | None = None
    duration: float | None = None
    track_no: int | None = None
    track_total: int | None = None
    disc_no: int | None = None
    year: int | None = None
    genre: str | None = None
    composer: str | None = None
    isrc: str | None = None
    lyrics: str | None = None
    cover_url: str | None = None
    # 字段 → 实际取值位置（search / detail / lyric）。UI 上"该源有封面但没取"
    # 与"该源没封面"必须能区分，否则批量刮削的封面策略会做错。
    field_origin: dict[str, str] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)
    score: float = 0.0

    def value_of(self, name: str) -> str | None:
        if name == "artists":
            return join_list(self.artists)
        val = getattr(self, name, None)
        if val is None:
            return None
        return str(val).strip() or None

    def as_row(self) -> dict:
        return {
            "source": self.source,
            "source_id": self.source_id,
            "title": self.title,
            "artists": self.artists,
            "album": self.album,
            "album_artist": self.album_artist,
            "duration": self.duration,
            "track_no": self.track_no,
            "track_total": self.track_total,
            "disc_no": self.disc_no,
            "year": self.year,
            "genre": self.genre,
            "composer": self.composer,
            "isrc": self.isrc,
            "has_lyrics": bool(self.lyrics),
            "cover_url": self.cover_url,
            "field_origin": self.field_origin,
            "score": self.score,
        }


@runtime_checkable
class SourceAdapter(Protocol):
    name: str
    label: str
    capabilities: set[str]

    async def search(self, q: TrackQuery, limit: int = 8) -> list[Candidate]: ...

    async def detail(self, source_id: str) -> Candidate | None: ...

    async def close(self) -> None: ...
