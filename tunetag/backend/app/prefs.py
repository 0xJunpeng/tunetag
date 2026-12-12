"""``setting`` 表的读写封装（JSON 值）。

只解决一件事：把"用户会在 UI 里改、改完立刻生效、跟着库一起备份"的配置
存进库，而不是塞进环境变量或再开一个 JSON 文件。

为什么不用文件：P1 已经有一份 ``data/quota.json``（每日上传配额，逐次自增，
写文件更顺手）。但音源优先级是**配置**不是**计数**，和 ``source_config``
放在同一个库文件里，备份/迁移只需拷一个 ``tunetag.db``。

读路径每次都打库：调用点全在刮削链路里，单曲一次，成本可忽略。加缓存反而
要处理多进程/多实例失效，不值。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Setting, utcnow


async def get_json(session: AsyncSession, key: str, default: Any = None) -> Any:
    row = await session.get(Setting, key)
    if row is None or not row.value:
        return default
    try:
        return json.loads(row.value)
    except json.JSONDecodeError:
        return default


async def set_json(session: AsyncSession, key: str, value: Any) -> None:
    row = await session.get(Setting, key)
    text = json.dumps(value, ensure_ascii=False)
    if row is None:
        session.add(Setting(key=key, value=text, updated_at=utcnow()))
    else:
        row.value = text
        row.updated_at = utcnow()
    await session.flush()


async def delete(session: AsyncSession, key: str) -> None:
    row = await session.get(Setting, key)
    if row is not None:
        await session.delete(row)
        await session.flush()


async def all_json(session: AsyncSession, prefix: str = "") -> dict[str, Any]:
    stmt = select(Setting)
    if prefix:
        stmt = stmt.where(Setting.key.like(prefix + "%"))
    out: dict[str, Any] = {}
    for row in (await session.execute(stmt)).scalars():
        try:
            out[row.key] = json.loads(row.value)
        except json.JSONDecodeError:
            out[row.key] = row.value
    return out
