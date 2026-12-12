"""音源注册表。

插件化的最小实现：加一个源 = 加一个模块 + 在 ``REGISTRY`` 里挂一行。
核心流程（刮削任务、匹配、写回）只认 ``SourceAdapter`` 协议，不认识具体源。

凭据同样落 ``source_config.credentials``，AES-GCM 加密后存（与 WebDAV 同一套
``core.crypto``）。目前只有"cookie"一种：
- 网易云：``{"cookie": "MUSIC_U=..."}``，有了能拿高清封面
- QQ：``{"cookie": "..."}``，匿名也能用，cookie 只是降低被风控概率
"""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.crypto import decrypt, encrypt
from ..models import SourceConfig
from .base import (
    FIELDS,
    FIELD_LABELS,
    LIST_SEP,
    AuthExpired,
    Candidate,
    RateLimited,
    SourceAdapter,
    SourceError,
    SourceUnavailable,
    TrackQuery,
    join_list,
    split_list,
)
from .netease import NeteaseSource
from .qishui import QishuiSource
from .qq import QQSource
from .spotify import SpotifySource

REGISTRY: dict[str, type] = {
    "netease": NeteaseSource,
    "qq": QQSource,
    "qishui": QishuiSource,
    "spotify": SpotifySource,
}

DEFAULT_QPS = {"netease": 3.0, "qq": 3.0, "qishui": 2.0, "spotify": 3.0}
DEFAULT_PRIORITY = {"netease": 10, "qq": 20, "qishui": 40, "spotify": 30}

__all__ = [
    "FIELDS",
    "FIELD_LABELS",
    "LIST_SEP",
    "REGISTRY",
    "AuthExpired",
    "Candidate",
    "RateLimited",
    "SourceAdapter",
    "SourceError",
    "SourceUnavailable",
    "TrackQuery",
    "build_sources",
    "decrypt_credentials",
    "ensure_defaults",
    "join_list",
    "split_list",
    "source_info",
]


def decrypt_credentials(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        text = decrypt(raw)
    except Exception:  # noqa: BLE001 - 换过 secret 的老凭据当作没配
        return {}
    try:
        data = json.loads(text or "{}")
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def encrypt_credentials(data: dict) -> str:
    return encrypt(json.dumps(data, ensure_ascii=False))


async def ensure_defaults(session: AsyncSession) -> None:
    """首次启动把注册表里的源写进表，UI 才有东西可开关。

    ``DEFAULT_ENABLED = False`` 的源（汽水：要自建代理）首次写入时就是关闭的。
    这不是"藏着功能"——是避免用户开箱后看到一条永远失败的源，以为整站坏了。
    """
    existing = {row.name for row in (await session.execute(select(SourceConfig))).scalars()}
    changed = False
    for name, cls in REGISTRY.items():
        if name in existing:
            continue
        session.add(
            SourceConfig(
                name=name,
                enabled=1 if getattr(cls, "DEFAULT_ENABLED", True) else 0,
                priority=DEFAULT_PRIORITY.get(name, 100),
                rate_limit=DEFAULT_QPS.get(name, 3.0),
            )
        )
        changed = True
    if changed:
        await session.commit()


def _make(cls: type, creds: dict):  # noqa: ANN001, ANN202
    """构造适配器：优先走 ``from_credentials``（多字段凭据），否则退到 cookie。"""
    factory = getattr(cls, "from_credentials", None)
    if callable(factory):
        return factory(creds)
    try:
        return cls(cookie=str(creds.get("cookie") or ""))
    except TypeError:  # 源不接 cookie 就直接构造
        return cls()


def source_info(row: SourceConfig | None, name: str) -> dict:
    cls = REGISTRY[name]
    return {
        "name": name,
        "label": getattr(cls, "label", name),
        "capabilities": sorted(getattr(cls, "capabilities", set())),
        "enabled": bool(row.enabled) if row else True,
        "priority": row.priority if row else DEFAULT_PRIORITY.get(name, 100),
        "rate_limit": row.rate_limit if row else DEFAULT_QPS.get(name, 3.0),
        "has_credentials": bool(row and row.credentials),
        # UI 靠这张表渲染凭据表单，加一个源不用改前端
        "credential_fields": getattr(cls, "credential_fields", [{"name": "cookie", "label": "Cookie", "secret": True}]),
        "credential_names": list(decrypt_credentials(row.credentials if row else None).keys()),
    }


async def build_sources(
    session: AsyncSession,
    only: list[str] | None = None,
    include_disabled: bool = False,
) -> list[SourceAdapter]:
    """按 DB 配置构造源，按 priority 升序返回（小 = 优先）。

    ``only`` 给了显式名单时，名单就是本次任务的授权——即使那个源在设置页里
    被关掉也要用。否则用户"指定 QQ 刮这一批"会因为他上周关过 QQ 而静默跑空，
    这种结果最难排查。
    """
    rows = {row.name: row for row in (await session.execute(select(SourceConfig))).scalars()}
    out: list[tuple[int, SourceAdapter]] = []
    for name, cls in REGISTRY.items():
        if only and name not in only:
            continue
        row = rows.get(name)
        if row is not None and not row.enabled and not (include_disabled and only):
            continue
        creds = decrypt_credentials(row.credentials if row else None)
        out.append((row.priority if row else DEFAULT_PRIORITY.get(name, 100), _make(cls, creds)))
    out.sort(key=lambda item: item[0])
    return [adapter for _, adapter in out]
