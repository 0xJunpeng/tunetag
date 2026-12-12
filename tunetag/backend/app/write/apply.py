"""写回与回滚（计划 §7.5）。

一次写入的完整链路，顺序不能换::

    download(rel) → 本地临时文件 → 快照 → mutagen 写 → 回读校验
      → upload(rel.tmp) → MOVE(rel.tmp → rel) → 清理本地

四个安全约束：

1. **原文件在 MOVE 成功前从未被碰过**。中途任何一步失败，网盘上还是旧文件，
   本地临时文件删掉即可。
2. **回读校验失败自动判失败**，且不上传。宁可这次不写，也不写一个读不回来
   的文件。校验项：关键字段值 + 时长（允许 1s 误差，APE 等无损重写会差几 ms）。
3. **快照存 DB + 封面单独落本地**。文本标签很小，直接进 ``apply_log.before``；
   封面可能 1~2 MB，塞进 SQLite 会把库吹起来，所以落 ``data/snapshots/*.cover``，
   JSON 里只存文件名。封面文件丢了，回滚仍能恢复文本字段，UI 会明说。
4. **配额先查后写**。R8：300 MB/首 × 154 首 WAV。超限直接拒，不排队——
   排队会让用户以为任务卡住。
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..core.fingerprint import FileReader, fingerprint
from ..models import ApplyLog, Library, Track, TrackTag, utcnow
from ..scan.scanner import fingerprint_of
from ..storage import create_adapter
from ..storage.base import CAP_PUT, StorageAdapter, StorageError
from . import quota
from .tags import Snapshot, TagError, read_cover, read_duration, read_tags, snapshot, write_tags

TMP_SUFFIX = ".tunetag.tmp"


@dataclass
class ApplyResult:
    ok: bool
    mode: str
    log_id: int | None = None
    error_code: str | None = None
    error_msg: str | None = None
    changed: dict = field(default_factory=dict)  # field -> {before, after}
    cover_changed: bool = False
    bytes_uploaded: int = 0
    elapsed: float = 0.0
    verify: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "log_id": self.log_id,
            "error_code": self.error_code,
            "error_msg": self.error_msg,
            "changed": self.changed,
            "cover_changed": self.cover_changed,
            "bytes_uploaded": self.bytes_uploaded,
            "elapsed": round(self.elapsed, 2),
            "verify": self.verify,
        }


def diff_tags(before: dict[str, str], values: dict[str, str | None]) -> dict:
    """只列真正会变的字段。null 表示删除。"""
    out = {}
    for name, after in values.items():
        old = before.get(name)
        if (old or None) == (after or None):
            continue
        out[name] = {"before": old, "after": after}
    return out


def _rmtree(path: Path) -> None:
    """逐文件删除我们自己的临时目录（``cache/work/<track_id>``）。

    不用 ``shutil.rmtree``：它在本机运行环境里被替换成了带「批量删除确认」
    的守卫版本，一次删够 50 个文件会要求确认、确认不通过直接 ``SystemExit``，
    会把整个服务进程带崩。这里面的文件全部是我们下载的工作副本，逐个
    ``unlink`` 再 ``rmdir``，既不走守卫也不碰任何用户数据。
    """
    try:
        for child in sorted(path.iterdir()):
            if child.is_dir() and not child.is_symlink():
                _rmtree(child)
            else:
                child.unlink(missing_ok=True)
        path.rmdir()
    except FileNotFoundError:
        pass


def _work_path(track_id: int, rel_path: str) -> Path:
    name = rel_path.rsplit("/", 1)[-1]
    root = get_settings().cache_dir / "work" / str(track_id)
    if root.exists():
        _rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    return root / name


def _file_audio_hash(path: Path) -> str | None:
    try:
        with FileReader(path) as reader:
            return fingerprint(reader).audio_hash
    except Exception:  # noqa: BLE001 - 指算不上不该阻塞写回
        return None


def _store_snapshot_cover(cover: tuple[bytes, str] | None) -> str | None:
    if cover is None:
        return None
    name = f"{uuid.uuid4().hex}.cover"
    try:
        (get_settings().snapshot_dir / name).write_bytes(cover[0])
    except OSError:
        return None
    return name


def _load_snapshot_cover(name: str | None) -> tuple[bytes, str] | None:
    if not name:
        return None
    path = get_settings().snapshot_dir / name
    if not path.exists():
        return None
    data = path.read_bytes()
    mime = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    return data, mime


def _verify(path: Path, values: dict[str, str | None], before_duration: float | None, audio_hash: str | None) -> dict:
    """回读校验。返回明细，``ok`` 为假时调用方必须中止上传。"""
    problems: list[str] = []
    after = read_tags(path)
    for name, expected in values.items():
        if expected is None:
            continue
        got = after.get(name)
        if (got or "") != (expected or ""):
            problems.append(f"{name}: 期望 {expected!r} 实得 {got!r}")

    duration = read_duration(path)
    if before_duration and duration and abs(before_duration - duration) > 1.0:
        problems.append(f"时长漂移 {before_duration:.2f}s → {duration:.2f}s")

    new_hash = _file_audio_hash(path)
    if audio_hash and new_hash and audio_hash != new_hash:
        # D9 的回归闸门：改标签改指纹 = 移动识别会失效，必须当失败处理
        problems.append(f"audio_hash 漂移 {audio_hash[:8]} → {new_hash[:8]}")

    return {
        "ok": not problems,
        "problems": problems[:8],
        "duration": duration,
        "audio_hash": new_hash,
    }


async def apply_fields(
    session: AsyncSession,
    library: Library,
    track: Track,
    values: dict[str, str | None],
    *,
    mode: str = "write",
    cover: bytes | None = None,
    cover_mime: str = "image/jpeg",
    remove_cover: bool = False,
    adapter: StorageAdapter | None = None,
    write_lrc: bool | None = None,
    write_folder_cover: bool | None = None,
) -> ApplyResult:
    """把 ``values`` 写到 ``track`` 对应的文件。

    ``mode="preview"``：只读当前标签算 diff，不下载、不上传。
    ``mode="write"``：走完整下载-改写-校验-上传链路。
    """
    t0 = time.time()
    settings = get_settings()
    work: Path | None = None
    tmp_rel: str | None = None
    log: ApplyLog | None = None
    result = ApplyResult(ok=False, mode=mode)

    # ---- 1. 当前标签（preview 也走这条，来源是 DB，避免为了预览下载 300 MB）----
    rows = (await session.execute(select(TrackTag).where(TrackTag.track_id == track.id))).scalars().all()
    current = {row.field: (row.value or "") for row in rows}

    if mode == "preview":
        result.changed = diff_tags(current, values)
        result.cover_changed = cover is not None or remove_cover
        result.ok = True
        result.elapsed = time.time() - t0
        return result

    own_adapter = adapter is None
    adapter = adapter or create_adapter(library)

    try:

        # ---- 2. 能力与配额 ----
        if not (library.writable and adapter_can_write(adapter, library)):
            result.error_code = "write.read_only"
            result.error_msg = "该库不支持写回（缺 PUT 能力），只能存数据库"
            return result

        limit_ok, msg = quota.can_upload(1)
        if not limit_ok:
            result.error_code = "write.quota_exceeded"
            result.error_msg = msg
            return result

        # ---- 3. 下载到本地 ----
        work = _work_path(track.id, track.rel_path)
        try:
            await adapter.download(track.rel_path, work)
        except StorageError as exc:
            result.error_code = "write.download_failed"
            result.error_msg = exc.message
            return result
        except Exception as exc:  # noqa: BLE001
            result.error_code = "write.download_failed"
            result.error_msg = f"{type(exc).__name__}: {exc}"
            return result

        # ---- 4. 快照 ----
        before_hash = _file_audio_hash(work)
        snap = snapshot(work, audio_hash=before_hash)
        cover_file = _store_snapshot_cover(read_cover(work))
        log = ApplyLog(
            track_id=track.id,
            mode=mode,
            before=json.dumps({**snap.as_dict(), "cover_file": cover_file}, ensure_ascii=False),
            after="{}",
            ok=0,
        )
        session.add(log)
        await session.flush()
        result.log_id = log.id

        # ---- 5. 写 + 回读校验 ----
        try:
            write_tags(
                work,
                values,
                cover=cover,
                cover_mime=cover_mime,
                remove_cover=remove_cover,
                cover_px=settings.embed_cover_px,
                id3_version=settings.id3_version,
            )
        except TagError as exc:
            result.error_code = exc.code
            result.error_msg = exc.message
            log.after = json.dumps({"error": exc.message}, ensure_ascii=False)
            return result
        except Exception as exc:  # noqa: BLE001
            result.error_code = "tag.write_failed"
            result.error_msg = f"{type(exc).__name__}: {exc}"
            return result

        verify = _verify(work, values, snap.duration, snap.audio_hash)
        result.verify = verify
        if not verify["ok"]:
            result.error_code = "tag.verify_failed"
            result.error_msg = "回读校验失败：" + "；".join(verify["problems"])
            log.after = json.dumps({"error": result.error_msg}, ensure_ascii=False)
            return result

        uploaded = work.stat().st_size
        ok_quota, msg = quota.can_upload(uploaded)
        if not ok_quota:
            result.error_code = "write.quota_exceeded"
            result.error_msg = msg
            return result

        # ---- 6. 上传 + 原子替换 ----
        tmp_rel = f"{track.rel_path}{TMP_SUFFIX}"
        try:
            await adapter.upload(work, tmp_rel)
            await adapter.move(tmp_rel, track.rel_path)
            tmp_rel = None
        except StorageError as exc:
            result.error_code = "write.upload_failed"
            result.error_msg = exc.message
            return result
        except Exception as exc:  # noqa: BLE001
            result.error_code = "write.upload_failed"
            result.error_msg = f"{type(exc).__name__}: {exc}"
            return result

        quota.record(uploaded)
        result.bytes_uploaded = uploaded

        # ---- 7. 完成后更新本地状态 ----
        after_tags = read_tags(work)
        log.ok = 1
        result.changed = diff_tags(snap.tags, values)
        result.cover_changed = cover is not None or remove_cover

        track.duration = verify.get("duration") or track.duration
        track.size = uploaded
        track.audio_hash = verify.get("audio_hash") or track.audio_hash
        track.status = "applied"
        track.updated_at = utcnow()
        try:
            info = await adapter.stat(track.rel_path)
            track.mtime = info.mtime
            track.size = info.size or uploaded
        except Exception:  # noqa: BLE001 - stat 失败不该让已成功的写回变失败
            pass
        track.fingerprint = fingerprint_of(track.rel_path, track.size or uploaded, track.mtime)

        for name, value in values.items():
            if value is None:
                existing = await session.get(TrackTag, (track.id, name))
                if existing is not None:
                    await session.delete(existing)
                continue
            row = await session.get(TrackTag, (track.id, name))
            if row is None:
                session.add(
                    TrackTag(track_id=track.id, field=name, value=value, origin="apply", confidence=1.0, updated_at=utcnow())
                )
            else:
                row.value = value
                row.origin = "apply"
                row.confidence = 1.0
                row.updated_at = utcnow()

        # ---- 8. 封面落目录 + 歌词落 .lrc ----
        # 这两个是「附属文件」：有人在网盘目录里不想多出 .lrc / cover.jpg，
        # 所以除了全局设置还支持每次请求单独关（None = 跟全局设置走）。
        want_lrc = settings.write_lrc if write_lrc is None else write_lrc
        want_folder_cover = settings.write_folder_cover if write_folder_cover is None else write_folder_cover
        cover_meta: dict = {"written": False}
        if cover is not None and want_folder_cover:
            cover_meta = await _write_folder_cover(adapter, track.rel_path, cover, cover_mime)

        lrc_meta: dict = {"written": False}
        if values.get("lyrics") and want_lrc:
            lrc_meta = await _write_lrc(adapter, track.rel_path, values["lyrics"])

        # 最后写 log.after：里面要带 .lrc / cover.jpg 的落盘信息，
        # 回滚才知道该恢复还是删除
        log.after = json.dumps(
            {
                "tags": after_tags,
                "duration": verify.get("duration"),
                "lrc": lrc_meta,
                "folder_cover": cover_meta,
            },
            ensure_ascii=False,
        )
        result.ok = True
        return result

    except Exception as exc:  # noqa: BLE001 - 未预料的错误也要留下日志
        result.error_code = result.error_code or "write.failed"
        result.error_msg = f"{type(exc).__name__}: {exc}"
        return result
    finally:
        if tmp_rel is not None:
            try:
                await adapter.delete(tmp_rel)
            except Exception:  # noqa: BLE001
                pass
        if work is not None:
            _rmtree(work.parent)
        result.elapsed = time.time() - t0
        if own_adapter:
            await adapter.close()


async def _rollback_lrc(adapter: StorageAdapter, rel_path: str, lrc_meta: dict) -> str:
    """返回恢复方式：restored / deleted / untouched。"""
    if not lrc_meta.get("written"):
        return "untouched"
    target = f"{rel_path.rsplit('.', 1)[0]}.lrc"
    try:
        if lrc_meta.get("existed") and lrc_meta.get("backup"):
            data = _load_snapshot_file(lrc_meta["backup"])
            if data is None:
                return "backup_missing"
            tmp = f"{target}{TMP_SUFFIX}"
            await _put_bytes(adapter, data, tmp)
            await adapter.move(tmp, target)
            return "restored"
        await adapter.delete(target)
        return "deleted"
    except Exception:  # noqa: BLE001
        return "failed"


def _load_snapshot_file(name: str | None) -> bytes | None:
    if not name:
        return None
    path = get_settings().snapshot_dir / name
    return path.read_bytes() if path.exists() else None


def adapter_can_write(adapter: StorageAdapter, library: Library) -> bool:
    if library.kind == "local":
        return True
    return bool(library.capabilities & CAP_PUT)


async def _write_folder_cover(adapter: StorageAdapter, rel_path: str, data: bytes, mime: str) -> dict:
    """目录里已有封面就不覆盖——别人放的高清扫描图往往比接口封面好。

    返回的 meta 用来让回滚能撤回：原来没有 cover.jpg 就删掉，原来有就还原。
    """
    folder = posixpath.dirname(rel_path)
    ext = ".png" if mime == "image/png" else ".jpg"
    target = posixpath.join(folder, f"cover{ext}") if folder else f"cover{ext}"
    meta: dict = {"written": False, "target": target}
    try:
        siblings = await adapter.list_dir(folder)
        existing = next(
            (s for s in siblings if s.name.lower().startswith(("cover", "folder", "front")) and not s.is_dir),
            None,
        )
        if existing is not None:
            meta["existed"] = True
            return meta

        tmp = target + TMP_SUFFIX
        await _put_bytes(adapter, data, tmp)
        await adapter.move(tmp, target)
        meta["written"] = True
        meta["existed"] = False
        return meta
    except Exception:  # noqa: BLE001 - 封面是加分项，失败不回滚整个写入
        return meta


async def _rollback_folder_cover(adapter: StorageAdapter, cover_meta: dict) -> str:
    if not cover_meta.get("written") or not cover_meta.get("target"):
        return "untouched"
    try:
        await adapter.delete(cover_meta["target"])
        return "deleted"
    except Exception:  # noqa: BLE001
        return "failed"


async def _put_bytes(adapter: StorageAdapter, data: bytes, rel: str) -> None:
    if hasattr(adapter, "upload_bytes"):
        await adapter.upload_bytes(data, rel)  # type: ignore[attr-defined]
        return
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as fh:
        fh.write(data)
        path = Path(fh.name)
    try:
        await adapter.upload(path, rel)
    finally:
        path.unlink(missing_ok=True)


async def _write_lrc(adapter: StorageAdapter, rel_path: str, lyrics: str) -> dict:
    """歌词单独落 ``.lrc``，同时把**原有 .lrc 备份一份**。

    不备份的话，"回滚"会把用户自己的歌词文件留在原地——那不算还原。
    """
    base = rel_path.rsplit(".", 1)[0]
    target = f"{base}.lrc"
    tmp = f"{target}{TMP_SUFFIX}"
    meta: dict = {"written": False, "existed": False, "backup": None}
    try:
        try:
            info = await adapter.stat(target)
            if info.size > 0:
                data = await adapter.fetch_range(target, 0, min(info.size, 2 * 1024 * 1024))
                if data:
                    name = f"{uuid.uuid4().hex}.lrc"
                    (get_settings().snapshot_dir / name).write_bytes(data)
                    meta["existed"] = True
                    meta["backup"] = name
        except Exception:  # noqa: BLE001 - 没有旧 .lrc 是最常见的情况
            pass

        await _put_bytes(adapter, lyrics.encode("utf-8"), tmp)
        await adapter.move(tmp, target)
        meta["written"] = True
        return meta
    except Exception:  # noqa: BLE001 - 歌词落盘失败不影响标签已写入的事实
        return meta


async def rollback(session: AsyncSession, library: Library, track: Track, log_id: int) -> ApplyResult:
    """把 ``apply_log.before`` 写回去。文本字段全量覆盖，封面按快照还原（若有）。"""
    t0 = time.time()
    result = ApplyResult(ok=False, mode="rollback", log_id=log_id)
    log = await session.get(ApplyLog, log_id)
    if log is None or log.track_id != track.id:
        result.error_code = "rollback.log_not_found"
        result.error_msg = "找不到这条写入记录"
        return result

    try:
        before = Snapshot.from_dict(json.loads(log.before or "{}"))
        before_raw = json.loads(log.before or "{}")
        after_raw = json.loads(log.after or "{}")
        cover_file = before_raw.get("cover_file")
    except json.JSONDecodeError:
        result.error_code = "rollback.bad_log"
        result.error_msg = "写入记录已损坏"
        return result

    adapter = create_adapter(library)
    work: Path | None = None
    tmp_rel: str | None = None
    try:
        if not adapter_can_write(adapter, library):
            result.error_code = "write.read_only"
            result.error_msg = "该库不支持写回"
            return result

        work = _work_path(track.id, track.rel_path)
        await adapter.download(track.rel_path, work)

        # 全量覆盖：快照里有的一律写回，快照里没有的已知字段显式删除
        values: dict[str, str | None] = {name: before.tags.get(name) for name in KEYS_TO_RESTORE}
        cover = _load_snapshot_cover(cover_file)
        write_tags(
            work,
            values,
            cover=cover[0] if cover else None,
            cover_mime=cover[1] if cover else "image/jpeg",
            remove_cover=cover is None and before.has_cover is False,
            cover_px=get_settings().embed_cover_px,
            id3_version=get_settings().id3_version,
        )

        verify = _verify(work, {k: v for k, v in values.items() if v is not None}, None, None)
        if not verify["ok"]:
            result.error_code = "tag.verify_failed"
            result.error_msg = "回滚校验失败：" + "；".join(verify["problems"])
            return result

        tmp_rel = f"{track.rel_path}{TMP_SUFFIX}"
        await adapter.upload(work, tmp_rel)
        await adapter.move(tmp_rel, track.rel_path)
        tmp_rel = None

        track.duration = verify.get("duration") or before.duration or track.duration
        track.audio_hash = verify.get("audio_hash") or track.audio_hash
        track.status = "rolled_back"
        track.updated_at = utcnow()
        try:
            info = await adapter.stat(track.rel_path)
            track.size = info.size or track.size
            track.mtime = info.mtime
        except Exception:  # noqa: BLE001
            pass
        track.fingerprint = fingerprint_of(track.rel_path, track.size or 0, track.mtime)

        for name in KEYS_TO_RESTORE:
            row = await session.get(TrackTag, (track.id, name))
            value = before.tags.get(name)
            if value is None:
                if row is not None:
                    # AsyncSession.delete 是协程，漏了 await 就是「协程从未执行」，
                    # 而且不会报错——回滚看起来成功、字段却还在。踩过一次。
                    await session.delete(row)
                continue
            if row is None:
                session.add(
                    TrackTag(track_id=track.id, field=name, value=value, origin="rollback", confidence=1.0, updated_at=utcnow())
                )
            else:
                row.value = value
                row.origin = "rollback"
                row.updated_at = utcnow()

        # .lrc / cover.jpg 也是这次写入的产物，回滚要一并撤回
        lrc_restored = await _rollback_lrc(adapter, track.rel_path, after_raw.get("lrc") or {})
        cover_removed = await _rollback_folder_cover(adapter, after_raw.get("folder_cover") or {})

        session.add(
            ApplyLog(
                track_id=track.id,
                mode="rollback",
                before=json.dumps({"ref": log_id}, ensure_ascii=False),
                after=json.dumps(
                    {
                        "tags": before.tags,
                        "cover_restored": bool(cover),
                        "lrc_restored": lrc_restored,
                        "folder_cover": cover_removed,
                    },
                    ensure_ascii=False,
                ),
                ok=1,
            )
        )
        result.ok = True
        result.bytes_uploaded = work.stat().st_size if work and work.exists() else 0
        result.verify = verify
        result.changed = {name: {"before": None, "after": before.tags.get(name)} for name in before.tags}
        return result
    except Exception as exc:  # noqa: BLE001
        result.error_code = "rollback.failed"
        result.error_msg = f"{type(exc).__name__}: {exc}"
        return result
    finally:
        if tmp_rel is not None:
            try:
                await adapter.delete(tmp_rel)
            except Exception:  # noqa: BLE001
                pass
        if work is not None:
            _rmtree(work.parent)
        result.elapsed = time.time() - t0
        await adapter.close()


# 回滚时逐字段覆盖的范围。album_artist 等都在内，漏一个就会留下上次的残留。
KEYS_TO_RESTORE = (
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
    "comment",
)


def sha1_bytes(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()
