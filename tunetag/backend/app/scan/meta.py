"""读一个音频文件的元数据：格式 / 时长 / 码率 / 指纹。

所有存储共用一条路径——本地也是「Range 读」，只是每次读都不花钱。
这样 P2 的写回链路和 P1 的扫描链路只有一份实现要维护。

预算见 ``storage/lazy.py``：最多 8 次请求 / 8 MiB。超预算的文件照样入
库（格式靠魔数认得出来），只是 ``duration`` 为空、``audio_hash`` 为 NULL。
这不是失败，是**明确的降级**，UI 上要能区分。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from ..config import get_settings
from ..core.fingerprint import detect_format, fingerprint
from ..storage.base import StorageAdapter
from ..storage.lazy import max_bytes, LazyFile, LazyReader, NeedRange, SegmentedBuffer


@dataclass(slots=True)
class AudioMeta:
    format: str
    duration: float | None = None
    bitrate: int | None = None
    sample_rate: int | None = None
    channels: int | None = None
    audio_hash: str | None = None
    audio_hash_bytes: int | None = None
    audio_start: int | None = None
    match_by: str = "none"
    notes: list[str] | None = None
    bytes_read: int = 0
    requests: int = 0


async def _fill(adapter: StorageAdapter, rel: str, buf: SegmentedBuffer, need: NeedRange) -> bool:
    start, length = buf.plan(need.start, need.end)
    if buf.fetched_bytes + length > max_bytes():
        return False
    try:
        data = await adapter.fetch_range(rel, start, length)
    except Exception:  # noqa: BLE001 - 单文件读失败不能拖垮整轮扫描
        return False
    if not data:
        return False
    buf.put(start, data)
    return True


def _flac_streaminfo(buf: SegmentedBuffer) -> AudioMeta | None:
    """FLAC 的时长/采样率直接读 STREAMINFO，不用 mutagen。

    实盘教训：这批 FLAC 内嵌了几 MB 的封面，mutagen 会把整个 PICTURE 块读完，
    8 MiB 的读取预算直接被打爆，425 个文件里 14 个时长拿不到。而时长本来就
    在 STREAMINFO 里——34 字节，第一步就取到了。
    """
    try:
        head = buf.read_at(0, 42)
    except NeedRange:
        return None
    if len(head) < 42 or head[:4] != b"fLaC":
        return None
    block = head[4:8]
    if block[0] & 0x7F != 0:  # 第一个块必须是 STREAMINFO
        return None
    data = head[8:42]
    sample_rate = (data[10] << 12) | (data[11] << 4) | (data[12] >> 4)
    channels = ((data[12] >> 1) & 0x07) + 1
    total_samples = ((data[13] & 0x0F) << 32) | (data[14] << 24) | (data[15] << 16) | (data[16] << 8) | data[17]
    if not sample_rate:
        return None
    duration = round(total_samples / sample_rate, 3) if total_samples else None
    bitrate = int(buf.size() * 8 / duration) if duration else None
    return AudioMeta(format="flac", duration=duration, bitrate=bitrate, sample_rate=sample_rate, channels=channels)


def _probe_mutagen(buf: SegmentedBuffer, rel: str):
    """每次都用全新的 file 对象：mutagen 半解析状态不可复用。"""
    import mutagen

    return mutagen.File(LazyFile(buf), filename=rel)


async def read_audio_meta(adapter: StorageAdapter, rel: str, size: int) -> AudioMeta:
    settings = get_settings()
    budget = settings.range_fetch_budget

    if size <= 0:
        return AudioMeta(format="unknown", notes=["空文件"])

    buf = SegmentedBuffer(size)
    # 首读 64 KiB：魔数、ID3 头、FLAC 元数据块、WAV 头都在这个范围
    try:
        first = await adapter.fetch_range(rel, 0, min(65536, size))
    except Exception as exc:  # noqa: BLE001
        return AudioMeta(format="unknown", notes=[f"读取失败：{type(exc).__name__}"])
    if not first:
        return AudioMeta(format="unknown", notes=["读取失败"])
    buf.put(0, first)

    meta = AudioMeta(format=detect_format(first))

    # 1) 指纹（纯 Python 解析，不需要 mutagen）
    fp = None
    for _ in range(budget):
        try:
            fp = fingerprint(LazyReader(buf))
            break
        except NeedRange as need:
            if not await _fill(adapter, rel, buf, need):
                break
        except OSError as exc:
            meta.notes = [f"指纹解析失败：{exc}"]
            break

    if fp is not None:
        meta.format = fp.format or meta.format
        meta.audio_hash = fp.audio_hash
        meta.audio_hash_bytes = fp.bytes_hashed
        meta.audio_start = fp.audio_start
        meta.match_by = "audio_hash" if fp.audio_hash else "weak"
        if fp.audio_hash is None and fp.reason not in ("ok", ""):
            meta.notes = [fp.reason]

    # 2) 时长/码率
    if meta.format == "flac":
        fast = _flac_streaminfo(buf)
        if fast is not None:
            meta.duration = fast.duration
            meta.bitrate = fast.bitrate
            meta.sample_rate = fast.sample_rate
            meta.channels = fast.channels
            meta.bytes_read = buf.fetched_bytes
            meta.requests = buf.requests
            return meta

    for _ in range(budget):
        try:
            audio = await asyncio.to_thread(_probe_mutagen, buf, rel)
            if audio is not None and getattr(audio, "info", None) is not None:
                info = audio.info
                meta.duration = round(float(getattr(info, "length", 0.0)), 3) or None
                meta.bitrate = int(getattr(info, "bitrate", 0)) or None
                meta.sample_rate = int(getattr(info, "sample_rate", 0)) or None
                meta.channels = int(getattr(info, "channels", 0)) or None
                if meta.format in ("unknown", ""):
                    meta.format = type(audio).__name__.lower()
            break
        except NeedRange as need:
            if not await _fill(adapter, rel, buf, need):
                meta.notes = (meta.notes or []) + ["超出读取预算，时长未知"]
                break
        except Exception as exc:  # noqa: BLE001 - mutagen 对坏文件抛的异常类型很杂
            meta.notes = (meta.notes or []) + [f"读时长失败：{type(exc).__name__}"]
            break

    meta.bytes_read = buf.fetched_bytes
    meta.requests = buf.requests
    return meta
