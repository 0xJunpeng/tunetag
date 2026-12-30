"""音乐库「按歌手 / 按专辑」分类浏览的归属解析。

和 :mod:`app.classify` 的整理规则保持同源：优先用文件标签（含 ``album_artist``
与同专辑归属推断），**没有标签时用目录结构兜底**（``歌手/专辑/文件名``），
这样刚扫进来、还没刮削写标签的曲目也能按歌手和专辑浏览。

只用于索引层的分组与筛选，不改动任何文件；真实移动由 ``classify`` 任务负责。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .classify import _album_key, _tags_by_track, clean_artist, resolve_artist
from .models import Track

UNLABELED_ARTIST = "未标注歌手"
UNLABELED_ALBUM = "未标注专辑"


@dataclass
class GroupOf:
    artist: str | None = None
    album: str | None = None
    artist_source: str = "none"  # tag | path | none
    album_source: str = "none"
    basis: str = ""

    def get(self, by: str) -> tuple[str | None, str]:
        if by == "artist":
            return self.artist, self.artist_source
        return self.album, self.album_source


def _path_parts(rel_path: str) -> tuple[str | None, str | None]:
    """从 ``歌手/专辑/文件名`` 猜歌手与专辑；层级不足的部分留空。"""
    parts = [p for p in rel_path.split("/") if p]
    if len(parts) < 2:
        return None, None
    album = parts[-2]
    artist = parts[0] if len(parts) >= 3 else None
    return artist, album


async def resolve_groups(
    session: AsyncSession, library_id: int, *, dir: str | None = None
) -> dict[int, GroupOf]:
    """算出该库每首曲目归属的歌手 / 专辑（纯读，不落库）。"""
    stmt = select(Track).where(Track.library_id == library_id, Track.status != "missing")
    if dir:
        stmt = stmt.where(Track.rel_path.like(dir.strip("/") + "/%"))
    tracks = (await session.execute(stmt)).scalars().all()
    tags_map = await _tags_by_track(session, library_id)

    # 同专辑的标签分布，供多歌手曲目判断「属于哪个歌手的专辑」
    albums: dict[str, list[dict[str, str]]] = defaultdict(list)
    for t in tracks:
        albums[_album_key(tags_map.get(t.id, {}).get("album"))].append(tags_map.get(t.id, {}))

    out: dict[int, GroupOf] = {}
    for t in tracks:
        tags = tags_map.get(t.id, {})
        album_tag = (tags.get("album") or "").strip()
        artist, basis = resolve_artist(tags, album_tag, albums[_album_key(album_tag)])
        path_artist, path_album = _path_parts(t.rel_path)
        g = GroupOf(basis=basis)
        if artist:
            g.artist, g.artist_source = clean_artist(artist), "tag"
        elif path_artist:
            g.artist, g.artist_source, g.basis = path_artist, "path", "目录推断"
        if album_tag:
            g.album, g.album_source = album_tag, "tag"
        elif path_album:
            g.album, g.album_source = path_album, "path"
        out[t.id] = g
    return out


def facet_list(groups: dict[int, GroupOf], by: str) -> list[dict[str, Any]]:
    """按分组名聚合计数；未标注的单独成组，便于一眼看出还缺多少标签。"""
    counts: dict[str, int] = defaultdict(int)
    tagged: dict[str, int] = defaultdict(int)
    for g in groups.values():
        value, source = g.get(by)
        key = value or (UNLABELED_ARTIST if by == "artist" else UNLABELED_ALBUM)
        counts[key] += 1
        if source == "tag":
            tagged[key] += 1
    items = [
        {"name": name, "count": n, "tagged": tagged[name]}
        for name, n in counts.items()
    ]
    items.sort(key=lambda x: (x["name"].startswith("未标注"), -x["count"], x["name"].casefold()))
    return items


def matching_ids(groups: dict[int, GroupOf], by: str, value: str) -> list[int]:
    """分组名 → 曲目 id（大小写/空白不敏感）。"""
    wanted = value.strip().casefold()
    fallback = (UNLABELED_ARTIST if by == "artist" else UNLABELED_ALBUM).casefold()
    ids: list[int] = []
    for tid, g in groups.items():
        name, _ = g.get(by)
        key = (name or (UNLABELED_ARTIST if by == "artist" else UNLABELED_ALBUM)).casefold()
        if key == wanted or (wanted == fallback and not name):
            ids.append(tid)
    return ids


def id_condition(ids: list[int]):
    """SQLite 的绑定参数上限较低，按 900 个一组拆 OR。"""
    if not ids:
        return false()
    return or_(*[Track.id.in_(ids[i : i + 900]) for i in range(0, len(ids), 900)])
