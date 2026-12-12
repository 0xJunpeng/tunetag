"""可调的体积限制（UI 改完立刻生效，跟着数据库一起备份）。

三项限制原先散落在不同模块里：每日写回配额在 config（只能改环境变量、要重启）、
封面上传 8 MB 硬编码在 API 和 job worker 里、远程读取 12 MB 写死在 lazy.py。
现在统一在这一个地方定义，每项都带**中文用途说明**，前端「总览 → 体积限制」
直接展示，回答「这个数字到底管什么」。

存 ``setting`` 表（键 ``limits``），启动时读进内存缓存：扫描/写标签解析文件头
是同步代码，没法 await DB，直接读内存即可。单机单用户场景，worker 与 API 在
同一个进程，改完两边都立刻看到。

0 表示不限制（内部用一个极大值代替，避免到处写 if）。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .prefs import get_json, set_json

SETTING_KEY = "limits"

# 每项：默认值 / 单位 / 中文标题 / 用途说明（前端原样展示）
DEFINITIONS: dict[str, dict[str, Any]] = {
    "daily_write_gib": {
        "default": 20.0,
        "unit": "GiB",
        "label": "每日写回配额",
        "description": (
            "一天内写回文件的总字节数上限。写回网盘要把整首歌重新上传"
            "（300 MB 的 WAV 约 4 分钟）；设得太高可能把家用上行打满、"
            "连累同一网络的其它设备。填 0 = 不限制，第二天 0 点自动清零。"
        ),
    },
    "cover_upload_mb": {
        "default": 8.0,
        "unit": "MB",
        "label": "单张封面上限",
        "description": (
            "上传自定义封面时单张图片的大小上限；下载在线封面时也按它拦截，"
            "避免一张超大图把内存和上行吃满。上传后会自动缩放到写入尺寸"
            "（默认 1000 px）。填 0 = 不限制。"
        ),
    },
    "lazy_read_mb": {
        "default": 12.0,
        "unit": "MB",
        "label": "远程读取预算",
        "description": (
            "扫描 / 刮削单个远程文件时，最多用 Range 拉取多少字节。"
            "正常只读文件头，几 MB 就够；遇到超大封面或超长歌词才会触及。"
            "调大能读全但更慢、更占内存。填 0 = 不限制（不建议）。"
        ),
    },
}

_UNLIMITED = 2**63

_state: dict[str, float] = {name: float(meta["default"]) for name, meta in DEFINITIONS.items()}


def get(name: str) -> float:
    """当前配置值；0 = 不限。"""
    return _state.get(name, float(DEFINITIONS[name]["default"]))


def bytes_of(name: str) -> int:
    """换算成字节。0（不限）返回一个极大值，调用方不必到处写 if。"""
    value = get(name)
    if value <= 0:
        return _UNLIMITED
    scale = 1024**3 if DEFINITIONS[name]["unit"] == "GiB" else 1024**2
    return int(value * scale)


def is_unlimited(name: str) -> bool:
    return get(name) <= 0


def apply(values: dict[str, float]) -> None:
    """更新内存缓存（只接受已知键、非负数）。"""
    for name, value in values.items():
        if name in DEFINITIONS and value >= 0:
            _state[name] = float(value)


async def load_from_db(session: AsyncSession) -> None:
    saved = await get_json(session, SETTING_KEY, {})
    if not isinstance(saved, dict):
        return
    clean: dict[str, float] = {}
    for name, raw in saved.items():
        if name in DEFINITIONS and isinstance(raw, (int, float)):
            clean[name] = max(0.0, float(raw))
    apply(clean)


async def save_to_db(session: AsyncSession, values: dict[str, float]) -> list[dict[str, Any]]:
    """校验后写库并立即生效。非法值回落到默认值而不是报错，避免界面卡死。"""
    clean: dict[str, float] = {}
    for name, raw in values.items():
        if name not in DEFINITIONS:
            continue
        try:
            number = float(raw)
        except (TypeError, ValueError):
            number = float(DEFINITIONS[name]["default"])
        clean[name] = max(0.0, number)
    await set_json(session, SETTING_KEY, clean)
    apply(clean)
    return snapshot()


def snapshot() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "label": meta["label"],
            "unit": meta["unit"],
            "description": meta["description"],
            "default": meta["default"],
            "value": _state[name],
        }
        for name, meta in DEFINITIONS.items()
    ]
