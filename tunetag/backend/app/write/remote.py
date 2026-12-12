"""远程读标签（不下载整文件）。

和扫描读时长共用 ``SegmentedBuffer`` + ``LazyFile`` 那套「缺数据就抛
``NeedRange``」的机制。区别只在于：这里要的是标签，不是时长。

**超预算就返回空**，不抛异常。原因：脏库里相当一部分文件本来就没标签，
query 全部来自文件名（``match/query.py``）；为了一个读不出来的标签把整轮
刮削卡住，损失远大于收益。调用方拿到 ``{}`` 后会走文件名解析。
"""

from __future__ import annotations

from pathlib import Path

from ..config import get_settings
from ..storage.base import StorageAdapter
from ..storage.lazy import max_bytes, LazyFile, NeedRange, SegmentedBuffer
from .tags import driver_for, extract


async def _fill(adapter: StorageAdapter, rel: str, buf: SegmentedBuffer, need: NeedRange) -> bool:
    start, length = buf.plan(need.start, need.end)
    if buf.fetched_bytes + length > max_bytes():
        return False
    try:
        data = await adapter.fetch_range(rel, start, length)
    except Exception:  # noqa: BLE001
        return False
    if not data:
        return False
    buf.put(start, data)
    return True


async def read_tags_remote(adapter: StorageAdapter, rel: str, size: int) -> dict[str, str]:
    if size <= 0:
        return {}
    driver = driver_for(Path(rel))
    if driver is None:
        return {}

    buf = SegmentedBuffer(size)
    try:
        first = await adapter.fetch_range(rel, 0, min(65536, size))
    except Exception:  # noqa: BLE001
        return {}
    if not first:
        return {}
    buf.put(0, first)

    budget = get_settings().range_fetch_budget
    for _ in range(budget):
        try:
            import mutagen

            # 显式按扩展名选类型：mutagen 的自动判断会把「带 ID3 前缀的 WAV」
            # 认成 MP3（P0 结论），用 filename 提示能降低误判概率
            audio = mutagen.File(LazyFile(buf), filename=rel)
            if audio is None:
                return {}
            return extract(audio, driver)
        except NeedRange as need:
            if not await _fill(adapter, rel, buf, need):
                return {}
        except Exception:  # noqa: BLE001 - 坏文件、不支持的容器
            return {}
    return {}
