"""P4：总览/日志/备份接口与错误文案。"""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_health_has_worker_and_data_writable(client):
    r = await client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "worker_job" in body and "data_writable" in body


@pytest.mark.asyncio
async def test_log_csv_has_bom_and_header(client):
    r = await client.get("/api/logs/export.csv")
    assert r.status_code == 200
    assert r.content.startswith(b"\xef\xbb\xbf")
    assert "时间" in r.text and "写入字段" in r.text
    assert 'filename="tunetag-apply-log.csv"' in r.headers["content-disposition"]


@pytest.mark.asyncio
async def test_backup_is_a_valid_sqlite_snapshot(client):
    r = await client.get("/api/backup")
    assert r.status_code == 200
    assert r.content[:16].startswith(b"SQLite format 3")
    info = (await client.get("/api/backup/info")).json()
    assert "secret.key" in info["hint"]


@pytest.mark.asyncio
async def test_validation_error_is_human_readable(client):
    r = await client.post("/api/tracks/batch-apply", json={"min_confidence": "不是数字"})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert detail["code"] == "bad_request"
    assert "参数" in detail["message"]
    assert "loc" not in detail["message"]


@pytest.mark.asyncio
async def test_priority_shape(client):
    body = (await client.get("/api/sources/priority")).json()
    assert set(body["matrix"]["sources"]) == {"netease", "qq", "qishui", "spotify"}
    assert body["custom"] is False


@pytest.mark.asyncio
async def test_unknown_source_shows_chinese_message(client):
    r = await client.get("/api/sources/not-a-source/test")
    # 这条路由是 POST；GET 会落到 405，同样应该给人话而不是堆栈
    assert r.status_code in (404, 405)
    msg = r.json()["detail"]["message"]
    assert "没有" in msg or "不支持" in msg or "找不到" in msg


@pytest.mark.asyncio
async def test_batch_scrape_rejects_unknown_source(client):
    r = await client.post(
        "/api/tracks/batch-scrape", json={"library_id": 1, "sources": ["not-a-source"]}
    )
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "source.unknown"


@pytest.mark.asyncio
async def test_batch_scrape_rejects_unknown_source(client):
    r = await client.post(
        "/api/tracks/batch-scrape", json={"library_id": 1, "sources": ["not-a-source"]}
    )
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "source.unknown"
