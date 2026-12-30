"""音乐信息界面的单曲重命名。

与「自动分类」共用一套安全底线：真实 MOVE（网盘走 WebDAV MOVE、本地直接移动）、
绝不覆盖已有文件、同名 ``.lrc`` 一起改名、成功即同步 ``Track`` / ``Entry`` 索引。
改名是一次 MOVE，秒级完成，所以直接在这个请求里同步做，不必排后台任务；
写标签（可能要下载 300 MB 再上传）仍然走 ``apply`` 任务。
"""

from __future__ import annotations

import posixpath

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .classify import move_sidecar_lrc, normalize_filename, replace_ext, sync_moved_track
from .models import Library, Track
from .storage import create_adapter
from .storage.base import StorageError


class RenameError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


async def rename_track(
    session: AsyncSession,
    track: Track,
    library: Library,
    raw_filename: str,
    *,
    move_lyrics: bool = True,
) -> dict:
    """把 ``raw_filename`` 变成真实文件名并同步索引；失败抛 :class:`RenameError`。"""
    if track.status == "missing":
        raise RenameError("rename.missing", "这首曲目已标记为丢失，先重新扫描再改名")
    try:
        new_name = normalize_filename(raw_filename, track.rel_path)
    except ValueError as exc:
        raise RenameError("rename.invalid", str(exc)) from exc

    src = track.rel_path
    parent = posixpath.dirname(src)
    dst = posixpath.join(parent, new_name) if parent else new_name
    if dst == src:
        return {"ok": True, "changed": False, "rel_path": src, "name": new_name, "message": "文件名没有变化"}

    occupied = await session.scalar(
        select(Track.id).where(
            Track.library_id == library.id, Track.rel_path == dst, Track.id != track.id
        )
    )
    if occupied:
        raise RenameError("rename.conflict", "目标文件名已被库里其他曲目占用")

    adapter = create_adapter(library)
    try:
        # 目标已存在绝不覆盖（DB 里没有，远端可能刚被别的程序放进来）
        try:
            await adapter.stat(dst)
            raise RenameError("rename.conflict", "目标文件已存在，不覆盖")
        except StorageError as exc:
            if exc.code != "storage.not_found":
                raise RenameError("rename.stat_failed", f"检查目标文件失败：{exc}") from exc

        try:
            await adapter.move(src, dst, overwrite=False)
        except StorageError as exc:
            raise RenameError("rename.move_failed", f"移动文件失败：{exc}") from exc

        note = ""
        try:
            try:
                info = await adapter.stat(dst)
                if info.size:
                    track.size = info.size
                if info.mtime is not None:
                    track.mtime = info.mtime
            except StorageError:
                pass
            await sync_moved_track(session, library, track, src, dst)
            if move_lyrics:
                note = await move_sidecar_lrc(
                    adapter, replace_ext(src, ".lrc"), replace_ext(dst, ".lrc")
                )
            await session.commit()
        except Exception as exc:  # noqa: BLE001 - 索引写不进去就把文件挪回去，避免库与网盘不一致
            await session.rollback()
            try:
                await adapter.move(dst, src, overwrite=False)
            except StorageError:
                pass
            raise RenameError("rename.index_failed", f"索引同步失败，已回滚文件移动：{exc}") from exc

        return {
            "ok": True,
            "changed": True,
            "from": src,
            "to": dst,
            "rel_path": dst,
            "name": new_name,
            "note": note,
            "message": f"已改名为 {new_name}{note}",
        }
    finally:
        await adapter.close()
