"""增量扫描。

四条规则（计划 §7.2 的落地）：

1. **目录级增量**：目录 mtime 未变、且上轮列过 → 整棵子树跳过，不列也不读。
   代价是「目录内部改名但 mtime 没变」的服务端会漏掉——这类服务端存在，
   所以 ``force=True`` 必须随时可用。
2. **指纹跳过**：``sha1(rel_path|size|mtime)`` 一致就不重读标签。远程库上
   这一条决定了增量扫描是 20 秒还是 4 分钟。
3. **软删除**：本轮在「已列过的目录」里没出现的条目，``missing_rounds += 1``，
   达到阈值才置 ``missing``。**永不物理删除**。
4. **移动识别**：新文件读出的 ``audio_hash`` 若命中一个已消失的旧曲目，
   直接把旧 track 挪到新路径，继承已有刮削结果。

**并发只在网络 I/O 这一侧**：列目录 4 路、读标签 ``scan_concurrency`` 路，
写库严格串行。第一版把 DB 写也塞进并发的 ``_process_dir`` 里，SQLite 上
直接 ``Session is already flushing``——异步 session 既不是线程安全也不是
协程安全的，这一点必须靠结构保证，不能靠自觉。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..models import Entry, Library, Track, utcnow
from ..storage import create_adapter
from ..storage.base import EntryInfo, StorageAdapter, StorageError, gather_limited
from .meta import AudioMeta, read_audio_meta

AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".ape", ".dsf", ".wv", ".aiff", ".aif", ".tta"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
IGNORED_NAMES = {".ds_store", "thumbs.db", "desktop.ini", "@eadir", "#recycle", "$recycle.bin", ".tunetag-probe"}
IGNORED_PREFIXES = (".", "@", "#")

ProgressFn = Callable[[int, int, str], Awaitable[None]]
StopFn = Callable[[], Awaitable[bool]]


@dataclass
class ScanStats:
    dirs_listed: int = 0
    dirs_skipped: int = 0
    audio_seen: int = 0
    entries_added: int = 0
    tracks_added: int = 0
    tracks_updated: int = 0
    meta_read: int = 0
    moved: int = 0
    resurrected: int = 0
    missing_marked: int = 0
    errors: list[str] = field(default_factory=list)
    bytes_read: int = 0
    requests: int = 0
    elapsed: float = 0.0

    def as_dict(self) -> dict:
        return {
            "dirs_listed": self.dirs_listed,
            "dirs_skipped": self.dirs_skipped,
            "audio_seen": self.audio_seen,
            "entries_added": self.entries_added,
            "tracks_added": self.tracks_added,
            "tracks_updated": self.tracks_updated,
            "meta_read": self.meta_read,
            "moved": self.moved,
            "resurrected": self.resurrected,
            "missing_marked": self.missing_marked,
            "bytes_read": self.bytes_read,
            "requests": self.requests,
            "elapsed": round(self.elapsed, 2),
            "errors": self.errors[:20],
        }


def _ext(name: str) -> str:
    return f".{name.rsplit('.', 1)[-1].lower()}" if "." in name else ""


def is_audio(name: str) -> bool:
    return _ext(name) in AUDIO_EXTS


def is_image(name: str) -> bool:
    return _ext(name) in IMAGE_EXTS


def should_ignore(name: str) -> bool:
    return name.lower() in IGNORED_NAMES or name.startswith(IGNORED_PREFIXES)


def join_rel(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


def fingerprint_of(rel: str, size: int, mtime: float | None) -> str:
    return hashlib.sha1(f"{rel}|{size}|{mtime if mtime is not None else 0}".encode()).hexdigest()


@dataclass
class _Candidate:
    rel: str
    name: str
    size: int
    mtime: float | None
    entry: Entry


@dataclass
class _DirTask:
    rel: str
    parent_id: int | None
    mtime: float | None


class Scanner:
    def __init__(
        self,
        session: AsyncSession,
        adapter: StorageAdapter,
        progress: ProgressFn | None = None,
        should_stop: StopFn | None = None,
    ) -> None:
        self.session = session
        self.adapter = adapter
        self.progress = progress
        self.should_stop = should_stop
        self.stats = ScanStats()
        self.settings = get_settings()

        self.entries: dict[str, Entry] = {}
        self.tracks: dict[str, Track] = {}
        self.by_audio_hash: dict[str, Track] = {}
        self.verified_dirs: set[str] = set()
        self.seen: set[str] = set()
        # 不能因为「目录 mtime 没变」就跳过的情况，比想象的多：
        #   a) 目录里有条目正在累计 missing_rounds —— 删文件只改一次目录 mtime，
        #      跳过后轮次永远停在 1，永远判不出 missing
        #   b) 目录里有音频 entry 但没 track —— 上一轮扫描中途失败（实测遇到过：
        #      代理 502 打断扫描），entry 已落库、track 没建，跳过后这些文件
        #      会永久停在「有文件、无曲目」的幽灵状态
        self.dirty_dirs: set[str] = set()
        self._mtime_tol = 1.0 if adapter.kind == "webdav" else 1e-6
        # 进度语义：total = 目前"已发现"的音频数（BFS 逐层增长），
        # done = 其中"已处理"的（指纹跳过或读完标签）。
        # 旧实现传 (discovered, discovered)，永远 100%，而且列目录/读标签
        # 这类慢网络 I/O 期间一次都不推——用户看到的就是「4/4 卡住不动」。
        self._discovered = 0
        self._processed = 0
        self._stage = "准备中"
        self._t0 = time.time()
        self._beat_task: asyncio.Task | None = None
        self._push_lock = asyncio.Lock()
        self._stopped = False

    # ---------- 进度心跳 ----------
    async def _push(self) -> None:
        """把当前阶段推给任务表。消息里带耗时，保证慢 I/O 期间每秒都变。"""
        if not self.progress:
            return
        async with self._push_lock:
            elapsed = time.time() - self._t0
            message = (
                f"{self._stage}｜已发现 {self._discovered} 首 · 已处理 {self._processed} 首"
                f" · 列目录 {self.stats.dirs_listed} · 读标签 {self.stats.meta_read}"
                f" · 耗时 {elapsed:.0f}s"
            )
            await self.progress(self._processed, self._discovered, message)

    async def _beat(self) -> None:
        """列目录/读标签可能几十秒没有回调，这里每秒推一次，避免 UI 假死。"""
        try:
            while True:
                await asyncio.sleep(1.0)
                await self._push()
        except asyncio.CancelledError:
            return

    async def _stop_requested(self) -> bool:
        """用户点了「取消 / 暂停」：在目录层和批次边界上及时收手。

        扫描不像刮削/写入有 job_item 循环可以每条检查，只能在批次之间查一次；
        配合 1 秒心跳，慢网盘上也最多再跑一批（16 首）就停。
        """
        if self._stopped:
            return True
        if self.should_stop and await self.should_stop():
            self._stopped = True
        return self._stopped

    # ---------- 入口 ----------
    async def run(self, library: Library, force: bool = False) -> ScanStats:
        t0 = time.time()
        self._t0 = t0
        self._stage = "正在列目录"
        if self.progress:
            self._beat_task = asyncio.create_task(self._beat(), name="tunetag-scan-heartbeat")
        try:
            await self._preload(library.id)

            level = [_DirTask("", None, None)]
            while level:
                if await self._stop_requested():
                    return self.stats
                listings = await gather_limited(
                    [self._fetch_listing(task.rel, task.mtime, force) for task in level], 4
                )

                pending_subdirs: list[tuple[str, float | None]] = []
                candidates: list[_Candidate] = []
                for task, children in zip(level, listings):
                    if children is None:
                        continue
                    subdirs, files = self._apply_dir(library.id, task, children)
                    pending_subdirs.extend(subdirs)
                    candidates.extend(files)

                await self.session.flush()
                next_level = [_DirTask(rel, self.entries[rel].id, mtime) for rel, mtime in pending_subdirs]
                await self.session.commit()
                await self._push()

                if candidates:
                    self._stage = "正在读取标签"
                    await self._process_files(candidates, force=force)
                    await self.session.commit()
                    self._stage = "正在列目录"
                    await self._push()

                if self._stopped:
                    return self.stats
                level = next_level

            self._stage = "整理索引"
            await self._sweep_missing()
            library.last_scan_at = utcnow()
            await self.session.commit()
        finally:
            if self._beat_task is not None:
                self._beat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._beat_task
                self._beat_task = None

        self.stats.elapsed = time.time() - t0
        if self.progress:
            # 终态：done == total，进度条收满
            await self.progress(
                self._discovered,
                self._discovered,
                f"扫描完成｜共 {self._discovered} 首，读标签 {self.stats.meta_read} 首，"
                f"列目录 {self.stats.dirs_listed}，耗时 {self.stats.elapsed:.0f}s",
            )
        return self.stats

    # ---------- 预处理 ----------
    async def _preload(self, library_id: int) -> None:
        for entry in (await self.session.execute(select(Entry).where(Entry.library_id == library_id))).scalars():
            self.entries[entry.rel_path] = entry
        for track in (await self.session.execute(select(Track).where(Track.library_id == library_id))).scalars():
            self.tracks[track.rel_path] = track
            if track.audio_hash:
                self.by_audio_hash.setdefault(track.audio_hash, track)

        # 必须在 tracks 装载之后算：判断「有条目没曲目」依赖 self.tracks
        id_to_rel = {e.id: e.rel_path for e in self.entries.values() if e.id is not None}
        for entry in self.entries.values():
            parent_rel = id_to_rel.get(entry.parent_id, "") if entry.parent_id is not None else ""
            if entry.missing_rounds > 0:
                self.dirty_dirs.add(parent_rel)
            elif entry.kind == "audio" and (entry.state != "scanned" or entry.rel_path not in self.tracks):
                self.dirty_dirs.add(parent_rel)

        # 脏标记必须往上冒泡：脏的往往是专辑层，而跳过的判断发生在艺术家层。
        # 只标自己 = 父目录照样被跳过，永远走不到那层。
        for rel in list(self.dirty_dirs):
            parts = rel.split("/") if rel else []
            for i in range(len(parts)):
                self.dirty_dirs.add("/".join(parts[:i]))

    # ---------- 列目录（网络侧，可并发） ----------
    async def _fetch_listing(self, rel: str, mtime: float | None, force: bool) -> list[EntryInfo] | None:
        """返回 None 表示跳过或失败——两种情况都不需要动库。"""
        folder = self.entries.get(rel) if rel else None
        if (
            not force
            and rel not in self.dirty_dirs
            and folder is not None
            and folder.state == "scanned"
            and mtime is not None
            and folder.scan_mtime is not None
            and abs(mtime - folder.scan_mtime) <= self._mtime_tol
        ):
            self.stats.dirs_skipped += 1
            return None

        try:
            children = await self.adapter.list_dir(rel)
        except StorageError as exc:
            self.stats.errors.append(f"{rel or '/'}: {exc.code} {exc.message}")
            return None

        self.stats.dirs_listed += 1
        self.verified_dirs.add(rel)
        return children

    # ---------- 落库（单协程，串行） ----------
    def _apply_dir(
        self, library_id: int, task: _DirTask, children: list[EntryInfo]
    ) -> tuple[list[tuple[str, float | None]], list[_Candidate]]:
        rel = task.rel
        folder: Entry | None = None
        if rel:
            folder = self.entries.get(rel)
            if folder is None:
                folder = Entry(
                    library_id=library_id,
                    parent_id=task.parent_id,
                    rel_path=rel,
                    name=rel.rsplit("/", 1)[-1],
                    kind="folder",
                )
                self.session.add(folder)
                self.entries[rel] = folder
                self.stats.entries_added += 1
            folder.state = "scanned"
            if task.mtime is not None:
                folder.mtime = task.mtime
                folder.scan_mtime = task.mtime
            folder.missing_rounds = 0
            folder.last_scan_at = utcnow()

        subdirs: list[tuple[str, float | None]] = []
        files: list[_Candidate] = []
        for child in children:
            if should_ignore(child.name):
                continue
            child_rel = join_rel(rel, child.name)
            self.seen.add(child_rel)

            if child.is_dir:
                self._upsert_entry(library_id, child_rel, child.name, "folder", 0, child.mtime, folder)
                subdirs.append((child_rel, child.mtime))
                continue

            kind = "audio" if is_audio(child.name) else ("image" if is_image(child.name) else None)
            if kind is None:
                continue
            entry = self._upsert_entry(library_id, child_rel, child.name, kind, child.size, child.mtime, folder)
            if kind == "audio":
                self.stats.audio_seen += 1
                self._discovered += 1
                files.append(_Candidate(child_rel, child.name, child.size, child.mtime, entry))

        return subdirs, files

    def _upsert_entry(
        self,
        library_id: int,
        rel: str,
        name: str,
        kind: str,
        size: int,
        mtime: float | None,
        parent: Entry | None,
    ) -> Entry:
        entry = self.entries.get(rel)
        if entry is None:
            entry = Entry(library_id=library_id, rel_path=rel, name=name, kind=kind)
            self.session.add(entry)
            self.entries[rel] = entry
            self.stats.entries_added += 1
        entry.kind = kind
        entry.size = size
        entry.mtime = mtime
        if parent is not None:
            entry.parent_id = parent.id
        entry.missing_rounds = 0
        return entry

    # ---------- 文件（读并发，写串行） ----------
    async def _process_files(self, candidates: list[_Candidate], force: bool = False) -> None:
        todo: list[_Candidate] = []
        for cand in candidates:
            track = self.tracks.get(cand.rel)
            if not force and track is not None and track.fingerprint == fingerprint_of(cand.rel, cand.size, cand.mtime):
                track.last_seen_at = utcnow()
                track.missing_rounds = 0
                if track.status == "missing":
                    track.status = "new"
                    self.stats.resurrected += 1
                cand.entry.state = "scanned"
                self._processed += 1
                continue
            todo.append(cand)

        if self.progress:
            await self._push()
        if not todo:
            return

        async def _safe(c: _Candidate) -> AudioMeta:
            try:
                return await read_audio_meta(self.adapter, c.rel, c.size)
            except Exception as exc:  # noqa: BLE001 - 兜底：扫描必须跑完
                return AudioMeta(format="unknown", notes=[f"读取异常：{type(exc).__name__}"])

        # 分批读标签、分批落库：一次性 gather 全部 400 首会让进度条在
        # 「4/406」停好几分钟（网盘 range 请求慢），而且主 session 的写事务
        # 会一直占着 SQLite 写锁，进度心跳根本推不动。
        batch_size = max(8, self.settings.scan_concurrency * 2)
        for start in range(0, len(todo), batch_size):
            if await self._stop_requested():
                return
            batch = todo[start : start + batch_size]
            metas = await gather_limited([_safe(c) for c in batch], self.settings.scan_concurrency)

            for cand, meta in zip(batch, metas):
                self.stats.meta_read += 1
                self.stats.bytes_read += meta.bytes_read
                self.stats.requests += meta.requests
                if meta.notes:
                    self.stats.errors.extend(f"{cand.rel}: {n}" for n in meta.notes[:2])
                self._write_track(cand, meta)
                self._processed += 1
                cand.entry.state = "scanned"
                cand.entry.last_scan_at = utcnow()

            # 每批提交：释放写锁（进度走独立 session）、让曲目逐步可见
            await self.session.commit()
            if self.progress:
                await self._push()

    def _write_track(self, cand: _Candidate, meta: AudioMeta) -> None:
        fp = fingerprint_of(cand.rel, cand.size, cand.mtime)
        track = self.tracks.get(cand.rel)

        # 移动识别：同 audio_hash 的旧曲目若在本轮没出现，直接继承
        if track is None and meta.audio_hash:
            old = self.by_audio_hash.get(meta.audio_hash)
            if old is not None and old.rel_path != cand.rel and old.rel_path not in self.seen:
                self.tracks.pop(old.rel_path, None)
                old.rel_path = cand.rel
                old.entry_id = cand.entry.id
                self.tracks[cand.rel] = old
                track = old
                self.stats.moved += 1

        if track is None:
            track = Track(
                library_id=cand.entry.library_id,
                entry_id=cand.entry.id,
                rel_path=cand.rel,
                fingerprint=fp,
                status="new",
                last_seen_at=utcnow(),
            )
            self.session.add(track)
            self.tracks[cand.rel] = track
            self.stats.tracks_added += 1
        else:
            self.stats.tracks_updated += 1

        track.entry_id = cand.entry.id
        track.fingerprint = fp
        track.format = meta.format or track.format
        if meta.duration is not None:
            track.duration = meta.duration
        track.bitrate = meta.bitrate or track.bitrate
        track.sample_rate = meta.sample_rate or track.sample_rate
        track.channels = meta.channels or track.channels
        track.size = cand.size
        track.mtime = cand.mtime
        track.audio_hash = meta.audio_hash or track.audio_hash
        track.audio_hash_bytes = (
            meta.audio_hash_bytes if meta.audio_hash_bytes is not None else track.audio_hash_bytes
        )
        track.match_by = meta.match_by or track.match_by
        track.missing_rounds = 0
        track.last_seen_at = utcnow()
        track.updated_at = utcnow()
        if track.status == "missing":
            track.status = "new"
            self.stats.resurrected += 1
        if meta.audio_hash:
            self.by_audio_hash[meta.audio_hash] = track

    # ---------- 软删除 ----------
    async def _sweep_missing(self) -> None:
        threshold = self.settings.missing_rounds
        by_id = {e.id: e for e in self.entries.values() if e.id is not None}
        for rel, entry in self.entries.items():
            if rel in self.seen:
                continue
            parent = by_id.get(entry.parent_id) if entry.parent_id is not None else None
            parent_rel = parent.rel_path if parent is not None else ""
            if parent_rel not in self.verified_dirs:
                continue  # 父目录这轮没列过 → 条目状态未知，不动
            entry.missing_rounds += 1
            if entry.kind != "audio":
                continue
            track = self.tracks.get(rel)
            if track is None:
                continue
            track.missing_rounds += 1
            if track.missing_rounds >= threshold and track.status != "missing":
                track.status = "missing"
                self.stats.missing_marked += 1
        await self.session.flush()


async def scan_library(
    session: AsyncSession,
    library: Library,
    force: bool = False,
    progress: ProgressFn | None = None,
    should_stop: StopFn | None = None,
) -> ScanStats:
    adapter = create_adapter(library)
    try:
        return await Scanner(session, adapter, progress, should_stop).run(library, force=force)
    finally:
        await adapter.close()
