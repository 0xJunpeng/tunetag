"""任务查询、SSE 进度、以及 P3 的暂停/继续/取消/重试。

状态机（只有 worker 会把任务从 ``pending`` 领走）：

```
pending ──claim──> running ──完成──> success
   ↑                  ├──出错──> failed
   │                  ├──用户暂停──> paused ──resume──> pending
   │                  └──用户取消──> cancelled
   └──retry（把 failed/skipped 条目改回 pending）
```

**暂停不是立刻生效**：worker 在每条之间读一次库，所以最长会等当前这一首写完
（单曲 5 秒左右）。宁可这样，也不做"中途强杀"——写文件被中断会留下半截标签。
"""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, get_session_factory
from ..jobs import ACTIVE_STATUSES, job_counts, reset_items
from ..models import Job, JobItem, Track, utcnow
from ..schemas import CurrentJobsOut, JobItemOut, JobOut

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

TERMINAL = {"success", "failed", "cancelled"}


async def _out(session: AsyncSession, job: Job) -> JobOut:
    try:
        options = json.loads(job.options or "{}")
    except json.JSONDecodeError:
        options = {}
    # options 里可能塞着 items（每条的字段值），列表里只留摘要
    if "items" in options:
        options = {**options, "items": f"{len(options['items'])} 条"}
    return JobOut(
        id=job.id,
        kind=job.kind,
        library_id=job.library_id,
        status=job.status,
        total=job.total,
        done=job.done,
        message=job.message,
        error_code=job.error_code,
        error_msg=job.error_msg,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        counts=await job_counts(session, job.id),
        options=options,
    )


async def _job_or_404(session: AsyncSession, job_id: int) -> Job:
    job = await session.get(Job, job_id)
    if job is None:
        raise HTTPException(404, detail={"code": "job.not_found", "message": "任务不存在"})
    return job


@router.get("", response_model=list[JobOut])
async def list_jobs(
    status: str | None = None,
    active: bool = False,
    limit: int = 20,
    session: AsyncSession = Depends(get_session),
):
    stmt = select(Job).order_by(Job.id.desc()).limit(min(limit, 200))
    if active:
        stmt = stmt.where(Job.status.in_(ACTIVE_STATUSES))
    elif status:
        stmt = stmt.where(Job.status == status)
    rows = (await session.execute(stmt)).scalars().all()
    return [await _out(session, job) for job in rows]


@router.get("/current", response_model=CurrentJobsOut)
async def current_jobs(session: AsyncSession = Depends(get_session)):
    """当前在跑的任务 + 最近结束的一个任务。

    路由必须放在 ``/{job_id}`` 前面，否则 ``current`` 会被当成 int 主键解析而 422。
    前端用它做「当前任务」入口和刷新后的进度恢复：关掉进度条、切资料库、
    甚至重新打开页面，都不会把后台任务弄丢。
    """
    active_rows = (
        await session.execute(
            select(Job).where(Job.status.in_(ACTIVE_STATUSES)).order_by(Job.id.desc()).limit(20)
        )
    ).scalars().all()
    recent_row = (
        await session.execute(
            select(Job).where(Job.status.in_(TERMINAL)).order_by(Job.id.desc()).limit(1)
        )
    ).scalar_one_or_none()
    return CurrentJobsOut(
        active=[await _out(session, job) for job in active_rows],
        recent=await _out(session, recent_row) if recent_row is not None else None,
    )


@router.get("/{job_id}", response_model=JobOut)
async def get_job(job_id: int, session: AsyncSession = Depends(get_session)):
    return await _out(session, await _job_or_404(session, job_id))


@router.get("/{job_id}/items", response_model=list[JobItemOut])
async def list_items(
    job_id: int,
    status: str | None = Query(None, description="只看某个状态，通常传 failed"),
    limit: int = 500,
    session: AsyncSession = Depends(get_session),
):
    await _job_or_404(session, job_id)
    stmt = select(JobItem).where(JobItem.job_id == job_id).order_by(JobItem.id).limit(min(limit, 2000))
    if status:
        stmt = stmt.where(JobItem.status == status)
    items = (await session.execute(stmt)).scalars().all()
    paths: dict[int, str] = {}
    ids = [i.track_id for i in items if i.track_id]
    if ids:
        for track in (await session.execute(select(Track).where(Track.id.in_(ids)))).scalars():
            paths[track.id] = track.rel_path
    out: list[JobItemOut] = []
    for i in items:
        try:
            payload = json.loads(i.payload or "{}")
        except json.JSONDecodeError:
            payload = {}
        out.append(
            JobItemOut(
                id=i.id,
                track_id=i.track_id,
                rel_path=paths.get(i.track_id or 0),
                status=i.status,
                attempts=i.attempts,
                error_code=i.error_code,
                error_msg=i.error_msg,
                score=payload.get("score"),
                bucket=payload.get("bucket"),
                fields=list(payload.get("fields") or []),
                updated_at=i.updated_at,
            )
        )
    return out


@router.post("/{job_id}/pause", response_model=JobOut)
async def pause_job(job_id: int, session: AsyncSession = Depends(get_session)):
    job = await _job_or_404(session, job_id)
    if job.status not in ("running", "pending"):
        raise HTTPException(409, detail={"code": "job.not_pausable", "message": f"任务当前是 {job.status}，不能暂停"})
    job.status = "paused"
    await session.commit()
    return await _out(session, job)


@router.post("/{job_id}/resume", response_model=JobOut)
async def resume_job(job_id: int, session: AsyncSession = Depends(get_session)):
    job = await _job_or_404(session, job_id)
    if job.status not in ("paused", "failed"):
        raise HTTPException(409, detail={"code": "job.not_resumable", "message": f"任务当前是 {job.status}，不能继续"})
    job.status = "pending"
    job.finished_at = None
    await session.commit()
    return await _out(session, job)


@router.post("/{job_id}/cancel", response_model=JobOut)
async def cancel_job(job_id: int, session: AsyncSession = Depends(get_session)):
    job = await _job_or_404(session, job_id)
    if job.status in TERMINAL:
        raise HTTPException(409, detail={"code": "job.not_cancellable", "message": f"任务已 {job.status}"})
    job.status = "cancelled"
    job.finished_at = utcnow()
    await session.commit()
    return await _out(session, job)


@router.post("/{job_id}/retry", response_model=JobOut)
async def retry_job(
    job_id: int,
    only_failed: bool = True,
    session: AsyncSession = Depends(get_session),
):
    """失败重试。默认只重跑失败/跳过的条目——一个 300 首的批次里挂 3 首，
    重跑整批意味着再打 300 次源请求，而那 297 首的结果并不会变。"""
    job = await _job_or_404(session, job_id)
    if job.status in ("running", "pending"):
        raise HTTPException(409, detail={"code": "job.busy", "message": "任务正在跑，等它停下来再重试"})
    reset = await reset_items(session, job, only_failed=only_failed)
    await session.commit()
    out = await _out(session, job)
    out.message = f"已重置 {reset} 条，排队重跑" if reset else "没有需要重试的条目"
    return out


@router.get("/{job_id}/events")
async def job_events(job_id: int, request: Request):
    """SSE。用轮询而不是 pub/sub：任务本来就在同一个进程里，跨进程序列化不值得。

    断开浏览器不会停任务——这是有意的，扫描不该因为关页面就中断。
    暂停的任务不算终态，连接会一直挂着等用户点继续（前端可以主动断开）。
    """

    async def stream():
        factory = get_session_factory()
        last = None
        while True:
            if await request.is_disconnected():
                break
            async with factory() as session:
                job = await session.get(Job, job_id)
                if job is None:
                    yield "event: error\ndata: {\"message\":\"job not found\"}\n\n"
                    break
                payload = json.dumps((await _out(session, job)).model_dump(mode="json"), ensure_ascii=False)
                if payload != last:
                    yield f"data: {payload}\n\n"
                    last = payload
                if job.status in TERMINAL:
                    break
            await asyncio.sleep(0.5)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
