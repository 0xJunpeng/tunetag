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
