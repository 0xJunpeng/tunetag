"""后台任务：DB 队列 + 单 worker + 逐条进度。

计划 §7.6 说「不引 Redis，用任务表 + asyncio worker」。这里就是那张表。

为什么是轮询而不是内存队列：扫描任务动辄几分钟，进程重启不该丢任务；
``pending`` 落库后重启能自动捡回来。1 秒轮询对单用户站点没有成本。

**P3 的关键变化：任务不再是一段"跑完就完"的循环，而是一组 ``job_item``。**
一批 300 首里挂 3 首，用户要的是"只重试那 3 首"，不是整批重来——那 3 首之外
的 297 次源请求全是白花的。所以：

- 入队时就把曲目展开成 ``job_item``（pending）；
- 逐条处理，每条单独落状态（success/failed/skipped），失败带 error_code；
- **暂停**：置 ``job.status='paused'``，worker 在每条之间读一次库发现后停下，
  未处理的条目仍留在 pending，随时可续；
- **继续**：置回 ``pending``，worker 接着处理剩下的 pending；
- **重试**：把 failed 的条目改回 pending，``done`` 回退，同一个任务续跑；
- **进程重启**：``running`` 的 job/item 在启动时复位成 ``pending``，自动续跑。

四类任务共用一张 job 表，用 ``options`` 存参数（JSON 文本）：

- ``scan``     ``{force}``
- ``scrape``   ``{track_ids: []}`` 或 ``{dir, status_filter, limit, refresh_tags}``
- ``apply``    ``{items: [{track_id, fields, cover_url, remove_cover}]}``
  或 ``{auto: true, min_confidence, track_ids?, dir?}``（无人值守：worker 内部
  逐首算建议值再写，不在 HTTP 请求里算——300 首算建议值要几十秒）
- ``rollback`` ``{track_id, log_id}``
- ``classify`` ``{moves: [{track_id, from, to}], move_lyrics}``

写回（apply / rollback）之所以也走任务而不是同步 API：一首 300 MB 的 WAV
下载 + 上传是分钟级，HTTP 请求扛不住，前端也没法显示进度。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time

import httpx
from sqlalchemy import func, select, update

from .classify import sync_moved_track
from .db import get_session_factory
from .memory import backfill_library, restore_library, snapshot_track
from .models import Job, JobItem, Library, MemoryHit, Track, utcnow
from .scan.scanner import scan_library
from .scrape.runner import scrape_track, suggest_for_track
from .sources import build_sources
from . import limits
from .storage import create_adapter
from .storage.base import StorageError
from .write.apply import apply_fields, rollback as rollback_track
from .write.covers import load_upload

ACTIVE_STATUSES = ("pending", "running", "paused")


class JobPaused(Exception):
    """控制流异常：任务被用户暂停，不是错误。"""


class JobCancelled(Exception):
    """控制流异常：任务被用户取消。"""


async def fetch_cover(url: str) -> bytes | None:
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return None
            data = resp.content
            if len(data) > limits.bytes_of("cover_upload_mb"):
                return None
            return data
    except httpx.HTTPError:
        return None


class JobRunner:
    def __init__(self, poll_interval: float = 1.0) -> None:
        self.poll_interval = poll_interval
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.current_job_id: int | None = None

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            await self._recover()
            self._task = asyncio.create_task(self._loop(), name="tunetag-job-runner")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _recover(self, factory=None) -> None:
        """上次进程被杀时正在跑的任务复位成 pending，靠 job_item 续跑。

        这一步是"断点续跑"能成立的前提：只靠内存里的循环状态，重启就等于整批丢了。
        另外，条目还没跑完但任务已被标成 success/failed 的（历史版本在收尾中被
        BaseException 打断时会误标），也一并复位——不然这些 pending 条目永远没人跑。
        cancelled 是用户主动取消，不自动复活。
        """
        factory = factory or get_session_factory()
        async with factory() as session:
            await session.execute(update(Job).where(Job.status == "running").values(status="pending"))
            await session.execute(update(JobItem).where(JobItem.status == "running").values(status="pending"))
            await session.execute(
                update(Job)
                .where(
                    Job.status.in_(["success", "failed"]),
                    Job.kind.in_(["apply", "scrape"]),
                    Job.id.in_(select(JobItem.job_id).where(JobItem.status == "pending")),
                )
                .values(status="pending")
            )
            await session.commit()

    async def _loop(self) -> None:
        factory = get_session_factory()
        while not self._stop.is_set():
            try:
                job_id = await self._claim()
                if job_id is None:
                    await asyncio.sleep(self.poll_interval)
                    continue
                await self._run(job_id, factory)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - worker 不能因为一个任务死掉
                await asyncio.sleep(self.poll_interval)

    async def _claim(self) -> int | None:
        """原子领取：先查 id，再带 ``status='pending'`` 条件更新，避免双领。"""
        factory = get_session_factory()
        async with factory() as session:
            job_id = (
                await session.execute(select(Job.id).where(Job.status == "pending").order_by(Job.id).limit(1))
            ).scalar_one_or_none()
            if job_id is None:
                return None
            result = await session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == "pending")
                .values(status="running", started_at=utcnow(), finished_at=None)
            )
            await session.commit()
            return job_id if result.rowcount == 1 else None

    # ---------- 主流程 ----------

    async def _run(self, job_id: int, factory) -> None:  # noqa: ANN001
        self.current_job_id = job_id
        last_push = 0.0
        last_payload: tuple[int, int, str] | None = None

        async with factory() as session:
            job = await session.get(Job, job_id)
            if job is None:
                return
            if job.status == "pending":
                # 直接调 _run（不经 _claim，比如测试或手动续跑）也要进入 running，
                # 否则 finally 的 running→success 判定不成立，任务会永远停在 pending。
                job.status = "running"
                await session.commit()
            library = await session.get(Library, job.library_id) if job.library_id else None
            if library is None:
                job.status = "failed"
                job.error_code = "job.no_library"
                job.error_msg = "任务缺少资料库"
                job.finished_at = utcnow()
                await session.commit()
                return

            async def progress(done: int, total: int, message: str) -> None:
                """进度写库走独立 session。

                扫描器的工作 session 同时在做列目录/读标签的并发 I/O，两个协程
                共用同一个 AsyncSession 会触发 ``Session is already flushing``。
                这里只 UPDATE job 一行，WAL + busy_timeout=5000 足够扛住。
                另外：消息只要变了就立刻推（不受节流），慢网盘列目录时用户
                每秒都能看到「列目录 N · 耗时 Xs」在动，而不是 4/4 卡死。
                """
                nonlocal last_push, last_payload
                payload = (done, max(total, done), message)
                if payload == last_payload:
                    return
                now = time.monotonic()
                if now - last_push < 0.4 and last_payload is not None and message == last_payload[2]:
                    return
                last_push, last_payload = now, payload
                async with factory() as ps:
                    await ps.execute(
                        update(Job)
                        .where(Job.id == job_id)
                        .values(done=done, total=max(total, done), message=message)
                    )
                    await ps.commit()

            async def should_stop() -> bool:
                """扫描期间用户在别的请求里点了取消/暂停，读 DB 里的真实状态。"""
                async with factory() as ps:
                    status = (
                        await ps.execute(select(Job.status).where(Job.id == job_id))
                    ).scalar_one_or_none()
                return status in ("cancelled", "paused")

            try:
                options = json.loads(job.options or "{}")
                if job.kind == "scan":
                    stats = await scan_library(
                        session,
                        library,
                        force=bool(options.get("force")),
                        progress=progress,
                        should_stop=should_stop,
                    )
                    # 被取消/暂停时别把消息改成「扫描完成」，否则用户以为跑完了
                    if not await should_stop():
                        # 扫描收尾按音频指纹回填刮削档案：重新添加同一网盘时，
                        # 之前刮削过的曲目不必再向音源发一遍请求。
                        restored = await restore_library(session, library)
                        # 老版本升级上来的库里已有刮削成果，顺手补进档案
                        await backfill_library(session, library)
                        await session.commit()
                        reused = f"｜已刮削档案复用 {restored['restored']} 首，无需重新刮削" if restored["restored"] else ""
                        job.message = (
                            f"扫描完成｜共 {stats.audio_seen} 首，列目录 {stats.dirs_listed}，"
                            f"读标签 {stats.meta_read}，新增 {stats.tracks_added}{reused}"
                        )
                elif job.kind == "scrape":
                    await self._ensure_items(session, job, library, options, kind="scrape")
                    job.message = await self._run_scrape(session, job, library, options, progress)
                elif job.kind == "apply":
                    await self._ensure_items(session, job, library, options, kind="apply")
                    job.message = await self._run_apply(session, job, library, progress)
                elif job.kind == "rollback":
                    job.message = await self._run_rollback(session, library, options, progress)
                elif job.kind == "classify":
                    await self._ensure_items(session, job, library, options, kind="classify")
                    job.message = await self._run_classify(session, job, library, options, progress)
                else:
                    raise ValueError(f"未知任务类型：{job.kind}")
                if job.status == "running":
                    job.status = "success"
            except JobPaused:
                await session.rollback()
                job = await session.get(Job, job_id)
                if job is not None:
                    job.status = "paused"
                    job.message = f"{job.message or ''}｜已暂停，完成 {job.done}/{job.total}".strip("｜")
                    job.finished_at = None
                await session.commit()
                self.current_job_id = None
                return
            except JobCancelled:
                await session.rollback()
                job = await session.get(Job, job_id)
                if job is not None:
                    job.status = "cancelled"
                    job.finished_at = utcnow()
                await session.commit()
                self.current_job_id = None
                return
            except Exception as exc:  # noqa: BLE001
                await session.rollback()
                job = await session.get(Job, job_id)
                if job is not None:
                    job.status = "failed"
                    job.error_code = "job.failed"
                    job.error_msg = f"{type(exc).__name__}: {exc}"
            except BaseException:
                # SystemExit / CancelledError 等不走 ``except Exception`` 的中断
                # （比如运行环境的删除守卫直接 SystemExit、Ctrl+C 停服务）。
                # 绝不能落进下面的 finally 被误标成 success——留成 pending，
                # 靠 job_item 断点续跑。
                await session.rollback()
                job = await session.get(Job, job_id)
                if job is not None and job.status == "running":
                    job.status = "pending"
                    job.finished_at = None
                    await session.commit()
                raise
            finally:
                # 读 DB 里的真实状态：cancel / pause 是别的 HTTP 请求写的，
                # 主 session 里的 job 对象还是缓存的 "running"，只按它判断会把
                # 用户刚点的「取消」覆盖成 success（真机上踩过）。
                async with factory() as ps:
                    row = (
                        await ps.execute(select(Job.status, Job.message).where(Job.id == job_id))
                    ).first()
                db_status = row[0] if row else None
                db_message = row[1] if row else None
                job = await session.get(Job, job_id)
                if job is not None:
                    if job.status == "running" and db_status == "running":
                        job.status = "success"
                    elif db_status in ("paused", "cancelled", "failed"):
                        job.status = db_status
                        if db_status in ("paused", "cancelled"):
                            label = "已暂停" if db_status == "paused" else "已取消"
                            if label not in (db_message or ""):
                                job.message = f"{label}｜{db_message or ''}".strip("｜")
                    if job.status not in ("paused", "pending"):
                        job.finished_at = job.finished_at or utcnow()
                await session.commit()
            self.current_job_id = None

    # ---------- 条目准备 ----------

    async def _ensure_items(self, session, job: Job, library: Library, options: dict, kind: str) -> list[JobItem]:  # noqa: ANN001
        """任务首次运行时展开步骤；续跑/重试时沿用已有条目。"""
        existing = (
            await session.execute(select(JobItem).where(JobItem.job_id == job.id).order_by(JobItem.id))
        ).scalars().all()
        if existing:
            await self._sync_job_counts(session, job)
            return list(existing)

        payloads: list[dict] = []
        if kind == "scrape":
            tracks = await _select_tracks(session, library, options)
            payloads = [{"track_id": t.id, "auto": False} for t in tracks]
        elif kind == "classify":
            payloads = [
                {
                    "track_id": int(m["track_id"]),
                    "from": str(m["from"]),
                    "to": str(m["to"]),
                }
                for m in (options.get("moves") or [])
                if m.get("track_id") and m.get("from") and m.get("to")
            ]
        else:
            items = options.get("items") or []
            if items:
                payloads = [
                    {
                        "track_id": int(item.get("track_id", 0)),
                        "fields": item.get("fields") or {},
                        "cover_url": item.get("cover_url"),
                        "remove_cover": bool(item.get("remove_cover")),
                        "auto": False,
                    }
                    for item in items
                    if item.get("track_id")
                ]
            else:
                # 无人值守：按已刮削出的置信度挑曲，具体的字段值等到写的那一刻再算
                tracks = await _select_tracks(
                    session,
                    library,
                    {
                        **options,
                        "min_confidence": options.get("min_confidence"),
                        "skip_applied": options.get("skip_applied", True),
                    },
                )
                payloads = [{"track_id": t.id, "auto": True} for t in tracks]

        for payload in payloads:
            session.add(
                JobItem(
                    job_id=job.id,
                    track_id=payload["track_id"],
                    status="pending",
                    payload=json.dumps(payload, ensure_ascii=False),
                )
            )
        job.total = len(payloads)
        job.done = 0
        await session.commit()
        return []

    async def _sync_job_counts(self, session, job: Job) -> None:  # noqa: ANN001
        rows = (
            await session.execute(
                select(JobItem.status, func.count()).where(JobItem.job_id == job.id).group_by(JobItem.status)
            )
        ).all()
        counts = {status: count for status, count in rows}
        job.total = sum(counts.values())
        job.done = sum(counts.get(s, 0) for s in ("success", "failed", "skipped"))

    # ---------- 暂停检查 ----------

    async def _check_control(self, session, job: Job, done: int, total: int, message: str) -> None:  # noqa: ANN001
        """每条之间读一次库：用户可能在上一条耗时几秒的时候就点了暂停。

        读的是自己的行，WAL 下与 worker 的写不冲突；``session.refresh`` 只刷新
        这一个对象，成本可以忽略。
        """
        await session.refresh(job)
        job.done = done
        job.total = max(job.total, total)
        job.message = message
        await session.commit()
        if job.status == "paused":
            raise JobPaused
        if job.status == "cancelled":
            raise JobCancelled

    # ---------- 具体任务 ----------

    async def _pending_items(self, session, job: Job) -> list[JobItem]:  # noqa: ANN001
        return list(
            (
                await session.execute(
                    select(JobItem).where(JobItem.job_id == job.id, JobItem.status == "pending").order_by(JobItem.id)
                )
            )
            .scalars()
            .all()
        )

    async def _mark(self, session, item: JobItem, status: str, error_code: str | None = None, error_msg: str | None = None, extra: dict | None = None) -> None:  # noqa: ANN001
        item.status = status
        item.attempts += 1
        item.error_code = error_code
        item.error_msg = (error_msg or "")[:500] or None
        item.updated_at = utcnow()
        if extra:
            try:
                payload = json.loads(item.payload or "{}")
            except json.JSONDecodeError:
                payload = {}
            payload.update(extra)
            item.payload = json.dumps(payload, ensure_ascii=False)

    async def _run_scrape(self, session, job: Job, library: Library, options: dict, progress) -> str:  # noqa: ANN001
        pending = await self._pending_items(session, job)
        if not pending and job.total == 0:
            return "没有符合条件的曲目"
        only = options.get("sources") or None
        sources = await build_sources(session, only=only, include_disabled=True)
        if not sources:
            return "没有可用的音源（检查音源设置）"
        source_label = " / ".join(src.label for src in sources)
        adapter = create_adapter(library)
        total = job.total
        done = job.done
        matched = 0
        auto = 0
        try:
            for item in pending:
                track = await session.get(Track, item.track_id) if item.track_id else None
                if track is None:
                    await self._mark(session, item, "skipped", "track.missing", "曲目已不存在")
                    done += 1
                    await self._check_control(session, job, done, total, f"已完成 {done}/{total}")
                    continue

                payload = json.loads(item.payload or "{}")
                try:
                    result = await scrape_track(
                        session,
                        library,
                        track,
                        sources,
                        adapter,
                        refresh_tags=bool(options.get("refresh_tags") or payload.get("refresh")),
                    )
                    await self._mark(
                        session,
                        item,
                        "success" if result.status == "matched" else "skipped",
                        None,
                        None,
                        {"score": result.confidence, "bucket": result.bucket, "status": result.status},
                    )
                    if result.status == "matched":
                        matched += 1
                    if result.bucket == "auto":
                        auto += 1
                except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮整批
                    # rollback 会把 ORM 对象全部过期，之后访问属性就是同步 IO
                    # → MissingGreenlet。必须在 rollback 前把主键抓出来。
                    item_id, track_id = item.id, item.track_id
                    await session.rollback()
                    item = await session.get(JobItem, item_id)
                    await self._mark(
                        session, item, "failed", "scrape.failed", f"{type(exc).__name__}: {exc}"
                    )
                    track = await session.get(Track, track_id) if track_id else None
                    if track is not None:
                        track.status = "failed"
                await session.commit()
                # 落刮削档案：删库 / 重新添加网盘后靠它认出「这首已刮削过」
                try:
                    await snapshot_track(session, track, library)
                except Exception:  # noqa: BLE001 - 档案是旁路能力，绝不影响刮削结果
                    pass
                done += 1
                await self._check_control(session, job, done, total, f"已刮 {done}/{total}，命中 {matched}")
        finally:
            await adapter.close()
        # 从 job_item 汇总而不是用局部变量：续跑时局部计数从零开始，会把
        # "暂停前已经命中的那几首"漏掉（实测显示 15/20，实际是 19/20）。
        payloads = (
            await session.execute(select(JobItem.payload).where(JobItem.job_id == job.id))
        ).scalars().all()
        results = []
        for raw in payloads:
            try:
                results.append(json.loads(raw or "{}"))
            except json.JSONDecodeError:
                pass
        matched = sum(1 for r in results if r.get("status") == "matched")
        auto = sum(1 for r in results if r.get("bucket") == "auto")
        job.message = f"音源 {source_label}｜刮削 {done}/{total}：命中 {matched}，可自动 {auto}"
        return job.message

    async def _run_apply(self, session, job: Job, library: Library, progress) -> str:  # noqa: ANN001
        pending = await self._pending_items(session, job)
        if not pending and job.total == 0:
            return "没有要写入的曲目"
        adapter = create_adapter(library)
        total = job.total
        done = job.done
        ok = 0
        failed: list[str] = []
        try:
            for item in pending:
                track = await session.get(Track, item.track_id) if item.track_id else None
                if track is None:
                    await self._mark(session, item, "skipped", "track.missing", "曲目已不存在")
                    done += 1
                    await self._check_control(session, job, done, total, f"已完成 {done}/{total}")
                    continue

                payload = json.loads(item.payload or "{}")
                wrote_ok = False
                try:
                    fields = payload.get("fields") or {}
                    cover_url = payload.get("cover_url")
                    if payload.get("auto"):
                        # 无人值守：此刻才算建议值（刮削之后用户可能又改过阈值/优先级）
                        suggestion = await suggest_for_track(session, track)
                        fields = {
                            name: info["value"]
                            for name, info in suggestion["fields"].items()
                            if info.get("value") and str(info.get("origin", "")).startswith("suggest")
                        }
                        cover_url = await _cover_for_track(session, track)
                        if not fields:
                            await self._mark(session, item, "skipped", "apply.no_fields", "没有可写入的字段")
                            done += 1
                            await self._check_control(session, job, done, total, f"已完成 {done}/{total}")
                            continue

                    cover = None
                    cover_mime = "image/jpeg"
                    uploaded = load_upload(payload.get("cover_upload") or "")
                    if uploaded is not None:
                        # 用户上传的封面：字节已在本地，直接读回，不走网络
                        cover, cover_mime = uploaded
                    else:
                        cover = await fetch_cover(cover_url or "")
                    # 附属文件（.lrc / 目录封面）开关：条目上带了用条目的，
                    # 整批 auto 的开关在 job options 上；都没带 = 跟全局设置走。
                    try:
                        job_options = json.loads(job.options or "{}")
                    except ValueError:
                        job_options = {}
                    result = await apply_fields(
                        session,
                        library,
                        track,
                        dict(fields),
                        mode="write",
                        cover=cover,
                        cover_mime=cover_mime,
                        remove_cover=bool(payload.get("remove_cover")),
                        adapter=adapter,
                        write_lrc=payload.get("write_lrc", job_options.get("write_lrc")),
                        write_folder_cover=payload.get("write_folder_cover", job_options.get("write_folder_cover")),
                    )
                    if result.ok:
                        ok += 1
                        wrote_ok = True
                        await self._mark(session, item, "success", None, None, {"fields": sorted(fields)})
                    else:
                        await self._mark(
                            session, item, "failed", result.error_code, result.error_msg, {"fields": sorted(fields)}
                        )
                        failed.append(f"#{track.id} {result.error_code}")
                except Exception as exc:  # noqa: BLE001
                    # 同上：先抓主键再 rollback，否则访问 item.id 触发 MissingGreenlet
                    item_id, track_id = item.id, item.track_id
                    await session.rollback()
                    item = await session.get(JobItem, item_id)
                    await self._mark(session, item, "failed", "apply.failed", f"{type(exc).__name__}: {exc}")
                    failed.append(f"#{track_id} {type(exc).__name__}")
                await session.commit()
                # 写入成功后的标签就是最终成果，更新档案的 applied_at / 快照
                if wrote_ok:
                    try:
                        await snapshot_track(session, track, library, applied=True)
                    except Exception:  # noqa: BLE001 - 同上，旁路能力
                        pass
                done += 1
                await self._check_control(
                    session, job, done, total, f"已写入 {done}/{total}（成功 {ok}，失败 {len(failed)}）"
                )
        finally:
            await adapter.close()
        msg = f"写入成功 {ok}，失败 {len(failed)}，共 {total}"
        if failed:
            msg += "；" + "；".join(failed[:5])
        return msg

    async def _run_rollback(self, session, library: Library, options: dict, progress) -> str:  # noqa: ANN001
        track = await session.get(Track, int(options.get("track_id", 0)))
        if track is None:
            return "曲目不存在"
        await progress(0, 1, "正在回滚")
        result = await rollback_track(session, library, track, int(options.get("log_id", 0)))
        await session.commit()
        if result.ok:
            return f"已回滚到写入 #{options.get('log_id')}"
        return f"回滚失败：{result.error_code} {result.error_msg}"

    async def _run_classify(self, session, job: Job, library: Library, options: dict, progress) -> str:  # noqa: ANN001
        """按预览确认的计划逐条 MOVE，并同步 Track / Entry 索引。"""
        pending = await self._pending_items(session, job)
        if not pending and job.total == 0:
            return "没有要整理的曲目"
        adapter = create_adapter(library)
        total = job.total
        done = job.done
        moved = 0
        failed: list[str] = []
        try:
            for item in pending:
                item_id, track_id = item.id, item.track_id
                payload = json.loads(item.payload or "{}")
                src, dst = payload.get("from"), payload.get("to")
                track = await session.get(Track, item.track_id) if item.track_id else None
                if track is None or not src or not dst or track.rel_path != src:
                    await self._mark(session, item, "skipped", "classify.stale", "曲目路径已变化")
                    done += 1
                    await self._check_control(session, job, done, total, f"已整理 {done}/{total}")
                    continue
                try:
                    # 目标已存在绝不覆盖（预览之后可能有别的程序放进了文件）
                    try:
                        await adapter.stat(dst)
                        await self._mark(session, item, "skipped", "classify.conflict", "目标已存在")
                        done += 1
                        await self._check_control(session, job, done, total, f"已整理 {done}/{total}（成功 {moved}）")
                        continue
                    except StorageError as exc:
                        if exc.code != "storage.not_found":
                            raise

                    await adapter.move(src, dst, overwrite=False)
                    try:
                        info = await adapter.stat(dst)
                        if info.size:
                            track.size = info.size
                        if info.mtime is not None:
                            track.mtime = info.mtime
                    except StorageError:
                        pass
                    await sync_moved_track(session, library, track, src, dst)

                    lrc_note = ""
                    if options.get("move_lyrics", True):
                        lrc_src, lrc_dst = _replace_ext(src, ".lrc"), _replace_ext(dst, ".lrc")
                        lrc_note = await _move_sidecar_lrc(adapter, lrc_src, lrc_dst)
                    await self._mark(session, item, "success", None, None, {"from": src, "to": dst, "note": lrc_note})
                    moved += 1
                except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮整批
                    await session.rollback()
                    item = await session.get(JobItem, item_id)
                    await self._mark(session, item, "failed", "classify.failed", f"{type(exc).__name__}: {exc}")
                    failed.append(f"#{track_id}")
                await session.commit()
                done += 1
                await self._check_control(
                    session, job, done, total, f"已整理 {done}/{total}（成功 {moved}，失败 {len(failed)}）"
                )
        finally:
            await adapter.close()
        msg = f"分类完成：移动 {moved}，失败 {len(failed)}，共 {total}"
        if failed:
            msg += "；" + "；".join(failed[:5])
        return msg


def _replace_ext(rel: str, ext: str) -> str:
    base, dot, _ = rel.rpartition(".")
    return f"{base if dot else rel}{ext}"


async def _move_sidecar_lrc(adapter, src: str, dst: str) -> str:  # noqa: ANN001
    """顺手移动同名 .lrc，失败不影响主文件，也不覆盖已有歌词。"""
    try:
        await adapter.stat(src)
    except StorageError:
        return ""
    try:
        await adapter.stat(dst)
        return ""
    except StorageError as exc:
        if exc.code != "storage.not_found":
            return ""
    try:
        await adapter.move(src, dst, overwrite=False)
        return "（含 .lrc）"
    except StorageError:
        return ""


async def _cover_for_track(session, track: Track) -> str | None:  # noqa: ANN001
    """自动写入时的封面：取最高分候选的 cover_url。"""
    from .scrape.runner import load_candidates

    cands = await load_candidates(session, track.id)
    for cand in cands:
        if cand.cover_url:
            return cand.cover_url
    return None


async def _select_tracks(session, library: Library, options: dict) -> list[Track]:  # noqa: ANN001
    ids = options.get("track_ids") or []
    if ids:
        rows = (await session.execute(select(Track).where(Track.id.in_([int(x) for x in ids])))).scalars().all()
        by_id = {t.id: t for t in rows}
        out = [by_id[i] for i in ids if i in by_id]
        # 显式给 track_ids 也要过阈值：批量写入的 count 是 SQL 按 confidence
        # 算的，如果这里不筛，job 会多写"用户没勾的那几首"（实测踩过：0.84
        # 的待确认曲目被自动写了）。scrape 任务没有 min_confidence，不受影响。
        if options.get("min_confidence") is not None:
            out = [t for t in out if t.confidence is not None and t.confidence >= float(options["min_confidence"])]
        if options.get("skip_applied"):
            out = [t for t in out if t.status != "applied"]
        if options.get("skip_memory"):
            hit_ids = set((await session.execute(select(MemoryHit.track_id))).scalars().all())
            out = [t for t in out if t.id not in hit_ids]
        return out

    stmt = select(Track).where(Track.library_id == library.id, Track.status != "missing")
    # 已复用刮削档案的曲目默认不进批量刮削队列（用户可在请求里关掉 skip_memory）
    if options.get("skip_memory"):
        stmt = stmt.where(Track.id.not_in(select(MemoryHit.track_id)))
    # 只在写入任务里显式传；刮削任务仍然允许重刮已写入的曲目
    if options.get("skip_applied"):
        stmt = stmt.where(Track.status != "applied")
    if options.get("dir"):
        prefix = str(options["dir"]).rstrip("/") + "/"
        stmt = stmt.where(Track.rel_path.like(prefix + "%"))
    if options.get("status_filter"):
        stmt = stmt.where(Track.status == options["status_filter"])
    if options.get("min_confidence") is not None:
        stmt = stmt.where(
            Track.confidence.is_not(None), Track.confidence >= float(options["min_confidence"])
        )
    limit = int(options.get("limit") or 0)
    if limit:
        stmt = stmt.limit(limit)
    return list((await session.execute(stmt.order_by(Track.rel_path))).scalars().all())


runner = JobRunner()


async def enqueue_scan(session, library_id: int, force: bool = False) -> Job:
    job = Job(kind="scan", library_id=library_id, status="pending", options=json.dumps({"force": force}))
    session.add(job)
    await session.flush()
    return job


async def enqueue(session, kind: str, library_id: int, options: dict) -> Job:
    job = Job(kind=kind, library_id=library_id, status="pending", options=json.dumps(options, ensure_ascii=False))
    session.add(job)
    await session.flush()
    return job


async def job_counts(session, job_id: int) -> dict[str, int]:  # noqa: ANN001
    rows = (
        await session.execute(
            select(JobItem.status, func.count()).where(JobItem.job_id == job_id).group_by(JobItem.status)
        )
    ).all()
    return {status: count for status, count in rows}


async def reset_items(session, job: Job, only_failed: bool = True) -> int:  # noqa: ANN001
    """把失败条目改回 pending，并把任务放回队列。返回重置条数。

    暂停中的任务也能重试：``status`` 直接改回 ``pending``，worker 会重新领取。
    """
    stmt = update(JobItem).where(JobItem.job_id == job.id)
    if only_failed:
        stmt = stmt.where(JobItem.status.in_(("failed", "skipped")))
    else:
        stmt = stmt.where(JobItem.status.in_(("failed", "skipped", "success")))
    result = await session.execute(stmt.values(status="pending", error_code=None, error_msg=None))
    await session.flush()
    counts = await job_counts(session, job.id)
    job.done = sum(counts.get(s, 0) for s in ("success", "failed", "skipped"))
    job.total = max(job.total, sum(counts.values()))
    job.status = "pending"
    job.finished_at = None
    job.error_code = None
    job.error_msg = None
    await session.flush()
    return int(result.rowcount or 0)
