"""概览统计。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import get_session
from ..models import Library, Track
from ..schemas import StatsOut
from ..write import quota_snapshot

router = APIRouter(prefix="/api/stats", tags=["stats"])


@router.get("", response_model=StatsOut)
async def get_stats(session: AsyncSession = Depends(get_session)):
    settings = get_settings()
    libraries = (await session.execute(select(func.count()).select_from(Library))).scalar_one()
    tracks = (await session.execute(select(func.count()).select_from(Track))).scalar_one()
    size_bytes = (await session.execute(select(func.coalesce(func.sum(Track.size), 0)))).scalar_one()
    duration = (await session.execute(select(func.coalesce(func.sum(Track.duration), 0.0)))).scalar_one()
    hashed = (
        await session.execute(select(func.count()).select_from(Track).where(Track.audio_hash.is_not(None)))
    ).scalar_one()

    by_status = dict((await session.execute(select(Track.status, func.count()).group_by(Track.status))).all())
    by_format = dict((await session.execute(select(Track.format, func.count()).group_by(Track.format))).all())
    by_format.pop(None, None)
    last_scan = (await session.execute(select(func.max(Library.last_scan_at)))).scalar_one_or_none()

    # 置信度分流的三段计数，和列表页 bucket 筛选用同一套阈值
    auto = (
        await session.execute(
            select(func.count()).select_from(Track).where(Track.confidence >= settings.auto_threshold)
        )
    ).scalar_one()
    review = (
        await session.execute(
            select(func.count())
            .select_from(Track)
            .where(Track.confidence >= settings.review_threshold, Track.confidence < settings.auto_threshold)
        )
    ).scalar_one()
    not_found = (
        await session.execute(
            select(func.count())
            .select_from(Track)
            .where((Track.confidence.is_(None)) | (Track.confidence < settings.review_threshold))
        )
    ).scalar_one()

    return StatsOut(
        libraries=libraries,
        tracks=tracks,
        size_bytes=int(size_bytes or 0),
        duration_seconds=float(duration or 0.0),
        by_status=by_status,
        by_format=by_format,
        audio_hash_coverage=round(hashed / tracks, 4) if tracks else 0.0,
        last_scan_at=last_scan,
        scrape={
            "auto": auto,
            "review": review,
            "not_found": not_found,
            "scraped": auto + review,
            "coverage": round((auto + review) / tracks, 4) if tracks else 0.0,
            "thresholds": {"auto": settings.auto_threshold, "review": settings.review_threshold},
        },
        quota=quota_snapshot(),
    )
