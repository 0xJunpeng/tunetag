"""标签读写与回滚。

用 P0 生成的真实容器样本（正弦波，无标签）跑一遍：写进去、读回来、再回滚。
四个断言各自对应一条产品承诺：

- 写进去能读回来 → 回读校验有意义
- 改标签不改 audio_hash → 移动识别不会失效（D9）
- 回滚后与原标签逐字段一致 → "2 次点击完全还原"
- 小封面拒绝 → 不把占位图当封面写进文件
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from app.core.fingerprint import FileReader, fingerprint
from app.write.tags import TagError, read_cover, read_tags, snapshot, write_tags

SAMPLES = Path(__file__).resolve().parents[2] / "p0" / "fixtures" / "music"
FORMATS = ["plain_440.mp3", "plain_523.flac", "plain_659.m4a", "plain_784.ogg", "plain_880.opus", "plain_988.wav", "plain_1109.aiff"]

VALUES = {
    "title": "晴天",
    "artists": "周杰伦",
    "album": "叶惠美",
    "album_artist": "周杰伦",
    "track_no": "3",
    "disc_no": "1",
    "year": "2003",
    "genre": "华语流行",
    "composer": "周杰伦",
}


def _hash(path: Path) -> str | None:
    with FileReader(path) as reader:
        return fingerprint(reader).audio_hash


@pytest.fixture(scope="module", autouse=True)
def _need_samples():
    if not SAMPLES.exists():
        pytest.skip("缺少 P0 样本，先跑 python p0/fixtures.py")


@pytest.mark.parametrize("name", FORMATS)
def test_write_read_roundtrip(name: str, tmp_path: Path):
    src = tmp_path / name
    shutil.copyfile(SAMPLES / name, src)

    write_tags(src, VALUES)
    got = read_tags(src)

    for key in ("title", "artists", "album", "album_artist", "genre", "composer"):
        assert got.get(key) == VALUES[key], f"{name} {key}: {got.get(key)!r}"


@pytest.mark.parametrize("name", FORMATS)
def test_audio_hash_stable(name: str, tmp_path: Path):
    src = tmp_path / name
    shutil.copyfile(SAMPLES / name, src)
    before = _hash(src)

    write_tags(src, {**VALUES, "lyrics": "[00:00.00]晴天\n[00:05.00]故事的小黄花"})
    after = _hash(src)

    assert before is not None
    assert after == before, f"{name} 改标签后指纹漂移"


@pytest.mark.parametrize("name", FORMATS)
def test_rollback_restores_everything(name: str, tmp_path: Path):
    src = tmp_path / name
    shutil.copyfile(SAMPLES / name, src)
    original = snapshot(src)

    write_tags(src, VALUES)
    assert read_tags(src).get("title") == "晴天"

    # 回滚 = 用快照全量覆盖（快照里没有的字段显式删除）
    write_tags(src, {k: original.tags.get(k) for k in VALUES})
    restored = read_tags(src)

    assert restored == original.tags, f"{name} 回滚后不一致：{restored} != {original.tags}"


def test_delete_field(tmp_path: Path):
    src = tmp_path / "plain_440.mp3"
    shutil.copyfile(SAMPLES / "plain_440.mp3", src)
    write_tags(src, VALUES)
    write_tags(src, {"title": None})
    assert "title" not in read_tags(src)


def test_cover_too_small_rejected(tmp_path: Path):
    from io import BytesIO

    from PIL import Image

    src = tmp_path / "plain_523.flac"
    shutil.copyfile(SAMPLES / "plain_523.flac", src)
    buf = BytesIO()
    Image.new("RGB", (16, 16), (10, 20, 30)).save(buf, format="JPEG")
    with pytest.raises(TagError):
        write_tags(src, {}, cover=buf.getvalue())


def test_cover_roundtrip(tmp_path: Path):
    from io import BytesIO

    from PIL import Image

    src = tmp_path / "plain_523.flac"
    shutil.copyfile(SAMPLES / "plain_523.flac", src)
    buf = BytesIO()
    Image.new("RGB", (600, 600), (200, 30, 40)).save(buf, format="JPEG")
    write_tags(src, VALUES, cover=buf.getvalue())
    cover = read_cover(src)
    assert cover is not None
    assert len(cover[0]) > 1000


def test_lyrics_roundtrip(tmp_path: Path):
    src = tmp_path / "plain_440.mp3"
    shutil.copyfile(SAMPLES / "plain_440.mp3", src)
    text = "[00:01.00]第一行\n[00:05.00]第二行"
    write_tags(src, {"lyrics": text})
    assert "第一行" in (read_tags(src).get("lyrics") or "")


def test_snapshot_shape(tmp_path: Path):
    src = tmp_path / "plain_659.m4a"
    shutil.copyfile(SAMPLES / "plain_659.m4a", src)
    snap = snapshot(src)
    assert snap.format == "mp4"
    assert snap.duration and snap.duration > 2
    assert snap.tags == {}
    assert snap.has_cover is False
