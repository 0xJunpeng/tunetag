"""写入历史：按曲目/日期归组 + CSV 导出。

单曲详情页已经有最近 10 条写入记录。这里补的是"回头看"：某天批量写了什么、
哪些回滚了、失败集中在哪几首。CSV 用 UTF-8 BOM 导出——不加 BOM，Excel 打开
中文全是乱码，这是最容易被忽略的一处体验。
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import ApplyLog, Track

router = APIRouter(prefix="/api/logs", tags=["logs"])


def _brief(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    tags = data.get("tags") or {}
    return {
        "tags": {k: (v[:80] if isinstance(v, str) else v) for k, v in list(tags.items())[:8]},
        "duration": data.get("duration"),
        "cover_file": data.get("cover_file"),
        "error": data.get("error"),
    }


@router.get("")
async def list_log_groups(
    track_id: int | None = None,
    ok: int | None = Query(None, description="1=成功, 0=失败"),
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(50, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
):
    """按「曲目 + 日期」归组。

    逐条返回在 300 首的批次里没用——UI 要的是"哪天写了 200 首、回滚了 3 首"。
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    stmt = select(ApplyLog).where(ApplyLog.created_at >= since)
    if track_id:
        stmt = stmt.where(ApplyLog.track_id == track_id)
    if ok is not None:
        stmt = stmt.where(ApplyLog.ok == ok)
    rows = (
        await session.execute(stmt.order_by(ApplyLog.created_at.desc()).limit(min(limit * 20, 5000)))
    ).scalars().all()

    ids = {r.track_id for r in rows}
    paths = {
        t.id: t.rel_path
        for t in (await session.execute(select(Track).where(Track.id.in_(ids)))).scalars().all()
    } if ids else {}

    groups: dict[tuple[int, str], dict] = {}
    for row in rows:
        key = (row.track_id, (row.created_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d"))
        g = groups.setdefault(
            key,
            {
                "track_id": row.track_id,
                "rel_path": paths.get(row.track_id),
                "date": key[1],
                "total": 0,
                "succeeded": 0,
                "failed": 0,
                "last_id": row.id,
                "last_mode": row.mode,
                "last_at": row.created_at,
            },
        )
        g["total"] += 1
        if row.ok:
            g["succeeded"] += 1
        else:
            g["failed"] += 1
    out = sorted(groups.values(), key=lambda g: g["last_at"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return {"groups": out[:limit], "total": len(out)}


@router.get("/export.csv")
async def export_csv(days: int = Query(30, ge=1, le=365), session: AsyncSession = Depends(get_session)):
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        await session.execute(
            select(ApplyLog, Track.rel_path)
            .join(Track, Track.id == ApplyLog.track_id)
            .where(ApplyLog.created_at >= since)
            .order_by(ApplyLog.created_at.desc())
        )
    ).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["时间", "曲目", "track_id", "模式", "成功", "写入字段", "错误"])
    for log, path in rows:
        after = _brief(log.after)
        before = _brief(log.before)
        changed = sorted(
            set(after.get("tags") or {}) | set(before.get("tags") or {})
        )
        writer.writerow(
            [
                (log.created_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S"),
                path,
                log.track_id,
                log.mode,
                "是" if log.ok else "否",
                " | ".join(changed),
                (after.get("error") or "") if not log.ok else "",
            ]
        )
    data = "\ufeff" + buf.getvalue()  # BOM：Excel 直接双击打开不乱码
    return StreamingResponse(
        iter([data.encode("utf-8")]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="tunetag-apply-log.csv"'},
    )


@router.get("/{log_id}")
async def get_log(log_id: int, session: AsyncSession = Depends(get_session)):
    row = await session.get(ApplyLog, log_id)
    if row is None:
        return {"id": log_id, "before": {}, "after": {}}
    track = await session.get(Track, row.track_id)
    return {
        "id": row.id,
        "track_id": row.track_id,
        "rel_path": track.rel_path if track else None,
        "mode": row.mode,
        "ok": bool(row.ok),
        "created_at": row.created_at,
        "before": _brief(row.before),
        "after": _brief(row.after),
    }
