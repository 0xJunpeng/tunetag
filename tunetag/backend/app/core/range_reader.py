"""带预读窗口的远程 Reader。

P0 实盘测出来的问题：一次 ``fingerprint()`` 会触发 7~8 次 Range 请求
（读 16 字节魔数、读 10 字节 ID3 头、扫 64 KiB 帧同步、再读 256 KiB 音频区），
26 MB 的 FLAC 上耗时 1.7 s，远超「远程读标签 ≤ 400 ms」的验收线。

根因不是带宽，是**往返次数**。修法：一次多取一点，后面都命中本地窗口。

窗口大小的取舍：512 KiB 覆盖「头部标签 + 帧同步扫描 + 音频区前半」，
在 4G 网络上多花约 1 秒下载，但省掉 6 次 RTT；后续 scan 阶段共享同一
窗口时收益更大。实测见 p0/scan_probe.py。
"""

from __future__ import annotations

from typing import Callable

DEFAULT_WINDOW = 512 * 1024


class CachingRangeReader:
    """只缓存一个窗口。扫描场景是顺序小读，单窗口足够，不必做 LRU。"""

    def __init__(
        self,
        fetch: Callable[[int, int], bytes],
        size: int,
        window: int = DEFAULT_WINDOW,
    ) -> None:
        self._fetch = fetch
        self._size = size
        self._window = window
        self._start = 0
        self._buf = b""
        self.requests = 0
        self.bytes_fetched = 0

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        if offset >= self._size or length <= 0:
            return b""

        end = offset + length
        if self._buf and self._start <= offset and end <= self._start + len(self._buf):
            base = offset - self._start
            return self._buf[base : base + length]

        want = max(length, self._window)
        want = min(want, self._size - offset)
        data = self._fetch(offset, want)
        self.requests += 1
        self.bytes_fetched += len(data)
        self._start = offset
        self._buf = data
        return data[:length]
