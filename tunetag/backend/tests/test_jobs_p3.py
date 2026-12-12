"""P3：批量任务的逐条状态、暂停续跑、失败重试、进程重启恢复。

不用真实音源，也不起 HTTP 服务——直接驱动 worker 的 ``_run``，把"暂停"
做成确定性的：任务在跑第一条之前就被标成 paused，worker 在第一条结束后的
控制点读到这个状态并停下。不靠 sleep 赌时序。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.jobs import JobRunner, enqueue, job_counts, reset_items
from app.match import AUTO
from app.models import Base, Job, JobItem, Library, Track, utcnow
from app.scan.scanner import scan_library
from app.sources.base import Candidate, TrackQuery
from app.storage.base import CAP_MOVE, CAP_PROPS_MTIME, CAP_PUT, CAP_RANGE
from app.write.tags import read_tags

SAMPLES = Path(__file__).resolve().parents[2] / "p0" / "fixtures" / "music"
pytestmark = pytest.mark.skipif(
    not (SAMPLES / "plain_440.mp3").is_file(), reason="缺少 P0 测试样本（p0/fixtures/music）"
)


class FakeSource:
    name = "fake"
    label = "假源"
    capabilities = {"search", "detail"}

    def __init__(self, fail_for: str | None = None) -> None:
        self.fail_for = fail_for

    async def search(self, q: TrackQuery, limit: int = 8) -> list[Candidate]:
        if self.fail_for and self.fail_for in q.text:
            raise RuntimeError("模拟音源故障")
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
                lyrics="[00:00.00]简单点",
                field_origin={"title": "search", "album": "search"},
                score=0.97,
            )
        ]

    async def detail(self, source_id: str) -> Candidate | None:
        return None

    async def close(self) -> None:
        return None


@pytest_asyncio.fixture
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/jobs.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    root = tmp_path / "lib"
    for folder, name in (("A", "薛之谦-演员.mp3"), ("B", "薛之谦-演员.mp3")):
        d = root / folder
        d.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SAMPLES / "plain_440.mp3", d / name)

    library = Library(
        name="任务测试库",
        kind="local",
        root=str(root),
        config_json="{}",
        capabilities=CAP_RANGE | CAP_PUT | CAP_MOVE | CAP_PROPS_MTIME,
        writable=1,
    )
    async with factory() as session:
        session.add(library)
        await session.commit()
        await scan_library(session, library, force=True)
        tracks = list((await session.execute(select(Track).order_by(Track.id))).scalars().all())

    yield factory, library, tracks, root

    await engine.dispose()


@pytest.mark.asyncio
async def test_scrape_job_creates_items_and_advances(env, monkeypatch):
    factory, library, tracks, _ = env

    async def fake_sources(session, **kwargs):
        return [FakeSource(**kwargs.get('fake_args', {}))]

    monkeypatch.setattr("app.jobs.build_sources", fake_sources)
    async with factory() as session:
        job = await enqueue(
            session, "scrape", library.id, {"track_ids": [t.id for t in tracks]}
        )
        await session.commit()

    runner = JobRunner()
    async with factory() as session:
        await runner._run(job.id, factory)
    async with factory() as session:
        job = await session.get(Job, job.id)
        assert job.status == "success", f"{job.error_msg}"
        assert job.done == job.total == 2
        counts = await job_counts(session, job.id)
        assert counts["success"] == 2, counts
        items = (await session.execute(select(JobItem))).scalars().all()
        assert len(items) == 2
        assert all(i.status == "success" for i in items)
        assert all(i.attempts == 1 for i in items)
        for track in (await session.execute(select(Track))).scalars():
            assert track.status == "matched"
            assert track.confidence is not None


@pytest.mark.asyncio
async def test_pause_resume_keeps_pending_items(env, monkeypatch):
    """暂停后未处理的条目必须还是 pending——这正是"续跑"能成立的前提。"""
    factory, library, tracks, _ = env

    async def fake_sources(session, **kwargs):
        return [FakeSource(**kwargs.get('fake_args', {}))]

    monkeypatch.setattr("app.jobs.build_sources", fake_sources)
    async with factory() as session:
        job = await enqueue(session, "scrape", library.id, {"track_ids": [t.id for t in tracks]})
        await session.commit()
        # 在 worker 开始前就置暂停：第一条处理后的控制点会读到它
        job.status = "paused"
        await session.commit()

    runner = JobRunner()
    async with factory() as session:
        await runner._run(job.id, factory)

    async with factory() as session:
        job = await session.get(Job, job.id)
        assert job.status == "paused"
        assert job.done == 1
        counts = await job_counts(session, job.id)
        assert counts.get("pending") == 1, counts
        item_ids = [i.id for i in (await session.execute(select(JobItem))).scalars()]

    # 续跑：同一个任务重新入队，不能重复生成条目
    async with factory() as session:
        job = await session.get(Job, job.id)
        job.status = "pending"
        await session.commit()
    async with factory() as session:
        await runner._run(job.id, factory)

    async with factory() as session:
        job = await session.get(Job, job.id)
        assert job.status == "success"
        counts = await job_counts(session, job.id)
        assert counts.get("success") == 2, counts
        assert not counts.get("pending")
        new_ids = [i.id for i in (await session.execute(select(JobItem))).scalars()]
        assert new_ids == item_ids, "续跑不能重建条目，否则已成功的那首会被重刮"


@pytest.mark.asyncio
async def test_retry_only_failed_items(env, monkeypatch):
    factory, library, tracks, _ = env

    async def fake_sources(session, **kwargs):
        return [FakeSource(**kwargs.get('fake_args', {}))]

    monkeypatch.setattr("app.jobs.build_sources", fake_sources)
    async with factory() as session:
        job = await enqueue(session, "scrape", library.id, {"track_ids": [t.id for t in tracks]})
        await session.commit()

    runner = JobRunner()
    async with factory() as session:
        await runner._run(job.id, factory)

    # 人为制造一条失败（模拟音源某次抽风）
    async with factory() as session:
        items = list((await session.execute(select(JobItem).order_by(JobItem.id))).scalars())
        items[0].status = "failed"
        items[0].error_code = "scrape.failed"
        items[0].attempts = 1
        await session.commit()
        failed_id = items[0].id

    async with factory() as session:
        job = await session.get(Job, job.id)
        job.status = "failed"
        reset = await reset_items(session, job, only_failed=True)
        await session.commit()
        assert reset == 1
        assert job.status == "pending"

    async with factory() as session:
        await runner._run(job.id, factory)

    async with factory() as session:
        counts = await job_counts(session, job.id)
        assert counts.get("success") == 2 and not counts.get("failed"), counts
        item = await session.get(JobItem, failed_id)
        assert item.attempts == 2
        assert item.error_code is None


@pytest.mark.asyncio
async def test_apply_job_writes_and_records_summary(env):
    """写入走同一套条目状态机；payload 里留下写了哪些字段，便于事后审计。"""
    factory, library, tracks, root = env
    async with factory() as session:
        job = await enqueue(
            session,
            "apply",
            library.id,
            {"items": [{"track_id": tracks[0].id, "fields": {"album": "叶惠美"}, "cover_url": None}]},
        )
        await session.commit()

    runner = JobRunner()
    async with factory() as session:
        await runner._run(job.id, factory)

    async with factory() as session:
        job = await session.get(Job, job.id)
        assert job.status == "success", f"{job.error_msg}"
        counts = await job_counts(session, job.id)
        assert counts.get("success") == 1, counts
        item = (await session.execute(select(JobItem))).scalar_one()
        payload = json.loads(item.payload)
        assert payload["fields"] == ["album"]

    target = root / "A" / "薛之谦-演员.mp3"
    assert read_tags(target)["album"] == "叶惠美"


@pytest.mark.asyncio
async def test_restart_recovers_running_job_and_items(env, monkeypatch):
    """进程被杀后，running 的 job/item 复位成 pending，靠 job_item 续跑。"""
    factory, library, tracks, _ = env
    async with factory() as session:
        job = await enqueue(session, "scrape", library.id, {"track_ids": [t.id for t in tracks]})
        await session.commit()
        session.add(
            JobItem(
                job_id=job.id,
                track_id=tracks[0].id,
                status="running",
                payload=json.dumps({"track_id": tracks[0].id}),
            )
        )
        job.status = "running"
        await session.commit()

    monkeypatch.setattr("app.jobs.get_session_factory", lambda: factory)
    runner = JobRunner()
    await runner._recover()

    async with factory() as session:
        job = await session.get(Job, job.id)
        assert job.status == "pending"
        item = (await session.execute(select(JobItem))).scalar_one()
        assert item.status == "pending"


@pytest.mark.asyncio
async def test_explicit_ids_still_respect_min_confidence(env):
    """显式 track_ids 也必须过阈值，否则 API 报 19 首、worker 写 20 首。"""
    from app.jobs import _select_tracks

    factory, library, tracks, _ = env
    async with factory() as session:
        # 重新查出来再改：fixture 里的 Track 对象已经 detach 了，
        # 改 detached 对象再 commit 什么也不会写进库。
        rows = list((await session.execute(select(Track).order_by(Track.id))).scalars())
        rows[0].confidence = 0.94
        rows[1].confidence = 0.84
        await session.commit()
        picked = await _select_tracks(
            session,
            library,
            {"track_ids": [t.id for t in tracks], "min_confidence": 0.86},
        )
        assert [t.id for t in picked] == [tracks[0].id]


@pytest.mark.asyncio
async def test_explicit_ids_still_respect_min_confidence(env):
    """显式 track_ids 也必须过阈值，否则 API 报 19 首、worker 写 20 首。"""
    from app.jobs import _select_tracks

    factory, library, tracks, _ = env
    async with factory() as session:
        # 重新查出来再改：fixture 里的 Track 对象已经 detach 了，
        # 改 detached 对象再 commit 什么也不会写进库。
        rows = list((await session.execute(select(Track).order_by(Track.id))).scalars())
        rows[0].confidence = 0.94
        rows[1].confidence = 0.84
        await session.commit()
        picked = await _select_tracks(
            session,
            library,
            {"track_ids": [t.id for t in tracks], "min_confidence": 0.86},
        )
        assert [t.id for t in picked] == [tracks[0].id]


@pytest.mark.asyncio
async def test_build_sources_explicit_only_overrides_disabled(session):
    """用户在批次里点名 QQ，就不能因为设置页里关过 QQ 而静默跑空。"""
    from app.models import SourceConfig
    from app.sources import build_sources

    session.add(
        SourceConfig(name="netease", enabled=0, priority=10, rate_limit=3.0),
    )
    session.add(SourceConfig(name="qq", enabled=1, priority=20, rate_limit=3.0))
    await session.commit()

    explicit = await build_sources(session, only=["netease"], include_disabled=True)
    assert [s.name for s in explicit] == ["netease"]

    implicit = await build_sources(session, only=["netease"])
    assert implicit == []

    both = await build_sources(session, only=["qq", "netease"], include_disabled=True)
    assert [s.name for s in both] == ["netease", "qq"]  # 按 priority 排


@pytest.mark.asyncio
async def test_select_tracks_skips_applied_only_for_apply(env):
    from app.jobs import _select_tracks

    factory, library, tracks, _ = env
    async with factory() as session:
        rows = list((await session.execute(select(Track).order_by(Track.id))).scalars())
        rows[0].status = "applied"
        rows[0].confidence = 0.95
        rows[1].status = "matched"
        rows[1].confidence = 0.95
        await session.commit()

        ids = [t.id for t in rows]
        scrape_pick = await _select_tracks(session, library, {"track_ids": ids})
        assert {t.id for t in scrape_pick} == set(ids), "刮削要能重刮已写入的曲目"

        apply_pick = await _select_tracks(
            session, library, {"track_ids": ids, "min_confidence": 0.6, "skip_applied": True}
        )
        assert [t.id for t in apply_pick] == [rows[1].id], "一键写入不应重写已写过的曲目"


@pytest.mark.asyncio
async def test_build_sources_explicit_only_overrides_disabled(session):
    """用户在批次里点名 QQ，就不能因为设置页里关过 QQ 而静默跑空。"""
    from app.models import SourceConfig
    from app.sources import build_sources

    session.add(
        SourceConfig(name="netease", enabled=0, priority=10, rate_limit=3.0),
    )
    session.add(SourceConfig(name="qq", enabled=1, priority=20, rate_limit=3.0))
    await session.commit()

    explicit = await build_sources(session, only=["netease"], include_disabled=True)
    assert [s.name for s in explicit] == ["netease"]

    implicit = await build_sources(session, only=["netease"])
    assert implicit == []

    both = await build_sources(session, only=["qq", "netease"], include_disabled=True)
    assert [s.name for s in both] == ["netease", "qq"]  # 按 priority 排


@pytest.mark.asyncio
async def test_select_tracks_skips_applied_only_for_apply(env):
    from app.jobs import _select_tracks

    factory, library, tracks, _ = env
    async with factory() as session:
        rows = list((await session.execute(select(Track).order_by(Track.id))).scalars())
        rows[0].status = "applied"
        rows[0].confidence = 0.95
        rows[1].status = "matched"
        rows[1].confidence = 0.95
        await session.commit()

        ids = [t.id for t in rows]
        scrape_pick = await _select_tracks(session, library, {"track_ids": ids})
        assert {t.id for t in scrape_pick} == set(ids), "刮削要能重刮已写入的曲目"

        apply_pick = await _select_tracks(
            session, library, {"track_ids": ids, "min_confidence": 0.6, "skip_applied": True}
        )
        assert [t.id for t in apply_pick] == [rows[1].id], "一键写入不应重写已写过的曲目"


@pytest.mark.asyncio
async def test_run_leaves_pending_on_base_exception(env, monkeypatch):
    """SystemExit / CancelledError 这类 BaseException 打断任务时，绝不能假标 success。

    真实事故：运行环境的删除守卫在清理临时目录时直接 SystemExit，worker 的
    ``except Exception`` 拦不住，finally 把 running 改成了 success——重启后
    剩下的 pending 条目永远没人跑。
    """
    from app import jobs as jobs_mod
    from app.jobs import JobRunner

    factory, library, _tracks, _ = env
    async with factory() as session:
        job = Job(kind="rollback", library_id=library.id, status="pending", total=1,
                  options=json.dumps({"track_id": _tracks[0].id}))
        session.add(job)
        await session.commit()
        job_id = job.id

    async def boom(*args, **kwargs):
        raise SystemExit(1)

    monkeypatch.setattr(jobs_mod, "rollback_track", boom)
    runner = JobRunner()
    with pytest.raises(SystemExit):
        await runner._run(job_id, factory)

    async with factory() as session:
        j = await session.get(Job, job_id)
        assert j.status == "pending", "被打断的任务要留 pending 续跑，不能标 success"
        assert j.finished_at is None


@pytest.mark.asyncio
async def test_recover_resurrects_success_job_with_pending_items(env):
    """条目没跑完但任务已标 success 的（历史 bug 遗留），重启后要复活续跑。"""
    from app.jobs import JobRunner

    factory, library, tracks, _ = env
    async with factory() as session:
        job = Job(kind="apply", library_id=library.id, status="success", total=2, done=1, options="{}")
        session.add(job)
        await session.flush()
        session.add(JobItem(job_id=job.id, track_id=tracks[0].id, status="success"))
        session.add(JobItem(job_id=job.id, track_id=tracks[1].id, status="pending"))
        await session.commit()
        job_id = job.id

    await JobRunner()._recover(factory)
    async with factory() as session:
        j = await session.get(Job, job_id)
        assert j.status == "pending", "还有 pending 条目的 success 任务要复位续跑"
