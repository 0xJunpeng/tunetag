"""每日上传配额（R8）。

123pan 那批库以 300 MB 级 WAV 为主，整文件上传约 4 min/首。不设上限的话，
一次「批量应用 100 首」能把家用上行打满一整天，还会连累同一网络的其它设备。

放在 ``data/quota.json`` 而不是 DB 里：这是**运行态计数**，删了只影响今天
的额度，不该跟着库一起备份/迁移。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from .. import limits
from ..config import get_settings


def _path() -> Path:
    return get_settings().data_dir / "quota.json"


def _load() -> dict:
    path = _path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def used_today() -> int:
    return int(_load().get(date.today().isoformat(), 0))


def limit_bytes() -> int:
    # 用户在「总览 → 体积限制」里改的值；0 = 不限
    return limits.bytes_of("daily_write_gib")


def remaining() -> int:
    return max(0, limit_bytes() - used_today())


def can_upload(size: int) -> tuple[bool, str]:
    left = remaining()
    if size > left:
        return False, f"超出今日上传配额（剩余 {left / 1024**3:.1f} GiB，需 {size / 1024**3:.2f} GiB）"
    return True, ""


def record(size: int) -> None:
    data = _load()
    key = date.today().isoformat()
    data[key] = int(data.get(key, 0)) + size
    # 只留最近 30 天，别让文件无限长
    for old in sorted(data)[:-30]:
        data.pop(old, None)
    try:
        _path().write_text(json.dumps(data), "utf-8")
    except OSError:
        pass  # 记账失败不该阻塞写入


def snapshot() -> dict:
    unlimited = limits.is_unlimited("daily_write_gib")
    return {
        "used": used_today(),
        "limit": limit_bytes(),
        "remaining": remaining(),
        "date": date.today().isoformat(),
        "unlimited": unlimited,
    }
