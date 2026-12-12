"""音频指纹：定位音频数据起点，计算 ``audio_hash``。

对应开发计划 §7.2.1 与 ADR D9：

    audio_hash = sha1( file[audio_start : audio_start + 262144] )

为什么必须从 ``audio_start`` 开始：写标签会改变文件长度（ID3v2 在头部、
ID3v1/APEv2 在尾部）。如果按文件比例取切片，写入一次标签指纹就漂移，
移动识别立刻失效；如果取文件头，取到的全是标签本身，同目录共用封面的
文件会大面积撞车。

本模块刻意零第三方依赖：P0 验证脚本和 P1 扫描器共用同一份实现，
远程场景只替换 ``Reader``，逻辑不分叉。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

SLICE_BYTES = 256 * 1024
"""参与哈希的字节数。太短会在 VBR 开头静音段撞车，太长则远程 Range 代价上升。"""


@runtime_checkable
class Reader(Protocol):
    """随机读抽象。本地文件、WebDAV RangeFile 都实现它。"""

    def size(self) -> int: ...

    def read_at(self, offset: int, length: int) -> bytes: ...


class FileReader:
    """本地文件实现的 Reader。"""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = os.fspath(path)
        self._size = os.path.getsize(self.path)
        self._fh = open(self.path, "rb")

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        if offset < 0 or length <= 0 or offset >= self._size:
            return b""
        self._fh.seek(offset)
        return self._fh.read(length)

    def close(self) -> None:
        self._fh.close()

    def __enter__(self) -> "FileReader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class BytesReader:
    """内存实现，测试与样本构造时用。"""

    def __init__(self, data: bytes) -> None:
        self._data = data

    def size(self) -> int:
        return len(self._data)

    def read_at(self, offset: int, length: int) -> bytes:
        return self._data[offset : offset + length]


# --------------------------------------------------------------------------
# 结果
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Fingerprint:
    """一次指纹计算的完整结果。

    ``audio_hash`` 为 None 时表示该格式未解析出音频起点，调用方必须退回
    ``(size, duration)`` 弱配对，并在 ``track.match_by`` 记 ``weak``。
    """

    audio_hash: str | None
    bytes_hashed: int
    audio_start: int | None
    audio_end: int | None
    format: str
    reason: str

    @property
    def method(self) -> str:
        return "audio_hash" if self.audio_hash else "none"


# --------------------------------------------------------------------------
# 格式探测
# --------------------------------------------------------------------------

_MAGIC = (
    (b"ID3", "mp3"),
    (b"fLaC", "flac"),
    (b"OggS", "ogg"),
    (b"RIFF", "wav"),
    (b"FORM", "aiff"),
    (b"MAC ", "ape"),
    (b"DSD ", "dsf"),
    (b"wvpk", "wv"),
    (b"\x30\x26\xb2\x75\x8e\x66\xcf\x11", "wma"),
)


def detect_format(head: bytes) -> str:
    """按魔数判断容器格式；判断不出再看 MP4 box 结构。"""
    for magic, name in _MAGIC:
        if head.startswith(magic):
            return name
    if len(head) >= 12 and head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"skip"):
        return "mp4"
    return "unknown"


# --------------------------------------------------------------------------
# 各格式 audio_start
# --------------------------------------------------------------------------


def _mp3_start(reader: Reader) -> int | None:
    """跳过 ID3v2（含扩展头、padding、footer），扫到第一个有效帧同步。

    ID3v2.4 允许尾部 footer（flag 0x10），此时标签区 = 10 + size + 10。
    """
    head = reader.read_at(0, 10)
    if len(head) < 10 or not head.startswith(b"ID3"):
        return None
    flags = head[5]
    size = _syncsafe(head[6:10])
    if size is None:
        return None
    pos = 10 + size + (10 if flags & 0x10 else 0)

    # 帧同步扫描：0xFF 后跟 0xE0 掩码，且 bitrate/samplerate 索引合法
    window = reader.read_at(pos, 64 * 1024)
    for i in range(len(window) - 3):
        b0, b1, b2 = window[i], window[i + 1], window[i + 2]
        if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
            continue
        version = (b1 >> 3) & 0x03
        layer = (b1 >> 1) & 0x03
        bitrate = (b2 >> 4) & 0x0F
        samplerate = (b2 >> 2) & 0x03
        if version == 1 or layer == 0 or bitrate in (0, 0x0F) or samplerate == 3:
            continue
        return pos + i
    return None


def _flac_start(reader: Reader) -> int | None:
    """遍历元数据块链直到 last-block 标志位。

    常见错误是"跳 4 + 34 字节就完事"——那只是 STREAMINFO，后面还有
    VORBIS_COMMENT / PICTURE / PADDING，一旦嵌入封面起点就跑偏。
    """
    pos = 4  # 跳过 fLaC
    while True:
        header = reader.read_at(pos, 4)
        if len(header) < 4:
            return None
        is_last = bool(header[0] & 0x80)
        length = int.from_bytes(header[1:4], "big")
        pos += 4 + length
        if is_last:
            return pos
        if length == 0 and not is_last:
            return None  # 异常文件，别死循环


def _mp4_start(reader: Reader) -> int | None:
    """walk 顶层 box 找 mdat。注意 64 位 largesize（size==1）与 size==0（到文件尾）。"""
    pos = 0
    total = reader.size()
    while pos + 8 <= total:
        header = reader.read_at(pos, 16)
        if len(header) < 8:
            return None
        size = int.from_bytes(header[0:4], "big")
        box = header[4:8]
        header_len = 8
        if size == 1:
            if len(header) < 16:
                return None
            size = int.from_bytes(header[8:16], "big")
            header_len = 16
        elif size == 0:
            size = total - pos
        if size < header_len:
            return None
        if box == b"mdat":
            return pos + header_len
        pos += size
    return None


def _ogg_start(reader: Reader) -> int | None:
    """跳过标识/注释/编码设置页，落到第一个音频 page 的 payload。"""
    header_magics = (b"\x01vorbis", b"\x03vorbis", b"\x05vorbis", b"OpusHead", b"OpusTags")
    pos = 0
    total = reader.size()
    pages_seen = 0
    while pos + 27 <= total and pages_seen < 8:
        hdr = reader.read_at(pos, 27)
        if len(hdr) < 27 or not hdr.startswith(b"OggS"):
            return None
        nsegs = hdr[26]
        seg_table = reader.read_at(pos + 27, nsegs)
        if len(seg_table) < nsegs:
            return None
        payload = pos + 27 + nsegs
        body_len = sum(seg_table)
        magic = reader.read_at(payload, 8)
        if any(magic.startswith(m) for m in header_magics):
            pos = payload + body_len
            pages_seen += 1
            continue
        return payload
    return None


def _riff_start(reader: Reader) -> int | None:
    """WAV：RIFF chunk 遍历，找 data（chunk 长度奇数要补 1 字节）。"""
    pos = 12  # 'RIFF' + size + 'WAVE'
    total = reader.size()
    while pos + 8 <= total:
        hdr = reader.read_at(pos, 8)
        if len(hdr) < 8:
            return None
        cid = hdr[0:4]
        size = int.from_bytes(hdr[4:8], "little")
        if cid == b"data":
            return pos + 8
        pos += 8 + size + (size & 1)
    return None


def _aiff_start(reader: Reader) -> int | None:
    """AIFF：找 SSND，其内容前 8 字节是 offset/blocksize，不是音频。"""
    pos = 12
    total = reader.size()
    while pos + 8 <= total:
        hdr = reader.read_at(pos, 8)
        if len(hdr) < 8:
            return None
        cid = hdr[0:4]
        size = int.from_bytes(hdr[4:8], "big")
        if cid == b"SSND":
            return pos + 16
        pos += 8 + size + (size & 1)
    return None


def _ape_start(reader: Reader) -> int | None:
    """Monkey's Audio：'MAC ' + 版本(2) + 描述符(52) + 头(24) = 82。

    v3.98 之前的版本结构不同（没有 52 字节描述符），这里按版本判断。
    尾部 APEv2 标签由 ``_tail_end`` 扣掉；标签改写是原位等长替换，
    实测 29 MB 真实文件写标签前后 hash 一致。
    """
    head = reader.read_at(0, 8)
    if len(head) < 8 or not head.startswith(b"MAC "):
        return None
    version = int.from_bytes(head[4:6], "little")
    start = 4 + 2 + (52 if version >= 3980 else 0) + 24
    return start if start < reader.size() else None


_PARSERS = {
    "mp3": _mp3_start,
    "flac": _flac_start,
    "mp4": _mp4_start,
    "ogg": _ogg_start,
    "wav": _riff_start,
    "aiff": _aiff_start,
    "ape": _ape_start,
}

_KNOWN_UNSUPPORTED = {"dsf", "wv", "wma"}


def _syncsafe(raw: bytes) -> int | None:
    """ID3v2 长度字段：每字节只用低 7 位。"""
    if len(raw) != 4 or any(b & 0x80 for b in raw):
        return None
    return (raw[0] << 21) | (raw[1] << 14) | (raw[2] << 7) | raw[3]


# --------------------------------------------------------------------------
# 音频区终点
#
# 只看起点是不够的：切片还要在「音频数据结束」处截断。否则短文件的
# 256 KiB 窗口会越过音频区，把紧随其后的 moov（M4A）、ID3v1、APEv2
# 一起算进哈希——那些恰恰是写标签会长大的部分，指纹照样会漂移。
# 真实案例：3 秒 m4a 嵌入封面后 moov 从 1.2 KB 涨到 18 KB，命中窗口内。
# --------------------------------------------------------------------------


def _tail_end(reader: Reader, start: int) -> int:
    """减去尾部标签：ID3v1（末 128B）、APEv2（footer 带 size）。"""
    end = reader.size()
    if end - start <= 128:
        return end
    if reader.read_at(end - 128, 3) == b"TAG":
        end -= 128
    if end - start > 32 and reader.read_at(end - 32, 8) == b"APETAGEX":
        footer = reader.read_at(end - 32, 32)
        tag_size = int.from_bytes(footer[12:16], "little")
        if 32 <= tag_size < end - start:
            end -= tag_size
    return end


class OffsetReader:
    """窗口视图：把「跳过前置标签后的容器」当成一个从 0 开始的文件。

    现实里存在 ``ID3v2 标签 + RIFF/FORM 容器`` 的布局（mutagen 写 WAV/AIFF
    就是这样干的），必须能剥掉前缀再解析，否则整个文件会被误判成 mp3。
    """

    def __init__(self, inner: Reader, base: int) -> None:
        self._inner = inner
        self._base = base
        self._size = inner.size() - base

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        return self._inner.read_at(self._base + offset, length)


def _leading_tag(reader: Reader) -> int:
    """返回前置 ID3v2 的字节长度；没有则 0。"""
    head = reader.read_at(0, 10)
    if not head.startswith(b"ID3"):
        return 0
    size = _syncsafe(head[6:10])
    if size is None:
        return 0
    total = 10 + size + (10 if head[5] & 0x10 else 0)
    nxt = reader.read_at(total, 12)
    if nxt[:4] in (b"RIFF", b"FORM", b"fLaC", b"OggS"):
        return total
    return 0


def audio_region(reader: Reader) -> tuple[int | None, int | None, str, str]:
    """返回 (start, end, format, reason)。end 为音频数据结束偏移（不含尾标签）。"""
    base = _leading_tag(reader)
    view: Reader = OffsetReader(reader, base) if base else reader

    head = view.read_at(0, 16)
    if not head:
        return None, None, "unknown", "空文件"
    fmt = detect_format(head)
    if fmt in _KNOWN_UNSUPPORTED:
        return None, None, fmt, f"{fmt} 暂不解析音频区（ADR D9，P3 补齐）"

    parser = _PARSERS.get(fmt)
    if parser is None:
        return None, None, fmt, "未知容器格式"

    if fmt == "mp4":
        start = _mp4_start(view)
        if start is None:
            return None, None, fmt, "解析失败：未找到 mdat"
        # mdat 之后的 moov 会因写标签而膨胀，必须排除
        header = view.read_at(start - 8, 8)
        box_size = int.from_bytes(header[0:4], "big")
        end = start - 8 + box_size if box_size > 8 else view.size()
        return start + base, min(end, view.size()) + base, fmt, "ok"

    if fmt == "wav":
        start = _riff_start(view)
        if start is None:
            return None, None, fmt, "解析失败：未找到 data 块"
        size = int.from_bytes(view.read_at(start - 4, 4), "little")
        return start + base, min(start + size, view.size()) + base, fmt, "ok"

    if fmt == "aiff":
        start = _aiff_start(view)
        if start is None:
            return None, None, fmt, "解析失败：未找到 SSND"
        size = int.from_bytes(view.read_at(start - 12, 4), "big")
        return start + base, min(start - 8 + size, view.size()) + base, fmt, "ok"

    start = parser(view)
    if start is None:
        return None, None, fmt, "解析失败：未找到音频数据起点"
    if start >= view.size():
        return None, None, fmt, "解析结果越界"
    end = _tail_end(view, start) if fmt in ("mp3", "ape") else view.size()
    return start + base, end + base, fmt, "ok"


# --------------------------------------------------------------------------
# 对外入口
# --------------------------------------------------------------------------


def audio_start(reader: Reader) -> tuple[int | None, str, str]:
    """兼容接口：只要起点。新代码用 ``audio_region`` 拿完整区间。"""
    start, _end, fmt, reason = audio_region(reader)
    return start, fmt, reason


def fingerprint(reader: Reader) -> Fingerprint:
    """计算 audio_hash。任何异常都不抛出，统一降级为 None。"""
    try:
        start, end, fmt, reason = audio_region(reader)
        if start is None or end is None:
            return Fingerprint(None, 0, start, None, fmt, reason)
        want = min(SLICE_BYTES, end - start)
        if want <= 0:
            return Fingerprint(None, 0, start, end, fmt, "音频区为空")
        chunk = reader.read_at(start, want)
        if not chunk:
            return Fingerprint(None, 0, start, end, fmt, "读取结果为空")
        digest = hashlib.sha1(chunk).hexdigest()
        return Fingerprint(digest, len(chunk), start, end, fmt, "ok")
    except OSError as exc:  # 磁盘/网络读失败不应中断扫描
        return Fingerprint(None, 0, None, None, "unknown", f"读取失败: {exc}")


def fingerprint_path(path: str | os.PathLike[str]) -> Fingerprint:
    with FileReader(path) as reader:
        return fingerprint(reader)
