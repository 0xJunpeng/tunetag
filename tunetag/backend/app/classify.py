"""按「歌手 / 专辑」自动整理音乐目录。

以资料库根目录 ``/`` 为基准，把每首歌移动为::

    <歌手>/<专辑>/<原文件名>

多歌手合作时**不按每位歌手各放一份**，而是判断「这首歌属于哪个歌手的专辑」：
专辑艺人（``album_artist``）优先；若没有，则看同专辑其他曲目的专辑艺人与
艺人出现频次，推断专辑归属歌手；仍无依据才取第一歌手。

分类只移动文件、不改音频内容、不覆盖已有文件；所有规划先经预览确认，
再作为 ``classify`` 任务进入后台队列执行（支持暂停 / 继续 / 取消 / 重试）。
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Entry, Library, Track, TrackTag
from .scan.scanner import fingerprint_of
from .sources.base import split_list
from .storage import create_adapter
from .storage.base import StorageError, gather_limited

UNKNOWN_ARTIST = "未知歌手"
UNKNOWN_ALBUM = "未知专辑"
MAX_SEGMENT = 100

_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_FEAT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with)\s+.*$", re.IGNORECASE)
_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


@dataclass
class ClassifyItem:
    track_id: int
    src: str
    dst: str | None = None
    artist: str | None = None
    album: str | None = None
    basis: str = ""
    action: str = "skip"  # move | skip
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "from": self.src,
            "to": self.dst,
            "artist": self.artist,
            "album": self.album,
            "basis": self.basis,
            "action": self.action,
            "reason": self.reason,
        }


@dataclass
class ClassifyPlan:
    items: list[ClassifyItem] = field(default_factory=list)
    to_move: int = 0
    skipped: int = 0
    conflicts: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "items": [i.as_dict() for i in self.items],
            "total": len(self.items),
            "to_move": self.to_move,
            "skipped": self.skipped,
            "conflicts": self.conflicts,
        }


def clean_artist(name: str) -> str:
    """去掉 feat. 客串与首尾装饰，保留组合名本身。"""
    return _FEAT.sub("", name).strip(" .,-_/")


def safe_segment(name: str | None, fallback: str = "") -> str:
    """把标签值洗成安全的单层目录名，防路径穿越与 Windows 非法字符。"""
    if not name:
        return fallback
    s = _BAD_CHARS.sub(" ", name)
    s = re.sub(r"\s+", " ", s).strip(" .·")
    if s in (".", "..") or s.upper() in _RESERVED:
        return fallback
    return s[:MAX_SEGMENT].strip(" .") or fallback


def _album_key(album: str | None) -> str:
    return re.sub(r"\s+", " ", (album or "").strip()).casefold()


def resolve_artist(tags: dict[str, str], album: str, peers: list[dict[str, str]]) -> tuple[str | None, str]:
    """判定这首歌归属哪位歌手（返回歌手名与依据文案）。

    优先级：
    1. 本曲 ``album_artist``（专辑艺人就是归属）
    2. 同专辑其他曲目的 ``album_artist``（本曲没写、专辑里写了）
    3. 同专辑曲目 ``artists`` 的出现频次，在本曲歌手中取最高
    4. 本曲第一歌手
    """
    own_aa = [clean_artist(x) for x in split_list(tags.get("album_artist"))]
    if own_aa and own_aa[0]:
        return own_aa[0], "专辑艺人"

    mine = [clean_artist(x) for x in split_list(tags.get("artists"))]
    mine = [x for x in mine if x]

    key = _album_key(album)
    if key:
        peer_aa: Counter[str] = Counter()
        peer_artists: Counter[str] = Counter()
        for p in peers:
            if _album_key(p.get("album")) != key:
                continue
            aa = [clean_artist(x) for x in split_list(p.get("album_artist"))]
            if aa and aa[0]:
                peer_aa[aa[0]] += 1
            for a in split_list(p.get("artists")):
                a = clean_artist(a)
                if a:
                    peer_artists[a] += 1
        if peer_aa:
            top = peer_aa.most_common(1)[0][0]
            return top, "同专辑艺人"
        if mine and peer_artists:
            ranked = sorted(dict.fromkeys(mine), key=lambda a: (-peer_artists.get(a, 0), mine.index(a)))
            if peer_artists.get(ranked[0], 0) > 0:
                return ranked[0], "同专辑归属"

    if mine:
        return mine[0], "第一歌手"
    return None, "缺少歌手"


async def _tags_by_track(session: AsyncSession, library_id: int) -> dict[int, dict[str, str]]:
    rows = (
        await session.execute(
            select(TrackTag)
            .join(Track, Track.id == TrackTag.track_id)
            .where(Track.library_id == library_id)
        )
    ).scalars().all()
    out: dict[int, dict[str, str]] = defaultdict(dict)
    for row in rows:
        if row.value:
            out[row.track_id][row.field] = row.value
    return out


async def build_plan(
    session: AsyncSession,
    library: Library,
    *,
    dir: str | None = None,
    missing_as_unknown: bool = False,
    check_remote: bool = True,
) -> ClassifyPlan:
    """生成分类计划；不改动任何文件。"""
    stmt = select(Track).where(Track.library_id == library.id, Track.status != "missing")
    if dir:
        prefix = dir.strip("/") + "/"
        stmt = stmt.where(Track.rel_path.like(prefix + "%"))
    tracks = list((await session.execute(stmt.order_by(Track.rel_path))).scalars().all())
    tags_map = await _tags_by_track(session, library.id)

    # 按专辑分组，供多歌手时判断「属于哪个歌手的专辑」
    albums: dict[str, list[dict[str, str]]] = defaultdict(list)
    for t in tracks:
        tags = tags_map.get(t.id, {})
        albums[_album_key(tags.get("album"))].append(tags)

    items: list[ClassifyItem] = []
    planned: set[str] = set()
    existing_tracks = set(
        (await session.execute(select(Track.rel_path).where(Track.library_id == library.id))).scalars().all()
    )
    for t in tracks:
        tags = tags_map.get(t.id, {})
        album = (tags.get("album") or "").strip()
        artist, basis = resolve_artist(tags, album, albums[_album_key(album)])
        item = ClassifyItem(track_id=t.id, src=t.rel_path, artist=artist, album=album, basis=basis)

        if not artist:
            if missing_as_unknown:
                artist = UNKNOWN_ARTIST
            else:
                item.reason = "缺少歌手标签"
                items.append(item)
                continue
        if not album:
            if missing_as_unknown:
                album = UNKNOWN_ALBUM
            else:
                item.reason = "缺少专辑标签"
                items.append(item)
                continue

        folder = safe_segment(artist, UNKNOWN_ARTIST if missing_as_unknown else "")
        album_folder = safe_segment(album, UNKNOWN_ALBUM if missing_as_unknown else "")
        if not folder or not album_folder:
            item.reason = "歌手或专辑名含非法字符，无法建目录"
            items.append(item)
            continue
        item.artist, item.album = folder, album_folder
        filename = posixpath.basename(t.rel_path)
        dst = f"{folder}/{album_folder}/{filename}"
        item.dst = dst

        if dst == t.rel_path:
            item.reason = "已在目标位置"
        elif dst in planned or (dst in existing_tracks and dst != t.rel_path):
            item.reason = "目标文件已存在"
        else:
            planned.add(dst)
            item.action = "move"
        items.append(item)

    if check_remote:
        adapter = create_adapter(library)
        try:
            async def _exists(item: ClassifyItem) -> str | None:
                if item.action != "move" or item.dst is None:
                    return None
                try:
                    await adapter.stat(item.dst)
                    return item.dst
                except StorageError as exc:
                    if exc.code == "storage.not_found":
                        return None
                    # 网络探测失败不阻断规划，执行时还会再查一次
                    return None

            occupied = await gather_limited([_exists(i) for i in items], 8)
            taken = {d for d in occupied if d}
            for item in items:
                if item.action == "move" and item.dst in taken:
                    item.action = "skip"
                    item.reason = "网盘中目标文件已存在"
        finally:
            await adapter.close()

    plan = ClassifyPlan(items=items)
    plan.to_move = sum(1 for i in items if i.action == "move")
    plan.skipped = sum(1 for i in items if i.action == "skip" and not (i.reason or "").startswith("目标") and "已存在" not in (i.reason or ""))
    plan.conflicts = sum(1 for i in items if "已存在" in (i.reason or ""))
    return plan


async def ensure_folder_entries(
    session: AsyncSession, library_id: int, parent_folder: str
) -> int | None:
    """为目标路径的各级目录补 Entry，使目录树在分类完成后立刻可见。"""
    parent_id: int | None = None
    for i, part in enumerate(parent_folder.split("/")):
        rel = "/".join(parent_folder.split("/")[: i + 1])
        entry = await session.scalar(
            select(Entry).where(Entry.library_id == library_id, Entry.rel_path == rel)
        )
        if entry is None:
            entry = Entry(
                library_id=library_id,
                parent_id=parent_id,
                rel_path=rel,
                name=part,
                kind="folder",
                state="scanned",
            )
            session.add(entry)
            await session.flush()
        else:
            entry.state = "scanned"
            entry.scan_mtime = None
        parent_id = entry.id
    return parent_id


async def sync_moved_track(
    session: AsyncSession, library: Library, track: Track, src: str, dst: str
) -> None:
    """移动成功后把 DB 索引同步到新路径，避免下次扫描误判 missing / 新增。"""
    # Track.entry_id 指向旧 Entry，先解除 FK 引用再删除
    track.entry_id = None
    await session.flush()
    old_entry = await session.scalar(
        select(Entry).where(Entry.library_id == library.id, Entry.rel_path == src)
    )
    if old_entry is not None:
        await session.delete(old_entry)

    # 旧目录链标脏，下一轮扫描会重列并清理空目录
    parts = src.split("/")[:-1]
    for i in range(len(parts)):
        rel = "/".join(parts[:i])
        if not rel:
            continue
        old_folder = await session.scalar(
            select(Entry).where(Entry.library_id == library.id, Entry.rel_path == rel)
        )
        if old_folder is not None:
            old_folder.scan_mtime = None

    parent_rel = posixpath.dirname(dst)
    parent_id = await ensure_folder_entries(session, library.id, parent_rel) if parent_rel else None
    new_entry = await session.scalar(
        select(Entry).where(Entry.library_id == library.id, Entry.rel_path == dst)
    )
    if new_entry is None:
        new_entry = Entry(
            library_id=library.id,
            parent_id=parent_id,
            rel_path=dst,
            name=posixpath.basename(dst),
            kind="audio",
            size=track.size or 0,
            mtime=track.mtime,
            state="scanned",
        )
        session.add(new_entry)
    else:
        new_entry.size = track.size or 0
        new_entry.mtime = track.mtime
        new_entry.state = "scanned"
    await session.flush()

    track.entry_id = new_entry.id
    track.rel_path = dst
    track.fingerprint = fingerprint_of(dst, track.size or 0, track.mtime)
