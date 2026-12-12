"""端到端：扫描 → 刮削 → 确认 → 写回 → 回滚，全在本地库上跑。

用 P0 的真实 mp3 样本（3 秒正弦波），配一个假音源。目的不是验证打分
（那是 test_match 的事），而是验证**这条链路本身**不会在中途丢东西：
写进去的字段能读回来、回滚能把文件还原到写之前、指纹不变。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import Library, Track
from app.scan.scanner import scan_library
from app.scrape.runner import scrape_track, suggest_for_track
from app.sources.base import Candidate, TrackQuery
from app.storage import create_adapter
from app.storage.base import CAP_MOVE, CAP_PROPS_MTIME, CAP_PUT, CAP_RANGE
from app.write.apply import apply_fields, rollback
from app.write.tags import read_tags

SAMPLES = Path(__file__).resolve().parents[2] / "p0" / "fixtures" / "music"


class FakeSource:
    """只返回一条固定的、完全匹配的候选。"""

    name = "fake"
    label = "假源"
    capabilities = {"search", "detail"}

    def __init__(self) -> None:
        self.calls = 0

    async def search(self, q: TrackQuery, limit: int = 8) -> list[Candidate]:
        self.calls += 1
        return [
            Candidate(
                source=self.name,
                source_id="1",
                title="演员",
                artists=["薛之谦"],
                album="初学者",
                duration=3.0,
                track_no=2,
                year=2016,
                genre="华语流行",
                lyrics="[00:00.00]简单点",
                cover_url=None,
                field_origin={"title": "search", "artists": "search"},
            )
        ]

    async def detail(self, source_id: str) -> Candidate | None:
        return None

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_full_loop(session, tmp_path):
    if not (SAMPLES / "plain_440.mp3").exists():
        pytest.skip("缺少 P0 样本")

    root = tmp_path / "lib"
    album_dir = root / "薛之谦" / "初学者"
    album_dir.mkdir(parents=True)
    shutil.copyfile(SAMPLES / "plain_440.mp3", album_dir / "薛之谦-演员.mp3")

    library = Library(
        name="测试库",
        kind="local",
        root=str(root),
        config_json="{}",
        capabilities=CAP_RANGE | CAP_PUT | CAP_MOVE | CAP_PROPS_MTIME,
        writable=1,
    )
    session.add(library)
    await session.commit()

    adapter = create_adapter(library)
    try:
        stats = await scan_library(session, library, force=True)
        assert stats.tracks_added == 1

        track = (await session.execute(select(Track))).scalar_one()
        original = read_tags(album_dir / "薛之谦-演员.mp3")

        outcome = await scrape_track(session, library, track, [FakeSource()], adapter)
        await session.commit()
        assert outcome.status == "matched"
        assert outcome.confidence >= 0.86, outcome.notes

        suggestion = await suggest_for_track(session, track)
        values = {
            name: info["value"]
            for name, info in suggestion["fields"].items()
            if info.get("value") and str(info.get("origin", "")).startswith("suggest")
        }
        assert values.get("title") == "演员"
        assert values.get("album") == "初学者"
        # 单条候选也敢写 track_no（多候选冲突时才会放弃）
        assert values.get("track_no") == "2"
        # 歌词来自 top1，不跨候选
        assert values.get("lyrics") == "[00:00.00]简单点"

        # 预览不落盘
        preview = await apply_fields(session, library, track, values, mode="preview")
        assert preview.ok and preview.changed

        result = await apply_fields(session, library, track, values, mode="write", adapter=adapter)
        await session.commit()
        assert result.ok, f"{result.error_code}: {result.error_msg}"

        on_disk = read_tags(album_dir / "薛之谦-演员.mp3")
        assert on_disk["title"] == "演员"
        assert on_disk["album"] == "初学者"
        assert on_disk["lyrics"].startswith("[00:00.00]简单点")

        # 回滚
        rb = await rollback(session, library, track, result.log_id)
        await session.commit()
        assert rb.ok, f"{rb.error_code}: {rb.error_msg}"

        restored = read_tags(album_dir / "薛之谦-演员.mp3")
        assert restored == original, f"回滚后不一致：{restored} != {original}"
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_rollback_deletes_written_lrc(session, tmp_path):
    if not (SAMPLES / "plain_440.mp3").exists():
        pytest.skip("缺少 P0 样本")

    root = tmp_path / "lib2"
    (root / "A").mkdir(parents=True)
    target = root / "A" / "薛之谦-演员.mp3"
    shutil.copyfile(SAMPLES / "plain_440.mp3", target)

    library = Library(
        name="测试库2",
        kind="local",
        root=str(root),
        config_json="{}",
        capabilities=CAP_RANGE | CAP_PUT | CAP_MOVE | CAP_PROPS_MTIME,
        writable=1,
    )
    session.add(library)
    await session.commit()
    adapter = create_adapter(library)
    try:
        await scan_library(session, library, force=True)
        track = (await session.execute(select(Track))).scalar_one()
        result = await apply_fields(
            session, library, track, {"lyrics": "[00:01.00]测试歌词"}, mode="write", adapter=adapter
        )
        await session.commit()
        assert result.ok
        lrc = root / "A" / "薛之谦-演员.lrc"
        assert lrc.exists()

        rb = await rollback(session, library, track, result.log_id)
        await session.commit()
        assert rb.ok
        assert not lrc.exists(), "回滚应该删掉本次写入的 .lrc"
    finally:
        await adapter.close()


def test_candidate_payload_roundtrip():
    """候选要能原样存进 DB 再读回（payload 是 JSON 文本）。"""
    from app.scrape.runner import candidate_from_payload

    cand = Candidate(
        source="netease",
        source_id="123",
        title="演员",
        artists=["薛之谦"],
        album="初学者",
        duration=261.2,
        track_no=4,
        year=2016,
        lyrics="[00:00.00]x",
        field_origin={"title": "detail"},
        score=0.97,
    )
    payload = json.loads(json.dumps(cand.as_row(), ensure_ascii=False))
    back = candidate_from_payload(payload)
    assert back.source == cand.source
    assert back.artists == cand.artists
    assert back.duration == cand.duration
    assert back.value_of("artists") == "薛之谦"
