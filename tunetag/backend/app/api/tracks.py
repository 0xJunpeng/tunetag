"""曲目列表 / 详情 / 刮削 / 写入 / 回滚。

写回与回滚都**不在请求里同步做**：一首 300 MB 的 WAV 下载 + 上传是分钟级，
HTTP 请求扛不住。统一返回 ``job_id``，前端订阅 SSE 看进度，刷新页面也能续上。

``mode="preview"`` 是同步的：它只读 DB 里的当前值算 diff，不下载文件，
所以能在 100 ms 内返回——这正是"任何写入前必须先能看见结果"的交互铁律。
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..classify import build_plan
from ..config import get_settings
from ..facets import facet_list, id_condition, matching_ids, resolve_groups
from ..db import get_session
from ..jobs import enqueue
from ..memory import backfill_library, detail_hint, hit_map, is_hit, memory_stats, restore_library
from ..models import ApplyLog, Library, MemoryHit, Track, TrackTag
from ..rename import RenameError, rename_track
from ..schemas import (
    ApplyRequest,
    BatchApplyRequest,
    ClassifyRequest,
    MemoryRestoreRequest,
    RenameRequest,
    RollbackRequest,
    ScrapeRequest,
    TrackOut,
    TrackPage,
)
from ..scrape.runner import latest_scrape_job, load_candidates, suggest_for_track
from ..sources import FIELDS, FIELD_LABELS, REGISTRY
from .. import limits
from ..storage import create_adapter
from ..storage.base import CAP_MOVE
from ..write import adapter_can_write, apply_fields, quota_snapshot
from ..write.covers import cached_original, load_upload, save_upload, store_original
from ..write.remote import read_tags_remote
from ..write.tags import TagError, read_cover

router = APIRouter(prefix="/api/tracks", tags=["tracks"])


def _name_of(rel: str) -> str:
    return rel.rsplit("/", 1)[-1]


async def _library_or_404(session: AsyncSession, library_id: int | None) -> Library:
    library = await session.get(Library, library_id) if library_id else None
    if library is None:
        raise HTTPException(404, detail={"code": "library.not_found", "message": "资料库不存在"})
    return library


async def _track_or_404(session: AsyncSession, track_id: int) -> Track:
    track = await session.get(Track, track_id)
    if track is None:
        raise HTTPException(404, detail={"code": "track.not_found", "message": "曲目不存在"})
    return track


@router.get("", response_model=TrackPage)
async def list_tracks(
    library_id: int | None = None,
    dir: str | None = Query(None, description="只看该目录（含子目录）"),
    status: str | None = None,
    fmt: str | None = None,
    q: str | None = None,
    bucket: str | None = Query(None, description="auto / review / not_found"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    lossless: bool = Query(False, description="只列无损格式（FLAC/WAV/ALAC/APE/AIFF/AIF）"),
    artist: str | None = Query(None, description="按歌手分组浏览（标签优先，目录结构兜底）"),
    album: str | None = Query(None, description="按专辑分组浏览"),
    memory: str | None = Query(None, description="hit=已复用刮削档案 / new=未刮削（没有档案）"),
    session: AsyncSession = Depends(get_session),
):
    stmt = select(Track)
    count_stmt = select(func.count()).select_from(Track)
    conditions = []
    if library_id is not None:
        conditions.append(Track.library_id == library_id)
    if dir:
        prefix = dir.rstrip("/") + "/"
        conditions.append(Track.rel_path.like(prefix + "%"))
    if status:
        conditions.append(Track.status == status)
    if fmt:
        conditions.append(Track.format == fmt)
    if lossless:
        conditions.append(func.lower(Track.format).in_(["flac", "wav", "alac", "ape", "aiff", "aif"]))
    if q:
        conditions.append(Track.rel_path.like(f"%{q}%"))
    if bucket == "auto":
        conditions.append(Track.confidence >= get_settings().auto_threshold)
    elif bucket == "review":
        conditions.append(Track.confidence >= get_settings().review_threshold)
        conditions.append(Track.confidence < get_settings().auto_threshold)
    elif bucket == "not_found":
        conditions.append((Track.confidence.is_(None)) | (Track.confidence < get_settings().review_threshold))
    if library_id is not None and (artist or album):
        # 归属解析与 /facets 同源：标签优先、目录结构兜底；空结果用 false() 占位
        groups = await resolve_groups(session, library_id, dir=dir)
        ids: set[int] | None = None
        if artist:
            ids = set(matching_ids(groups, "artist", artist))
        if album:
            album_ids = set(matching_ids(groups, "album", album))
            ids = album_ids if ids is None else ids & album_ids
        conditions.append(id_condition(sorted(ids or [])))
    if memory == "hit":
        conditions.append(Track.id.in_(select(MemoryHit.track_id)))
    elif memory == "new":
        conditions.append(Track.id.not_in(select(MemoryHit.track_id)))
    for cond in conditions:
        stmt = stmt.where(cond)
        count_stmt = count_stmt.where(cond)

    total = (await session.execute(count_stmt)).scalar_one()
    rows = (
        await session.execute(stmt.order_by(Track.rel_path).offset((page - 1) * page_size).limit(page_size))
    ).scalars().all()
    library = await session.get(Library, library_id) if library_id is not None else None
    hints = await hit_map(session, [t.id for t in rows], library)

    return TrackPage(
        total=total,
        page=page,
        page_size=page_size,
        items=[
            TrackOut(
                id=t.id,
                library_id=t.library_id,
                rel_path=t.rel_path,
                name=_name_of(t.rel_path),
                format=t.format,
                duration=t.duration,
                bitrate=t.bitrate,
                sample_rate=t.sample_rate,
                channels=t.channels,
                size=t.size,
                status=t.status,
                confidence=t.confidence,
                audio_hash=t.audio_hash,
                audio_hash_bytes=t.audio_hash_bytes,
                match_by=t.match_by,
                last_seen_at=t.last_seen_at,
                memory_hit=t.id in hints,
                memory_from=hints.get(t.id, {}).get("library_name"),
                memory_scraped_at=hints.get(t.id, {}).get("scraped_at"),
                memory_same_library=bool(hints.get(t.id, {}).get("same_library")),
            )
            for t in rows
        ],
    )


@router.get("/fields")
async def list_fields():
    """字段名与中文标签。前端三列表的列定义来自这里，避免两边各写一套。"""
    return {"fields": [{"name": n, "label": FIELD_LABELS.get(n, n)} for n in FIELDS]}


@router.get("/facets")
async def list_facets(
    library_id: int,
    by: str = Query("artist", description="artist / album"),
    dir: str | None = None,
    q: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    """音乐库的分类浏览：按歌手或按专辑列出分组及各组曲目数。

    归属与 ``classify`` 整理同源（标签优先、目录结构兜底），分组名可直接作为
    ``GET /api/tracks`` 的 ``artist`` / ``album`` 参数筛选列表。
    """
    if by not in ("artist", "album"):
        raise HTTPException(400, detail={"code": "facets.bad_by", "message": "分类维度只支持 artist / album"})
    groups = await resolve_groups(session, library_id, dir=dir)
    if q:
        matched = set(
            (
                await session.execute(
                    select(Track.id).where(Track.library_id == library_id, Track.rel_path.like(f"%{q}%"))
                )
            ).scalars().all()
        )
        groups = {k: v for k, v in groups.items() if k in matched}
    return {"by": by, "total": len(groups), "groups": facet_list(groups, by)}


@router.get("/memory")
async def get_memory(library_id: int | None = None, session: AsyncSession = Depends(get_session)):
    """刮削档案总览：多少首歌之前刮削过、按归属库的分布、本库已复用多少首。

    档案与资料库解耦，删掉网盘再重新添加也不会丢；这是「已刮削」提示的数据来源。
    """
    library = await session.get(Library, library_id) if library_id is not None else None
    return await memory_stats(session, library)


@router.post("/memory/backfill")
async def backfill_memory(payload: MemoryRestoreRequest, session: AsyncSession = Depends(get_session)):
    """把本库已有的刮削成果存入档案（升级后第一次扫描会自动做，也可手动点）。"""
    library = await _library_or_404(session, payload.library_id)
    result = await backfill_library(session, library)
    await session.commit()
    return {
        **result,
        "message": f"已把 {result['archived']} 首已刮削曲目的标签与候选存入档案，之后重新添加这个网盘可直接复用",
    }


@router.post("/memory/restore")
async def restore_memory(payload: MemoryRestoreRequest, session: AsyncSession = Depends(get_session)):
    """手动回填一次刮削档案（扫描结束时会自动做，这里给"没走扫描"的场景用）。"""
    library = await _library_or_404(session, payload.library_id)
    result = await restore_library(session, library)
    await session.commit()
    return {
        **result,
        "message": (
            f"已从刮削档案复用 {result['restored']} 首（历史标签与候选已回填），"
            f"其余 {result['tracks'] - result['restored']} 首可按正常流程刮削"
        ),
    }


AUDIO_MIME = {
    "flac": "audio/flac",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "alac": "audio/mp4",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "ape": "audio/ape",
    "wma": "audio/x-ms-wma",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
}

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


# 开放式 Range（bytes=0-）的分块上限：网盘整首 25 MB 要 25 秒，
# 先给浏览器 2 MiB 就能在 3 秒内起播，播完再按需请求下一段。
OPEN_RANGE_CHUNK = 2 * 1024 * 1024


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    """解析单段 Range；返回 None 表示不合法或越界（由调用方回 416）。"""
    m = _RANGE_RE.match(header.strip())
    if not m or size <= 0:
        return None
    first, last = m.group(1), m.group(2)
    if not first and not last:
        return None
    if not first:  # bytes=-N，取末尾 N 字节
        suffix = int(last)
        if suffix <= 0:
            return None
        return max(0, size - suffix), size - 1
    start = int(first)
    if start >= size:
        return None
    end = min(int(last), size - 1) if last else min(size - 1, start + OPEN_RANGE_CHUNK - 1)
    if end < start:
        return None
    return start, end


@router.get("/{track_id}/stream")
async def stream_track(track_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    """流式播放音频，支持 HTTP Range（拖动进度条必需）。

    统一走存储适配器的 ``fetch_range``：本地目录和 WebDAV/AList 都是同一条路径，
    不把整首歌下载到内存或磁盘，也不改动音频文件本身。
    """
    track = await _track_or_404(session, track_id)
    library = await session.get(Library, track.library_id)
    if library is None:
        raise HTTPException(404, detail={"code": "library.not_found", "message": "资料库不存在"})

    adapter = create_adapter(library)
    try:
        size = track.size or 0
        if size <= 0:
            try:
                size = (await adapter.stat(track.rel_path)).size
            except Exception:  # noqa: BLE001
                size = 0
        range_header = request.headers.get("range")
        if range_header:
            parsed = _parse_range(range_header, size)
            if parsed is None:
                await adapter.close()
                return Response(
                    status_code=416,
                    headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
                )
            start, end = parsed
            status_code = 206
        else:
            start, end = 0, max(0, size - 1)
            status_code = 200

        raw_ext = track.format or (track.rel_path.rsplit(".", 1)[-1] if "." in track.rel_path else "")
        mime = AUDIO_MIME.get(raw_ext.lower(), "application/octet-stream")
        rel = track.rel_path

        async def _iter():
            pos = start
            try:
                while size <= 0 or pos <= end:
                    chunk = min(512 * 1024, end - pos + 1) if size > 0 else 512 * 1024
                    data = await adapter.fetch_range(rel, pos, chunk)
                    if not data:
                        break
                    yield data
                    pos += len(data)
            finally:
                await adapter.close()

        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-cache",
        }
        if size > 0:
            headers["Content-Length"] = str(end - start + 1)
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return StreamingResponse(_iter(), status_code=status_code, media_type=mime, headers=headers)
    except Exception:
        await adapter.close()
        raise


@router.get("/{track_id}/cover")
async def get_embedded_cover(track_id: int, session: AsyncSession = Depends(get_session)):
    """文件里当前内嵌的封面（"原有封面"）。本地库直接读，网盘库下载到缓存再读。"""
    track = await _track_or_404(session, track_id)
    cached = cached_original(track.id, track.size)
    if cached is not None:
        data, mime = cached
        return Response(content=data, media_type=mime, headers={"Cache-Control": "max-age=60"})

    library = await session.get(Library, track.library_id)
    if library is None:
        raise HTTPException(404, detail={"code": "library.not_found", "message": "资料库不存在"})
    adapter = create_adapter(library)
    tmp_path: Path | None = None
    try:
        tmp = Path(tempfile.mkdtemp(prefix="cover-", dir=str(get_settings().cache_dir)))
        tmp_path = tmp / track.rel_path.rsplit("/", 1)[-1]
        await adapter.download(track.rel_path, tmp_path)
        got = read_cover(tmp_path)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(404, detail={"code": "cover.none", "message": f"读不到封面：{type(exc).__name__}"}) from exc
    finally:
        await adapter.close()
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
                tmp_path.parent.rmdir()
            except OSError:
                pass

    if got is None:
        raise HTTPException(404, detail={"code": "cover.none", "message": "这个文件没有内嵌封面"})
    data, mime = got
    store_original(track.id, track.size, data, mime)
    return Response(content=data, media_type=mime, headers={"Cache-Control": "max-age=60"})


@router.post("/{track_id}/cover")
async def upload_cover(track_id: int, file: UploadFile = File(...), session: AsyncSession = Depends(get_session)):
    """上传一张封面图（写回时用）。返回令牌，前端随 apply 一起提交 cover_upload。"""
    await _track_or_404(session, track_id)
    data = await file.read()
    cover_cap = limits.bytes_of("cover_upload_mb")
    if len(data) > cover_cap:
        cap = limits.get("cover_upload_mb")
        raise HTTPException(
            400,
            detail={
                "code": "cover.too_large",
                "message": f"封面太大了（上限 {cap:g} MB），可在「总览 → 体积限制」里修改",
            },
        )
    try:
        token, mime = save_upload(data)
    except TagError as exc:
        raise HTTPException(400, detail={"code": exc.code, "message": exc.message}) from exc
    return {"token": token, "mime": mime, "url": f"/api/tracks/{track_id}/cover/upload/{token}"}


@router.get("/{track_id}/cover/upload/{token}")
async def preview_upload(track_id: int, token: str, session: AsyncSession = Depends(get_session)):
    """预览已上传的封面。"""
    await _track_or_404(session, track_id)
    got = load_upload(token)
    if got is None:
        raise HTTPException(404, detail={"code": "cover.none", "message": "找不到这张上传的封面"})
    data, mime = got
    return Response(content=data, media_type=mime, headers={"Cache-Control": "max-age=300"})


@router.post("/batch-scrape")
async def batch_scrape(payload: ScrapeRequest, session: AsyncSession = Depends(get_session)):
    library_id = payload.library_id
    if not library_id and payload.track_ids:
        first = await session.get(Track, payload.track_ids[0])
        library_id = first.library_id if first else None
    await _library_or_404(session, library_id)

    if payload.sources:
        unknown = [name for name in payload.sources if name not in REGISTRY]
        if unknown:
            raise HTTPException(
                400,
                detail={"code": "source.unknown", "message": f"没有这些音源：{', '.join(unknown)}"},
            )
    options = {
        "track_ids": payload.track_ids or [],
        "dir": payload.dir,
        "status_filter": payload.status_filter,
        "limit": payload.limit,
        "refresh_tags": payload.refresh_tags,
        # 只跑用户指定的源；空列表 = 所有启用中的源
        "sources": payload.sources or [],
        # 已复用刮削档案的曲目默认不再向音源发请求
        "skip_memory": payload.skip_memory,
    }
    job = await enqueue(session, "scrape", library_id, options)  # type: ignore[arg-type]
    await session.commit()
    return {"job_id": job.id, "status": job.status, "kind": "scrape"}


@router.post("/batch-apply")
async def batch_apply(payload: BatchApplyRequest, session: AsyncSession = Depends(get_session)):
    """批量写入。不传 items 时按 ``min_confidence`` 自动挑（P3 的无人值守入口）。

    自动挑选时**不在请求里算字段值**：300 首逐首读候选算建议值要几十秒，HTTP
    请求扛不住，而且中途失败就全丢。这里只落地"挑哪些曲"，真正的建议值在
    worker 里写的那一刻逐首算（见 ``jobs._run_apply``）。
    """
    library_id = payload.library_id
    options: dict = {}

    if payload.items:
        items: list[dict] = []
        for item in payload.items:
            track = await session.get(Track, item.track_id)
            if track is None:
                continue
            library_id = library_id or track.library_id
            items.append(
                {"track_id": track.id, "fields": item.fields, "cover_url": item.cover_url, "remove_cover": False}
            )
        options = {"items": items}
        count = len(items)
    else:
        options = {
            "auto": True,
            "min_confidence": payload.min_confidence,
            "track_ids": payload.track_ids or [],
            "dir": payload.dir,
            "skip_applied": payload.skip_applied,
            "write_lrc": payload.write_lrc,
            "write_folder_cover": payload.write_folder_cover,
        }
        stmt = select(func.count()).select_from(Track).where(Track.status != "missing")
        if payload.skip_applied:
            stmt = stmt.where(Track.status != "applied")
        if payload.track_ids:
            stmt = stmt.where(Track.id.in_(payload.track_ids))
        else:
            if payload.library_id:
                stmt = stmt.where(Track.library_id == payload.library_id)
            if payload.dir:
                stmt = stmt.where(Track.rel_path.like(payload.dir.rstrip("/") + "/%"))
        stmt = stmt.where(Track.confidence.is_not(None), Track.confidence >= payload.min_confidence)
        count = (await session.execute(stmt)).scalar_one()
        if payload.library_id:
            library_id = payload.library_id

    if not count:
        return {"job_id": None, "count": 0, "message": "没有达到阈值的曲目"}
    library = await _library_or_404(session, library_id)
    probe = create_adapter(library)
    try:
        writable = adapter_can_write(probe, library)
    finally:
        await probe.close()
    if not writable:
        raise HTTPException(400, detail={"code": "write.read_only", "message": "该库不支持写回"})
    job = await enqueue(session, "apply", library.id, options)
    await session.commit()
    return {"job_id": job.id, "status": job.status, "kind": "apply", "count": count}


def _require_move(library: Library) -> None:
    if not (library.capabilities & CAP_MOVE):
        raise HTTPException(
            400,
            detail={"code": "classify.read_only", "message": "该库不支持移动文件，请先测试写权限或换用可写本地目录"},
        )


@router.post("/classify/preview")
async def classify_preview(payload: ClassifyRequest, session: AsyncSession = Depends(get_session)):
    """预览「歌手/专辑」分类计划，不移动任何文件。"""
    library = await _library_or_404(session, payload.library_id)
    _require_move(library)
    plan = await build_plan(
        session,
        library,
        dir=payload.dir,
        missing_as_unknown=payload.missing_as_unknown,
        check_remote=True,
        filename_rule=payload.filename_rule,
        filename_separator=payload.filename_separator,
    )
    return plan.as_dict()


@router.post("/classify")
async def classify_tracks(payload: ClassifyRequest, session: AsyncSession = Depends(get_session)):
    """把确认过的分类计划排进后台队列执行。"""
    library = await _library_or_404(session, payload.library_id)
    _require_move(library)
    if payload.plan is not None:
        moves = [
            {"track_id": int(x["track_id"]), "from": str(x["from"]), "to": str(x["to"])}
            for x in payload.plan
            if x.get("action") == "move" and x.get("from") and x.get("to")
        ]
    else:
        plan = await build_plan(
            session,
            library,
            dir=payload.dir,
            missing_as_unknown=payload.missing_as_unknown,
            check_remote=True,
            filename_rule=payload.filename_rule,
            filename_separator=payload.filename_separator,
        )
        moves = [
            {"track_id": i.track_id, "from": i.src, "to": i.dst or ""}
            for i in plan.items
            if i.action == "move" and i.dst
        ]
    if not moves:
        return {"job_id": None, "count": 0, "message": "没有需要移动的文件"}
    job = await enqueue(
        session,
        "classify",
        library.id,
        {
            "moves": moves,
            "move_lyrics": payload.move_lyrics,
            "filename_rule": payload.filename_rule,
            "filename_separator": payload.filename_separator,
        },
    )
    await session.commit()
    return {"job_id": job.id, "status": job.status, "kind": "classify", "count": len(moves)}


@router.get("/{track_id}")
async def get_track(track_id: int, session: AsyncSession = Depends(get_session)):
    track = await _track_or_404(session, track_id)
    library = await session.get(Library, track.library_id)

    tag_rows = (await session.execute(select(TrackTag).where(TrackTag.track_id == track_id))).scalars().all()
    tags = {t.field: {"value": t.value, "origin": t.origin, "confidence": t.confidence} for t in tag_rows}

    job = await latest_scrape_job(session, track_id)
    candidates = await load_candidates(session, track_id)
    suggestion = await suggest_for_track(session, track)

    logs = (
        await session.execute(
            select(ApplyLog).where(ApplyLog.track_id == track_id).order_by(ApplyLog.id.desc()).limit(10)
        )
    ).scalars().all()

    return {
        "id": track.id,
        "library_id": track.library_id,
        "rel_path": track.rel_path,
        "name": _name_of(track.rel_path),
        "format": track.format,
        "duration": track.duration,
        "bitrate": track.bitrate,
        "sample_rate": track.sample_rate,
        "channels": track.channels,
        "size": track.size,
        "status": track.status,
        "confidence": track.confidence,
        "audio_hash": track.audio_hash,
        "audio_hash_bytes": track.audio_hash_bytes,
        "match_by": track.match_by,
        "updated_at": track.updated_at,
        "tags": tags,
        "suggest": suggestion,
        "scrape_job_id": job.id if job else None,
        "scraped_at": job.finished_at if job else None,
        "memory": await detail_hint(session, track_id, library),
        "candidates": [
            {
                **(cand.raw or {}),
                "source": cand.source,
                "source_id": cand.source_id,
                "title": cand.title,
                "artists": cand.artists,
                "score": cand.score,
                "lyrics": cand.lyrics,
                "cover_url": cand.cover_url,
            }
            for cand in candidates
        ],
        "logs": [
            {
                "id": log.id,
                "mode": log.mode,
                "ok": bool(log.ok),
                "created_at": log.created_at,
                "before": _brief(log.before),
                "after": _brief(log.after),
            }
            for log in logs
        ],
        "library": {
            "id": library.id if library else None,
            "writable": bool(library.writable) if library else False,
            "can_move": bool(library.capabilities & CAP_MOVE) if library else False,
            "kind": library.kind if library else None,
        },
        "quota": quota_snapshot(),
        "thresholds": {
            "auto": get_settings().auto_threshold,
            "review": get_settings().review_threshold,
        },
    }


def _brief(raw: str | None) -> dict:
    """apply_log 的 before/after 可能几百 KB（含歌词），列表里只给摘要。"""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    tags = data.get("tags") or {}
    return {
        "tags": {k: (v[:120] if isinstance(v, str) else v) for k, v in list(tags.items())[:12]},
        "duration": data.get("duration"),
        "cover_file": data.get("cover_file"),
        "error": data.get("error"),
    }


@router.post("/{track_id}/refresh-tags")
async def refresh_tags(track_id: int, session: AsyncSession = Depends(get_session)):
    """从文件重新读标签（Range 读，不下载）。用户在外面改过标签时用。"""
    track = await _track_or_404(session, track_id)
    library = await session.get(Library, track.library_id)
    if library is None:
        raise HTTPException(404, detail={"code": "library.not_found", "message": "资料库不存在"})
    adapter = create_adapter(library)
    try:
        tags = await read_tags_remote(adapter, track.rel_path, track.size or 0)
    finally:
        await adapter.close()
    if not tags:
        return {"ok": False, "message": "读不到标签（可能无标签或超出读取预算）", "tags": {}}

    existing = {
        t.field: t
        for t in (await session.execute(select(TrackTag).where(TrackTag.track_id == track_id))).scalars().all()
    }
    for name, value in tags.items():
        row = existing.get(name)
        if row is None:
            session.add(
                TrackTag(track_id=track_id, field=name, value=value, origin="file", confidence=1.0)
            )
        else:
            row.value = value
            row.origin = "file"
    await session.commit()
    return {"ok": True, "tags": tags}


@router.post("/{track_id}/scrape")
async def scrape_one(
    track_id: int,
    refresh: bool = False,
    force: bool = Query(False, description="已复用档案时仍强制重新刮削"),
    sources: str | None = Query(None, description="逗号分隔的音源名，如 qq；不传 = 全部启用源"),
    session: AsyncSession = Depends(get_session),
):
    track = await _track_or_404(session, track_id)
    library = await session.get(Library, track.library_id)
    if not force and await is_hit(session, track_id):
        hint = await detail_hint(session, track_id, library)
        where = "该网盘" if hint and hint.get("same_library") else f"「{(hint or {}).get('library_name') or '之前的资料库'}」"
        return {
            "job_id": None,
            "status": "skipped",
            "skipped": True,
            "memory": hint,
            "message": f"该音乐已在{where}刮削过，已复用历史标签与候选，无需重新刮削",
        }
    names = [s.strip() for s in sources.split(",") if s.strip()] if sources else []
    unknown = [name for name in names if name not in REGISTRY]
    if unknown:
        raise HTTPException(400, detail={"code": "source.unknown", "message": f"没有这些音源：{', '.join(unknown)}"})
    job = await enqueue(
        session,
        "scrape",
        track.library_id,
        {"track_ids": [track_id], "refresh_tags": refresh, "sources": names},
    )
    await session.commit()
    return {"job_id": job.id, "status": job.status, "kind": "scrape"}


@router.get("/{track_id}/candidates")
async def get_candidates(track_id: int, session: AsyncSession = Depends(get_session)):
    await _track_or_404(session, track_id)
    cands = await load_candidates(session, track_id)
    return {"items": [{**(c.raw or {}), "score": c.score, "lyrics": c.lyrics} for c in cands]}


@router.get("/{track_id}/lyrics")
async def get_lyrics(track_id: int, session: AsyncSession = Depends(get_session)):
    """播放器用：取当前曲目的歌词，按「文件内嵌 → 同目录 .lrc → 刮削候选」优先级。

    只读且轻量：.lrc 限 512 KiB，不下载整首音频；没有歌词时返回 null 让前端显示占位。
    """
    track = await _track_or_404(session, track_id)
    tag = await session.get(TrackTag, (track_id, "lyrics"))
    if tag and tag.value and tag.value.strip():
        return {"lyrics": tag.value, "source": "file"}

    library = await session.get(Library, track.library_id)
    if library is not None and "." in track.rel_path:
        lrc_rel = f"{track.rel_path.rsplit('.', 1)[0]}.lrc"
        adapter = create_adapter(library)
        try:
            info = await adapter.stat(lrc_rel)
            if info.size and 0 < info.size <= 512 * 1024:
                data = await adapter.fetch_range(lrc_rel, 0, info.size)
                text = data.decode("utf-8-sig", errors="replace").strip()
                if text:
                    return {"lyrics": text, "source": "sidecar"}
        except Exception:  # noqa: BLE001 - 没有 .lrc 或网盘不可读都很常见
            pass
        finally:
            await adapter.close()

    cands = await load_candidates(session, track_id)
    best = next((c for c in cands if c.lyrics and c.lyrics.strip() and (c.raw or {}).get("is_chosen")), None)
    if best is None:
        best = next((c for c in cands if c.lyrics and c.lyrics.strip()), None)
    if best is not None:
        return {"lyrics": best.lyrics, "source": "candidate", "source_name": best.source}
    return {"lyrics": None, "source": "none"}


@router.post("/{track_id}/apply")
async def apply(track_id: int, payload: ApplyRequest, session: AsyncSession = Depends(get_session)):
    track = await _track_or_404(session, track_id)
    library = await _library_or_404(session, track.library_id)

    if payload.mode == "preview":
        # 上传的封面在本地就能读回字节，预览时一并算进 cover_changed
        uploaded = load_upload(payload.cover_upload or "")
        result = await apply_fields(
            session,
            library,
            track,
            payload.fields,
            mode="preview",
            cover=uploaded[0] if uploaded else None,
            cover_mime=uploaded[1] if uploaded else "image/jpeg",
            remove_cover=payload.remove_cover,
        )
        return result.as_dict()

    if not payload.fields and not payload.cover_url and not payload.cover_upload and not payload.remove_cover:
        raise HTTPException(400, detail={"code": "apply.empty", "message": "没有要写入的字段"})

    job = await enqueue(
        session,
        "apply",
        library.id,
        {
            "items": [
                {
                    "track_id": track.id,
                    "fields": payload.fields,
                    "cover_url": payload.cover_url,
                    "cover_upload": payload.cover_upload,
                    "remove_cover": payload.remove_cover,
                    "write_lrc": payload.write_lrc,
                    "write_folder_cover": payload.write_folder_cover,
                }
            ]
        },
    )
    await session.commit()
    return {"job_id": job.id, "status": job.status, "kind": "apply"}


@router.post("/{track_id}/rename")
async def rename(track_id: int, payload: RenameRequest, session: AsyncSession = Depends(get_session)):
    """音乐信息里改文件名：真实 MOVE（不覆盖），同名 .lrc 跟随，索引同步。"""
    track = await _track_or_404(session, track_id)
    library = await _library_or_404(session, track.library_id)
    _require_move(library)
    try:
        return await rename_track(
            session, track, library, payload.filename, move_lyrics=payload.move_lyrics
        )
    except RenameError as exc:
        raise HTTPException(400, detail={"code": exc.code, "message": exc.message}) from exc


@router.post("/{track_id}/rollback")
async def rollback(track_id: int, payload: RollbackRequest, session: AsyncSession = Depends(get_session)):
    track = await _track_or_404(session, track_id)
    library = await _library_or_404(session, track.library_id)
    log = await session.get(ApplyLog, payload.log_id)
    if log is None or log.track_id != track_id:
        raise HTTPException(404, detail={"code": "rollback.log_not_found", "message": "找不到这条写入记录"})
    job = await enqueue(session, "rollback", library.id, {"track_id": track_id, "log_id": payload.log_id})
    await session.commit()
    return {"job_id": job.id, "status": job.status, "kind": "rollback"}
