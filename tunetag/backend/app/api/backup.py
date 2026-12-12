"""数据库备份导出。

单用户自托管最容易被问的一句："我的数据在哪？"——就一个 SQLite 文件，
但直接拷 ``tunetag.db`` 在 WAL 模式下可能漏掉还没 checkpoint 的事务。
所以走 SQLite 在线备份 API（``Connection.backup``），得到的是一致快照。
凭据 Secret 不导出（它在 ``data/secret.key``，提示用户一起拷）。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from ..config import get_settings

router = APIRouter(prefix="/api/backup", tags=["backup"])


def _dump(source: Path, target: Path) -> None:
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=10)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


@router.get("")
async def download_backup():
    settings = get_settings()
    source = settings.data_dir / "tunetag.db"
    if not source.is_file():
        return {"ok": False, "message": "还没有数据库文件"}
    fd, name = tempfile.mkstemp(prefix="tunetag-", suffix=".db")
    os.close(fd)
    await asyncio.to_thread(_dump, source, Path(name))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    return FileResponse(
        name,
        filename=f"tunetag-{stamp}.db",
        media_type="application/x-sqlite3",
        background=BackgroundTask(os.unlink, name),
    )


@router.get("/info")
async def backup_info():
    settings = get_settings()
    source = settings.data_dir / "tunetag.db"
    secret = settings.data_dir / "secret.key"
    return {
        "db": str(source),
        "db_bytes": source.stat().st_size if source.is_file() else 0,
        # 换机器迁移时必须一起拷，否则 source_config 里的加密凭据解不开
        "secret_key": str(secret),
        "has_secret": secret.is_file(),
        "hint": "备份数据库时请把 data/secret.key 一起保存，否则已配置的音源/网盘凭据无法解密。",
    }
