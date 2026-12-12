"""封面：读取文件内嵌封面 / 保存用户上传的封面。

两条来源最终都变成 ``(bytes, mime)`` 交给 ``apply_fields(cover=...)``：

* 内嵌封面（"原有封面"）：本地库直接读文件；网盘库先下载到缓存再读。
  结果按 ``track_id + size`` 缓存到 ``data/cache/covers/orig``，同一首歌
  反复打开详情页不会重复下载。
* 上传封面（"我的封面"）：用户在浏览器选一张图，``POST`` 到这里做校验 +
  归一化（缩放到写入尺寸、转 JPEG/PNG），存 ``data/cache/covers/uploads``，
  返回一个令牌。写入任务时按令牌把字节读回来。
"""

from __future__ import annotations

import uuid
from pathlib import Path

from ..config import get_settings
from .tags import TagError, _prepare_cover, read_cover

_EXT_BY_MIME = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}


def _orig_dir() -> Path:
    path = get_settings().cache_dir / "covers" / "orig"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _upload_dir() -> Path:
    path = get_settings().cache_dir / "covers" / "uploads"
    path.mkdir(parents=True, exist_ok=True)
    return path


def cached_original(track_id: int, size: int | None) -> tuple[bytes, str] | None:
    """读已缓存的内嵌封面（键 = track_id + size，文件变了自动失效）。"""
    key = f"{track_id}-{size or 0}"
    for ext, mime in (("jpg", "image/jpeg"), ("png", "image/png"), ("webp", "image/webp"), ("gif", "image/gif")):
        candidate = _orig_dir() / f"{key}.{ext}"
        if candidate.is_file():
            return candidate.read_bytes(), mime
    return None


def store_original(track_id: int, size: int | None, data: bytes, mime: str) -> None:
    key = f"{track_id}-{size or 0}"
    ext = _EXT_BY_MIME.get(mime, "jpg")
    # 同曲目旧尺寸的缓存清掉，避免越攒越多
    for stale in _orig_dir().glob(f"{track_id}-*.*"):
        if not stale.name.startswith(key + "."):
            try:
                stale.unlink()
            except OSError:
                pass
    (_orig_dir() / f"{key}.{ext}").write_bytes(data)


def save_upload(data: bytes, cover_px: int = 1000) -> tuple[str, str]:
    """校验并归一化上传图片，返回 (token, mime)。"""
    if not data:
        raise TagError("cover.empty", "上传的文件是空的")
    norm, mime = _prepare_cover(data, cover_px)
    token = uuid.uuid4().hex
    ext = _EXT_BY_MIME.get(mime, "jpg")
    (_upload_dir() / f"{token}.{ext}").write_bytes(norm)
    return token, mime


def load_upload(token: str) -> tuple[bytes, str] | None:
    """按令牌读回已保存的上传封面。token 只允许十六进制，杜绝路径穿越。"""
    if not token or not all(c in "0123456789abcdef" for c in token):
        return None
    for ext, mime in (("jpg", "image/jpeg"), ("png", "image/png"), ("webp", "image/webp"), ("gif", "image/gif")):
        candidate = _upload_dir() / f"{token}.{ext}"
        if candidate.is_file():
            return candidate.read_bytes(), mime
    return None
