"""把「异步 Range 读」适配给「同步解析器」。

问题：``fingerprint()`` 与 ``mutagen`` 都是同步 API，会随机 seek；远程读只能
异步。三种做法里：

- 全量下载 → 300 MB 的 WAV 每首 4 分钟，不可行
- 线程里跑 event loop → 死锁风险高、取消语义乱
- **读到没有的数据就抛 ``NeedRange``，上层补齐后重试** ← 采用这个

预算是硬的：``range_fetch_budget`` 次请求、``max_bytes`` 字节。超了直接放弃
（指纹置 NULL、时长留空），绝不让一个病态文件拖住整轮扫描。
"""

from __future__ import annotations

import io

from .. import limits
from ..core.fingerprint import Reader

# 一次取多少：至少 512 KiB（P0 实测：单次小读的 RTT 成本远高于多传几百 KB），
# 但不要一次拉 4 MiB —— 冷文件首次访问会从对象存储回源，按秒计费也按秒等待。
MIN_FETCH = 512 * 1024
MAX_FETCH = 2 * 1024 * 1024
MAX_BYTES = 12 * 1024 * 1024  # 默认值；实际用 max_bytes()


def max_bytes() -> int:
    """远程读取预算，可在「总览 → 体积限制」里改。0 = 不限。"""
    return limits.bytes_of("lazy_read_mb")


class NeedRange(Exception):
    def __init__(self, start: int, end: int) -> None:
        super().__init__(f"need bytes {start}-{end}")
        self.start = start
        self.end = end


class SegmentedBuffer:
    """只持有若干段字节；命中就返回，不命中抛 NeedRange。"""

    def __init__(self, size: int) -> None:
        self._size = size
        self._segments: list[tuple[int, bytes]] = []
        self.fetched_bytes = 0
        self.requests = 0

    def size(self) -> int:
        return self._size

    def covered(self, start: int, end: int) -> bool:
        for seg_start, data in self._segments:
            if seg_start <= start and end <= seg_start + len(data):
                return True
        return False

    def put(self, start: int, data: bytes) -> None:
        if data:
            self._segments.append((start, data))
            self.fetched_bytes += len(data)
            self.requests += 1

    def read_at(self, offset: int, length: int) -> bytes:
        if offset >= self._size or length <= 0:
            return b""
        end = min(offset + length, self._size)
        for seg_start, data in self._segments:
            if seg_start <= offset and end <= seg_start + len(data):
                base = offset - seg_start
                return data[base : base + (end - offset)]
        # 已经拿到的段可能有重叠，先尽量满足前缀，剩下的交给上层重试
        raise NeedRange(offset, end)

    def plan(self, start: int, end: int) -> tuple[int, int]:
        """把需要的区间扩成一次划算的请求。"""
        aligned = max(0, (start // 65536) * 65536)
        want = max(end - aligned, MIN_FETCH)
        want = min(want, MAX_FETCH, self._size - aligned)
        return aligned, want


class LazyReader:
    """实现 ``fingerprint.Reader`` 协议。"""

    def __init__(self, buf: SegmentedBuffer) -> None:
        self._buf = buf

    def size(self) -> int:
        return self._buf.size()

    def read_at(self, offset: int, length: int) -> bytes:
        return self._buf.read_at(offset, length)


class LazyFile(io.RawIOBase):
    """给 mutagen 的 file-like 门面。

    mutagen 会 ``seek(0, 2)`` 拿长度、再跳着读头部；这里把越界读转成
    ``NeedRange``，由扫描器补数据后**整个重新解析**（mutagen 对象不做复用，
    避免半解析状态污染下一次尝试）。
    """

    def __init__(self, buf: SegmentedBuffer) -> None:
        self._buf = buf
        self._pos = 0

    # mutagen 只用到这几个
    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self._pos = offset
        elif whence == 1:
            self._pos += offset
        else:
            self._pos = self._buf.size() + offset
        self._pos = max(0, self._pos)
        return self._pos

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = min(65536, self._buf.size() - self._pos)
        if size == 0:
            return b""
        data = self._buf.read_at(self._pos, size)
        self._pos += len(data)
        return data

    def readinto(self, b) -> int:  # 有些库会走这条
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)

    def __len__(self) -> int:
        return self._buf.size()
