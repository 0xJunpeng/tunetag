"""本地目录库。

``rel_path`` 一律用 ``/`` 分隔（跨平台、且和 WebDAV 的 rel 表达一致），
只在真正碰文件系统时才转成 ``Path``。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from ..core.fingerprint import FileReader
from .base import (
    CAP_DELETE,
    CAP_MKCOL,
    CAP_MOVE,
    CAP_PROPS_MTIME,
    CAP_PUT,
    CAP_RANGE,
    Capabilities,
    EntryInfo,
    StorageError,
)


def _norm(rel: str) -> str:
    return rel.strip("/")


class LocalStorage:
    kind = "local"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise StorageError("storage.root_missing", f"目录不存在：{self.root}")

    # ---- 路径 ----
    def _path(self, rel: str) -> Path:
        rel = _norm(rel)
        target = (self.root / rel).resolve() if rel else self.root
        # 防穿越：rel 来自库内扫描结果，但不排除被 API 直接构造
        if target != self.root and self.root not in target.parents:
            raise StorageError("storage.path_escape", f"路径越界：{rel}")
        return target

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    # ---- 能力 ----
    async def test(self, write: bool = False) -> Capabilities:
        caps = Capabilities(bits=CAP_RANGE | CAP_MOVE | CAP_PROPS_MTIME | CAP_DELETE | CAP_MKCOL, mtime_precision=1e-6)
        probe = self.root / ".tunetag-write-probe"
        try:
            probe.write_bytes(b"1")
            probe.unlink()
            caps.bits |= CAP_PUT
        except OSError as exc:
            caps.notes.append(f"目录不可写：{exc.strerror or exc}")
        return caps

    # ---- 列举 ----
    async def list_dir(self, rel: str) -> list[EntryInfo]:
        path = self._path(rel)
        if not path.is_dir():
            raise StorageError("storage.not_a_dir", f"不是目录：{rel}")
        out: list[EntryInfo] = []
        with os.scandir(path) as it:
            for item in it:
                try:
                    is_dir = item.is_dir(follow_symlinks=False)
                    st = item.stat()
                except OSError:
                    continue
                out.append(
                    EntryInfo(
                        rel_path=f"{_norm(rel)}/{item.name}".lstrip("/"),
                        name=item.name,
                        is_dir=is_dir,
                        size=0 if is_dir else st.st_size,
                        mtime=st.st_mtime,
                    )
                )
        return out

    async def stat(self, rel: str) -> EntryInfo:
        path = self._path(rel)
        try:
            st = path.stat()
        except OSError as exc:
            raise StorageError("storage.not_found", f"不存在：{rel}") from exc
        return EntryInfo(
            rel_path=_norm(rel),
            name=path.name,
            is_dir=path.is_dir(),
            size=0 if path.is_dir() else st.st_size,
            mtime=st.st_mtime,
        )

    # ---- 读 ----
    async def fetch_range(self, rel: str, start: int, length: int) -> bytes:
        if length <= 0:
            return b""
        with self._path(rel).open("rb") as fh:
            fh.seek(start)
            return fh.read(length)

    async def download(self, rel: str, dest: Path) -> None:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._path(rel), dest)

    # ---- 写（P2 用，P1 只做能力探测）----
    async def upload(self, src: Path, rel: str) -> None:
        target = self._path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)

    async def move(self, src: str, dst: str, *, overwrite: bool = True) -> None:
        target = self._path(dst)
        if not overwrite and target.exists():
            raise StorageError("storage.conflict", f"目标已存在，未覆盖：{dst}")
        target.parent.mkdir(parents=True, exist_ok=True)
        self._path(src).replace(target)

    async def upload_bytes(self, data: bytes, rel: str) -> None:
        target = self._path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    async def delete(self, rel: str) -> None:
        path = self._path(rel)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    async def close(self) -> None:
        return None
