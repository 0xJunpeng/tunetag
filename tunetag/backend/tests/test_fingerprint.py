"""指纹解析的单元测试：全部用合成字节，不依赖 ffmpeg 与真实音频。

重点覆盖 P0 实测踩到的两类坑：
1. 窗口必须被音频区终点截断（M4A 的 moov 在 mdat 之后，会因写标签膨胀）
2. 容器前面可能挂着裸 ID3v2（mutagen 写 WAV/AIFF 就是这样）
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.fingerprint import BytesReader, audio_region, fingerprint  # noqa: E402

PAYLOAD = bytes(range(256)) * 40  # 10 KiB，内容可辨


def syncsafe(n: int) -> bytes:
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def mp3(tag_size: int = 100, body: bytes = PAYLOAD) -> bytes:
    frame = b"\xff\xfb\x90\x00"  # MPEG1 L3 128kbps 44.1kHz
    return b"ID3\x04\x00\x00" + syncsafe(tag_size) + b"\x00" * tag_size + frame + body


def flac(cover_len: int = 200, body: bytes = PAYLOAD) -> bytes:
    data = b"fLaC"
    streaminfo = bytes([0x00, 0x00, 0x00, 34]) + b"\x00" * 34  # 非最后一块
    comment = bytes([0x04, 0x00, 0x00, 20]) + b"\x00" * 20
    picture = bytes([0x86, (cover_len >> 16) & 0xFF, (cover_len >> 8) & 0xFF, cover_len & 0xFF])
    return data + streaminfo + comment + picture + b"\x00" * cover_len + body


def mp4(mdat: bytes = PAYLOAD, moov: bytes = b"\x00" * 50) -> bytes:
    def box(name: bytes, payload: bytes) -> bytes:
        return (len(payload) + 8).to_bytes(4, "big") + name + payload

    return box(b"ftyp", b"M4A \x00\x00\x02\x00") + box(b"mdat", mdat) + box(b"moov", moov)


def wav(data: bytes = PAYLOAD) -> bytes:
    fmt = b"fmt " + (16).to_bytes(4, "little") + b"\x00" * 16
    chunk = b"data" + len(data).to_bytes(4, "little") + data
    body = b"WAVE" + fmt + chunk
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def test_mp3_skips_id3_header():
    raw = mp3(tag_size=512)
    start, end, fmt, _ = audio_region(BytesReader(raw))
    assert fmt == "mp3"
    assert start == 10 + 512
    assert end == len(raw)


def test_hash_independent_of_tag_size():
    a = fingerprint(BytesReader(mp3(tag_size=100)))
    b = fingerprint(BytesReader(mp3(tag_size=9000)))
    assert a.audio_hash == b.audio_hash
    # 起点从帧同步算起，所以比 PAYLOAD 多 4 字节帧头
    assert a.bytes_hashed == b.bytes_hashed == len(PAYLOAD) + 4


def test_flac_walks_all_metadata_blocks():
    raw = flac(cover_len=300)
    start, _, fmt, _ = audio_region(BytesReader(raw))
    assert fmt == "flac"
    # 4 字节魔数 + 3 个块（4 字节头）+ 300 字节封面数据
    assert start == 4 + (4 + 34) + (4 + 20) + (4 + 300)


def test_flac_hash_independent_of_cover_size():
    a = fingerprint(BytesReader(flac(cover_len=300)))
    b = fingerprint(BytesReader(flac(cover_len=9000)))
    assert a.audio_hash == b.audio_hash


def test_mp4_window_stops_at_mdat_end():
    raw = mp4()
    start, end, fmt, _ = audio_region(BytesReader(raw))
    assert fmt == "mp4"
    assert end - start == len(PAYLOAD)


def test_mp4_ignores_growing_moov():
    """moov 从 50 字节涨到 6000 字节，指纹必须不变（P0 实际踩到的坑）。"""
    a = fingerprint(BytesReader(mp4(moov=b"\x00" * 50)))
    b = fingerprint(BytesReader(mp4(moov=b"\x00" * 6000)))
    assert a.audio_hash == b.audio_hash


def test_wav_uses_data_chunk_only():
    raw = wav()
    start, end, fmt, _ = audio_region(BytesReader(raw))
    assert fmt == "wav"
    assert end - start == len(PAYLOAD)


def test_leading_id3_before_riff_still_wav():
    """mutagen 写 WAV 会在 RIFF 前插裸 ID3v2，不能被误判成 mp3。"""
    prefix = b"ID3\x04\x00\x00" + syncsafe(200) + b"\x00" * 200
    raw = prefix + wav()
    start, end, fmt, _ = audio_region(BytesReader(raw))
    assert fmt == "wav"
    assert raw[start : start + 8] == PAYLOAD[:8]
    assert end - start == len(PAYLOAD)


def test_unsupported_format_returns_none():
    # WMA（ASF 头）暂不解析音频区
    fp = fingerprint(BytesReader(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11" + b"\x00" * 500))
    assert fp.audio_hash is None
    assert fp.format == "wma"


def test_ape_fixed_header_and_tail_tag():
    """APE：'MAC ' + 版本 + 52 描述符 + 24 头 = 82；尾部 APEv2 不计入。"""
    header = b"MAC \x96\x0f\x00\x00" + b"\x00" * 76
    body = header + PAYLOAD
    start, end, fmt, _ = audio_region(BytesReader(body))
    assert fmt == "ape"
    assert start == 82
    assert end == len(body)

    # APEv2 footer 必须是文件最后 32 字节：签名(8) 版本(4) 标签长度(4) 条目数(4) 标志(4) 保留(8)
    footer = (
        b"APETAGEX"
        + (2000).to_bytes(4, "little")
        + (100).to_bytes(4, "little")
        + (0).to_bytes(4, "little")
        + (0).to_bytes(4, "little")
        + b"\x00" * 8
    )
    with_tag = header + PAYLOAD + b"\x00" * 68 + footer
    assert fingerprint(BytesReader(body)).audio_hash == fingerprint(BytesReader(with_tag)).audio_hash


def test_empty_file():
    fp = fingerprint(BytesReader(b""))
    assert fp.audio_hash is None


def test_hash_matches_manual_sha1():
    raw = mp3(tag_size=64)
    start, _, _, _ = audio_region(BytesReader(raw))
    expected = hashlib.sha1(raw[start : start + 256 * 1024]).hexdigest()
    assert fingerprint(BytesReader(raw)).audio_hash == expected
