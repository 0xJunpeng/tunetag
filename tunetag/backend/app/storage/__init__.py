"""按 library 记录构造适配器。"""

from __future__ import annotations

import json
from typing import Any

from ..core.crypto import decrypt
from .base import Capabilities, EntryInfo, StorageAdapter, StorageError
from .local import LocalStorage
from .webdav import WebDAVStorage

__all__ = ["Capabilities", "EntryInfo", "StorageAdapter", "StorageError", "create_adapter", "load_config"]


def load_config(config_json: str | None) -> dict[str, Any]:
    try:
        return json.loads(config_json or "{}")
    except json.JSONDecodeError:
        return {}


def create_adapter(library) -> StorageAdapter:  # noqa: ANN001 - 接受 ORM 对象，避免循环导入
    config = load_config(library.config_json)
    if library.kind == "local":
        return LocalStorage(library.root)
    # AList 对外暴露 WebDAV 接口，复用同一个适配器；kind 只用于界面区分。
    if library.kind in ("webdav", "alist"):
        return WebDAVStorage(
            base_url=config.get("url") or library.root,
            username=config.get("username", ""),
            password=decrypt(config.get("password", "")),
            timeout=float(config.get("timeout", 30.0)),
            verify=bool(config.get("verify", True)),
        )
    raise StorageError("storage.unknown_kind", f"未知库类型：{library.kind}")
