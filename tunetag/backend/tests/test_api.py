"""HTTP 层与本地库端到端。

不启动 uvicorn：httpx 的 ASGITransport 直连应用，跑得快也不占端口。
任务队列单独测（见 test_scanner.py），这里只验证「接口契约 + 真实文件扫描」。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import Entry, Library, Track
from app.scan.scanner import scan_library


@pytest.mark.asyncio
async def test_health(client):
    resp = await client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["db"] == "ok"


@pytest.mark.asyncio
async def test_create_local_library(client, music_dir):
    resp = await client.post("/api/libraries", json={"name": "测试库", "kind": "local", "root": str(music_dir)})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["writable"] is True
    assert "range" in body["capabilities"]

    listed = (await client.get("/api/libraries")).json()
    assert len(listed) == 1
    assert listed[0]["id"] == body["id"]

    tree = (await client.get(f"/api/libraries/{body['id']}/tree")).json()
    assert tree["audio_count"] == 0
    assert tree["rel_path"] == ""


@pytest.mark.asyncio
async def test_create_local_library_missing_dir(client, tmp_path):
    resp = await client.post("/api/libraries", json={"name": "空的", "kind": "local", "root": str(tmp_path / "nope")})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "storage.root_missing"


@pytest.mark.asyncio
async def test_webdav_requires_url(client):
    resp = await client.post("/api/libraries", json={"name": "网盘", "kind": "webdav", "root": "not-a-url"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "library.url_invalid"


@pytest.mark.asyncio
async def test_tracks_and_stats_after_scan(session, music_dir):
    library = Library(name="本地", kind="local", root=str(music_dir), config_json="{}")
    session.add(library)
    await session.commit()

    stats = await scan_library(session, library)
    assert stats.tracks_added == 3
    assert stats.audio_seen == 3

    tracks = (await session.execute(select(Track))).scalars().all()
    assert {t.format for t in tracks} >= {"mp3", "flac", "wav"}
    assert all(t.audio_hash for t in tracks), "三种格式都必须解析出指纹"

    entries = (await session.execute(select(Entry))).scalars().all()
    assert {e.rel_path for e in entries if e.kind == "folder"} == {"A", "B"}
    assert {e.rel_path for e in entries if e.kind == "image"} == {"cover.jpg"}


@pytest.mark.asyncio
async def test_scan_twice_is_cheap(session, music_dir):
    library = Library(name="本地", kind="local", root=str(music_dir), config_json="{}")
    session.add(library)
    await session.commit()

    await scan_library(session, library)
    second = await scan_library(session, library)
    assert second.meta_read == 0
    assert second.tracks_added == 0
    assert second.dirs_skipped == 2


@pytest.mark.asyncio
async def test_current_jobs_endpoint(client):
    """「当前任务」入口：路由不能被 /{job_id} 抢走，且返回 active/recent 两段。"""
    resp = await client.get("/api/jobs/current")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["active"] == []
    assert body["recent"] is None


@pytest.mark.asyncio
async def test_current_jobs_endpoint(client):
    """「当前任务」入口：路由不能被 /{job_id} 抢走，且返回 active/recent 两段。"""
    resp = await client.get("/api/jobs/current")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["active"] == []
    assert body["recent"] is None


@pytest.mark.asyncio
async def test_stream_track_supports_range(client, music_dir):
    """播放接口：整首 200、拖动进度 206、越界 416、不存在 404。"""
    from app.db import get_session_factory

    created = (
        await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(music_dir)})
    ).json()
    s = get_session_factory()()
    try:
        library = await s.get(Library, created["id"])
        await scan_library(s, library)
    finally:
        await s.close()

    tracks = (await client.get(f"/api/tracks?library_id={created['id']}")).json()["items"]
    track = next(x for x in tracks if x["format"] == "mp3")
    source = (music_dir / "A" / "one.mp3").read_bytes()

    r = await client.get(f"/api/tracks/{track['id']}/stream")
    assert r.status_code == 200
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["content-type"].startswith("audio/mpeg")
    assert r.content == source

    r = await client.get(f"/api/tracks/{track['id']}/stream", headers={"Range": "bytes=10-29"})
    assert r.status_code == 206
    assert r.headers["content-range"] == f"bytes 10-29/{len(source)}"
    assert r.content == source[10:30]

    r = await client.get(f"/api/tracks/{track['id']}/stream", headers={"Range": "bytes=999999-"})
    assert r.status_code == 416
    assert (await client.get("/api/tracks/999999/stream")).status_code == 404


def test_parse_range_open_ended_is_chunked():
    """开放式 Range 只回 2 MiB 一块，避免网盘整首 25 MB 卡住起播。"""
    from app.api.tracks import OPEN_RANGE_CHUNK, _parse_range

    size = 25 * 1024 * 1024
    assert _parse_range("bytes=0-", size) == (0, OPEN_RANGE_CHUNK - 1)
    assert _parse_range("bytes=1000-", size) == (1000, 1000 + OPEN_RANGE_CHUNK - 1)
    assert _parse_range("bytes=10-29", size) == (10, 29)
    assert _parse_range("bytes=-100", size) == (size - 100, size - 1)
    assert _parse_range(f"bytes={size}-", size) is None


@pytest.mark.asyncio
async def test_lyrics_endpoint_prefers_tag_then_sidecar(client, music_dir):
    """播放器歌词接口：内嵌标签优先，其次同目录 .lrc，都没有返回 null。"""
    from app.db import get_session_factory
    from app.models import TrackTag

    created = (
        await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(music_dir)})
    ).json()
    s = get_session_factory()()
    try:
        library = await s.get(Library, created["id"])
        await scan_library(s, library)
    finally:
        await s.close()

    tracks = (await client.get(f"/api/tracks?library_id={created['id']}")).json()["items"]
    track = next(x for x in tracks if x["format"] == "mp3")
    tid = track["id"]

    assert (await client.get(f"/api/tracks/{tid}/lyrics")).json() == {"lyrics": None, "source": "none"}

    (music_dir / "A" / "one.lrc").write_text("[00:01.00]第一句\n[00:03.00]第二句\n", encoding="utf-8")
    body = (await client.get(f"/api/tracks/{tid}/lyrics")).json()
    assert body["source"] == "sidecar"
    assert "第一句" in body["lyrics"]

    async with get_session_factory()() as s:
        s.add(TrackTag(track_id=tid, field="lyrics", value="[00:00.50]内嵌歌词", origin="file", confidence=1.0))
        await s.commit()
    body = (await client.get(f"/api/tracks/{tid}/lyrics")).json()
    assert body["source"] == "file"
    assert body["lyrics"] == "[00:00.50]内嵌歌词"

    assert (await client.get("/api/tracks/999999/lyrics")).status_code == 404


@pytest.mark.asyncio
async def test_tracks_pagination_and_lossless(client, music_dir):
    """分页与无损筛选都在 DB 层做，total 与页码一致。"""
    from app.db import get_session_factory

    created = (
        await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(music_dir)})
    ).json()
    lib_id = created["id"]
    s = get_session_factory()()
    try:
        library = await s.get(Library, lib_id)
        await scan_library(s, library)
    finally:
        await s.close()

    p1 = (await client.get(f"/api/tracks?library_id={lib_id}&page=1&page_size=2")).json()
    assert p1["total"] == 3 and p1["page"] == 1 and len(p1["items"]) == 2
    p2 = (await client.get(f"/api/tracks?library_id={lib_id}&page=2&page_size=2")).json()
    assert p2["total"] == 3 and p2["page"] == 2 and len(p2["items"]) == 1
    assert {t["id"] for t in p1["items"]}.isdisjoint({t["id"] for t in p2["items"]})

    loss = (await client.get(f"/api/tracks?library_id={lib_id}&lossless=true")).json()
    assert loss["total"] == 2
    assert {t["format"] for t in loss["items"]} == {"flac", "wav"}
