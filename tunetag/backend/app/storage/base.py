"""存储适配层的公共契约。

计划 §7.1 定义的是异步 Protocol。这里额外补三样实现必需的东西：

1. ``EntryInfo``：一次目录列举的最小单元，字段对齐 PROPFIND 能拿到的信息。
2. ``Capabilities``：**必须靠真实请求探测**，不能看响应头。P0 实测 123pan
   不返回 ``Accept-Ranges``，但 Range 请求正常返回 206（见 §9.2）。
3. 只有 ``fetch_range`` 没有 ``open_reader``：指纹与 mutagen 都是**同步**接口，
   而远程读是异步的。与其包一层假同步，不如让上层「读缺了就抛 NeedRange」，
   由 async 扫描器补齐后重试——见 ``storage/lazy.py``。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ..core.fingerprint import Reader

# 能力位
CAP_RANGE = 1 << 0
CAP_PUT = 1 << 1
CAP_MOVE = 1 << 2
CAP_PROPS_MTIME = 1 << 3
CAP_DELETE = 1 << 4
CAP_MKCOL = 1 << 5

CAP_NAMES = {
    CAP_RANGE: "range",
    CAP_PUT: "put",
    CAP_MOVE: "move",
    CAP_PROPS_MTIME: "props_mtime",
    CAP_DELETE: "delete",
    CAP_MKCOL: "mkcol",
}


@dataclass(slots=True)
class EntryInfo:
    rel_path: str
    name: str
    is_dir: bool
    size: int = 0
    mtime: float | None = None


@dataclass
class Capabilities:
    bits: int = 0
    mtime_precision: float = 0.0
    notes: list[str] = field(default_factory=list)

    def has(self, cap: int) -> bool:
        return bool(self.bits & cap)

    @property
    def writable(self) -> bool:
        return self.has(CAP_PUT)

    def as_dict(self) -> dict:
        return {
            "capabilities": sorted(name for bit, name in CAP_NAMES.items() if self.has(bit)),
            "writable": self.writable,
            "mtime_precision": self.mtime_precision,
            "notes": self.notes,
        }


class StorageError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@runtime_checkable
class StorageAdapter(Protocol):
    kind: str

    async def test(self) -> Capabilities: ...

    async def list_dir(self, rel: str) -> list[EntryInfo]: ...

    async def stat(self, rel: str) -> EntryInfo: ...

    async def fetch_range(self, rel: str, start: int, length: int) -> bytes: ...

    async def download(self, rel: str, dest) -> None: ...

    async def upload(self, src, rel: str) -> None: ...

    async def move(self, src: str, dst: str, *, overwrite: bool = True) -> None: ...

    async def close(self) -> None: ...


def merge_capabilities(old_bits: int, fresh: Capabilities, probed_write: bool) -> int:
    """合并新旧能力位。

    写能力只能靠真实 PUT/MOVE 探测出来（``write=True``）。而"测连通性"这种
    轻量操作不应该把已知的写能力抹掉——P1 之后真有库因为点了一次「测试」
    就从「可写」变成「只读」。
    """
    if probed_write:
        return fresh.bits
    return fresh.bits | (old_bits & (CAP_PUT | CAP_MOVE))


async def gather_limited(coros, limit: int):
    """有界并发：直接用 gather 会把 8 改成 400 个并发连接。"""
    sem = asyncio.Semaphore(max(1, limit))

    async def _run(coro):
        async with sem:
            return await coro

    return await asyncio.gather(*(_run(c) for c in coros))
