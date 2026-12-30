"""刮削档案：删库/重新添加网盘后按指纹复用历史成果，避免重复刮削。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.jobs import _select_tracks
from app.memory import (
    library_key,
    memory_key,
    memory_stats,
    restore_library,
    snapshot_track,
)
from app.models import (
    Candidate as CandidateRow,
    Library,
    MemoryHit,
    ScrapeJob,
    Track,
    TrackMemory,
    TrackTag,
    utcnow,
)
from app.scan.scanner import scan_library


def test_library_key_normalizes_root():
    a = Library(name="A", kind="webdav", root="https://Host/dav/", config_json="{}")
    b = Library(name="换了个名字", kind="webdav", root="https://host/dav", config_json="{}")
    assert library_key(a) == library_key(b)


def test_memory_key_prefers_audio_hash():
    assert memory_key(Track(rel_path="A/a.mp3", audio_hash="abc", size=10)) == "ah:abc"
    no_hash = Track(rel_path="A/a.mp3", audio_hash=None, size=10)
    assert memory_key(no_hash).startswith("fn:")
    assert memory_key(Track(rel_path="A/a.mp3", audio_hash=None, size=None)) is None


def _mp3_bytes(seed: int = 1) -> bytes:
    return b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + bytes([seed]) * 4000


@pytest.mark.asyncio
async def test_memory_survives_library_recreate(client, tmp_path):
    """删掉网盘再重新添加：档案还在，扫描后自动回填标签/候选，刮削默认跳过。"""
    root = tmp_path / "music"
    (root / "A").mkdir(parents=True)
    (root / "A" / "one.mp3").write_bytes(_mp3_bytes())
    (root / "A" / "two.mp3").write_bytes(_mp3_bytes(2))

    def payload(name: str) -> dict:
        return {
            "name": name,
            "kind": "local",
            "root": str(root),
        }

    lib = (await client.post("/api/libraries", json=payload("本地"))).json()
    lib_id = lib["id"]
    factory = get_session_factory()

    # --- 首次刮削：人工构造标签与候选（不真的打音源），然后落档 ---
    async with factory() as s:
        library = await s.get(Library, lib_id)
        await scan_library(s, library)
        track = (
            await s.execute(select(Track).where(Track.library_id == lib_id, Track.rel_path == "A/one.mp3"))
        ).scalar_one()
        s.add(TrackTag(track_id=track.id, field="title", value="晴天", origin="file", confidence=1.0))
        s.add(TrackTag(track_id=track.id, field="artists", value="周杰伦", origin="file", confidence=1.0))
        job = ScrapeJob(track_id=track.id, status="success", attempts=1, finished_at=utcnow())
        s.add(job)
        await s.flush()
        cand = {
            "source": "qq",
            "source_id": "001",
            "title": "晴天",
            "artists": ["周杰伦"],
            "album": "叶惠美",
            "score": 0.93,
            "lyrics": "[00:00.00]故事的小黄花",
            "cover_url": "http://example/c.jpg",
        }
        s.add(
            CandidateRow(
                job_id=job.id,
                source="qq",
                source_id="001",
                score=0.93,
                payload=json.dumps(cand, ensure_ascii=False),
                is_chosen=1,
            )
        )
        track.confidence = 0.93
        track.status = "matched"
        await s.commit()
        key = await snapshot_track(s, track, library, applied=True)
        await s.commit()
        assert key is not None
        first_track_id, first_job_id = track.id, job.id

    # 老库升级后的「归档现有成果」：把已经刮过的曲目补进档案
    back = (await client.post("/api/tracks/memory/backfill", json={"library_id": lib_id})).json()
    assert back["archived"] >= 1
    assert "已把" in back["message"]

    stats = (await client.get(f"/api/tracks/memory?library_id={lib_id}")).json()
    assert stats["total"] >= 1
    assert stats["hint"]["count"] >= 1

    # --- 删除资料库：Track/Tag/Candidate 全级联删掉，档案必须留下 ---
    resp = await client.delete(f"/api/libraries/{lib_id}")
    assert resp.status_code == 204
    async with factory() as s:
        assert (await s.get(TrackMemory, key)) is not None
        assert (await s.get(Track, first_track_id)) is None
        assert not (await s.execute(select(TrackTag).where(TrackTag.track_id == first_track_id))).scalars().all()
        assert not (await s.execute(select(CandidateRow).where(CandidateRow.job_id == first_job_id))).scalars().all()

    # --- 重新添加同一个网盘（换名字也应命中） ---
    lib2 = (await client.post("/api/libraries", json=payload("重新添加的网盘"))).json()
    assert lib2["memory_hint"]["count"] >= 1
    lib2_id = lib2["id"]

    async with factory() as s:
        library2 = await s.get(Library, lib2_id)
        await scan_library(s, library2)
        result = await restore_library(s, library2)
        await s.commit()
        assert result["restored"] == 1
        assert result["applied"] == 1
        assert result["with_candidates"] == 1

        restored = (
            await s.execute(select(Track).where(Track.library_id == lib2_id, Track.rel_path == "A/one.mp3"))
        ).scalar_one()
        assert restored.status == "applied"
        assert restored.confidence == 0.93
        tags = {
            t.field: t.value
            for t in (await s.execute(select(TrackTag).where(TrackTag.track_id == restored.id))).scalars().all()
        }
        assert tags["title"] == "晴天" and tags["artists"] == "周杰伦"
        assert (await s.get(MemoryHit, restored.id)) is not None
        other = (
            await s.execute(select(Track).where(Track.library_id == lib2_id, Track.rel_path == "A/two.mp3"))
        ).scalar_one()
        # 批量刮削默认跳过已复用的那首，只挑没刮削过的
        assert [t.id for t in await _select_tracks(s, library2, {"skip_memory": True})] == [other.id]
        assert len(await _select_tracks(s, library2, {"skip_memory": False})) == 2

    detail = (await client.get(f"/api/tracks/{restored.id}")).json()
    assert detail["memory"]["hit"] is True
    assert detail["memory"]["same_library"] is True
    assert detail["memory"]["library_name"] == "本地"
    assert detail["candidates"][0]["title"] == "晴天"
    assert detail["scrape_job_id"] is not None
    lyric = (await client.get(f"/api/tracks/{restored.id}/lyrics")).json()
    assert lyric["source"] in ("file", "candidate") and "故事的小黄花" in (lyric["lyrics"] or "")

    hit_page = (await client.get(f"/api/tracks?library_id={lib2_id}&memory=hit")).json()
    assert hit_page["total"] == 1
    assert hit_page["items"][0]["memory_hit"] is True
    assert hit_page["items"][0]["memory_from"] == "本地"
    assert (await client.get(f"/api/tracks?library_id={lib2_id}&memory=new")).json()["total"] == 1
    assert (await client.get(f"/api/tracks?library_id={lib2_id}&memory=new")).json()["items"][0]["id"] == other.id

    # 已刮削的曲目点刮削会被拦下并给出提示；force 才真正排任务
    skipped = (await client.post(f"/api/tracks/{restored.id}/scrape")).json()
    assert skipped["skipped"] is True and skipped["job_id"] is None
    assert "已" in skipped["message"] and "刮削过" in skipped["message"]
    forced = (await client.post(f"/api/tracks/{restored.id}/scrape?force=true")).json()
    assert forced["job_id"] is not None

    again = (await client.post("/api/tracks/memory/restore", json={"library_id": lib2_id})).json()
    assert again["restored"] == 0
    stats2 = (await client.get(f"/api/tracks/memory?library_id={lib2_id}")).json()
    assert stats2["restored"] >= 1
    assert stats2["restored_by_library"][str(lib2_id)] == 1


@pytest.mark.asyncio
async def test_restore_does_not_overwrite_existing_tags(session):
    """档案只补缺的字段，用户/文件已有的标签不被历史值覆盖。"""
    library = Library(name="本地", kind="local", root="/music", config_json="{}")
    session.add(library)
    await session.commit()
    track = Track(library_id=library.id, rel_path="A/a.mp3", fingerprint="fp", size=1234, audio_hash="h1")
    session.add(track)
    await session.commit()
    session.add(TrackTag(track_id=track.id, field="title", value="晴天", origin="file", confidence=1.0))
    await session.commit()
    await snapshot_track(session, track, library)
    await session.commit()

    # 模拟用户改过标题，再重复恢复
    row = await session.get(TrackTag, (track.id, "title"))
    row.value = "晴天 (Live)"
    await session.commit()
    result = await restore_library(session, library)
    assert result["restored"] == 1
    assert (await session.get(TrackTag, (track.id, "title"))).value == "晴天 (Live)"
    stats = await memory_stats(session, library)
    assert stats["total"] == 1 and stats["restored"] == 1
