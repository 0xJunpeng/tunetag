"""音乐信息里改文件名：真实移动、.lrc 跟随、索引同步、冲突与非法输入。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.classify import normalize_filename
from app.db import get_session_factory
from app.models import Entry, Library, Track
from app.scan.scanner import scan_library


def test_normalize_filename_keeps_extension_and_blocks_bad_input():
    assert normalize_filename("晴天", "散/a.flac") == "晴天.flac"
    assert normalize_filename("晴天.mp3", "散/a.flac") == "晴天.flac"  # 扩展名统一按原文件
    assert normalize_filename("晴天.FLAC", "散/a.flac") == "晴天.flac"
    assert normalize_filename("Mr. Children", "散/a.mp3") == "Mr. Children.mp3"
    assert normalize_filename(" 周杰伦 - 晴天 ", "散/a.mp3") == "周杰伦 - 晴天.mp3"
    for bad in ("", "..", "../逃出去", "周杰伦/晴天", "a\\b", "CON", "  ", "*"):
        with pytest.raises(ValueError):
            normalize_filename(bad, "散/a.mp3")


@pytest.mark.asyncio
async def test_rename_from_track_detail(client, tmp_path):
    root = tmp_path / "music"
    (root / "周杰伦").mkdir(parents=True)
    a = root / "周杰伦" / "a.mp3"
    a.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)
    a.with_suffix(".lrc").write_text("[00:00.00]一句\n")
    (root / "周杰伦" / "东风破.mp3").write_bytes(
        b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x02" * 4000
    )

    lib = (await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(root)})).json()
    lib_id = lib["id"]
    factory = get_session_factory()
    async with factory() as s:
        library = await s.get(Library, lib_id)
        await scan_library(s, library)
        track = (await s.execute(select(Track).where(Track.rel_path == "周杰伦/a.mp3"))).scalar_one()
        tid = track.id
        await s.commit()

    detail = (await client.get(f"/api/tracks/{tid}")).json()
    assert detail["name"] == "a.mp3" and detail["library"]["can_move"] is True

    res = (await client.post(f"/api/tracks/{tid}/rename", json={"filename": "晴天"})).json()
    assert res["ok"] and res["changed"] and res["name"] == "晴天.mp3"
    assert res["rel_path"] == "周杰伦/晴天.mp3"
    assert "含 .lrc" in (res.get("note") or "")

    assert (root / "周杰伦" / "晴天.mp3").exists()
    assert (root / "周杰伦" / "晴天.lrc").exists()
    assert not a.exists() and not a.with_suffix(".lrc").exists()
    assert (root / "周杰伦" / "东风破.mp3").read_bytes() != b""

    detail = (await client.get(f"/api/tracks/{tid}")).json()
    assert detail["name"] == "晴天.mp3" and detail["rel_path"] == "周杰伦/晴天.mp3"
    async with factory() as s:
        paths = {t.rel_path for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()}
        entries = {e.rel_path for e in (await s.execute(select(Entry).where(Entry.library_id == lib_id))).scalars().all()}
        assert "周杰伦/晴天.mp3" in paths and "周杰伦/a.mp3" not in paths
        assert "周杰伦/晴天.mp3" in entries and "周杰伦/a.mp3" not in entries

    # 目标已存在：不覆盖，且不改动原文件
    conflict = await client.post(f"/api/tracks/{tid}/rename", json={"filename": "东风破"})
    assert conflict.status_code == 400
    assert conflict.json()["detail"]["code"] == "rename.conflict"
    assert (root / "周杰伦" / "东风破.mp3").read_bytes() != b""
    assert (root / "周杰伦" / "晴天.mp3").exists()

    # 非法文件名（路径穿越 / 只留空格）
    for bad in ("../逃出去", "CON", "  "):
        r = await client.post(f"/api/tracks/{tid}/rename", json={"filename": bad})
        assert r.status_code == 400
        assert r.json()["detail"]["code"] == "rename.invalid"

    # 同名输入 = 无操作
    same = (await client.post(f"/api/tracks/{tid}/rename", json={"filename": "晴天.mp3"})).json()
    assert same["changed"] is False
    assert (root / "周杰伦" / "晴天.mp3").exists()
