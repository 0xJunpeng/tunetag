"""刮削档案：让「之前刮削过的音乐」跨资料库、跨重新添加可复用。

问题：删掉资料库（或清空数据）后重新添加同一个网盘，Track / TrackTag /
ScrapeJob / Candidate 全部级联消失，扫描出来的 422 首又变成「未刮削」，
于是又向音源发几百次请求、又要人手重新确认一遍。

方案：把每首曲目的**成果快照**（文件标签 + 刮削候选 + 置信度 + 归属库）
按音频指纹存进与资料库无关的 ``track_memory`` 表。重新添加网盘并扫描后，
按指纹命中档案就回填标签和候选、标"已刮削"，批量刮削默认跳过这些曲目。

匹配键的优先级：
1. ``ah:<audio_hash>`` —— 内容指纹，改名、换目录、换网盘都认得出；
2. ``fn:<sha1(文件名|大小)>`` —— 没读到指纹时的兜底（读标签预算不足时）。

档案只存元数据，不存音频、不存封面字节；候选里的 cover_url / 歌词文本
本来就是刮削时抓到的字符串，随档案一起复用。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    Candidate as CandidateRow,
    Library,
    MemoryHit,
    ScrapeJob,
    Track,
    TrackMemory,
    TrackTag,
    utcnow,
)


def library_key(library: Library) -> str:
    """资料库身份：kind + 归一化的 root。

    名称可以随便改，URL 大小写、结尾斜杠也不该影响身份；所以只用 root。
    """
    root = (library.root or "").strip().rstrip("/")
    if root.startswith(("http://", "https://")):
        root = root.lower()
    return hashlib.sha1(f"{library.kind}|{root}".encode()).hexdigest()


def memory_key(track: Track) -> str | None:
    if track.audio_hash:
        return f"ah:{track.audio_hash}"
    name = (track.rel_path or "").rsplit("/", 1)[-1]
    if not name or not track.size:
        return None
    return "fn:" + hashlib.sha1(f"{name}|{track.size}".encode()).hexdigest()


def _candidate_payload(cand, chosen: dict[tuple[str, str], bool] | None = None) -> dict:  # noqa: ANN001
    """把 Candidate dataclass / ORM 行统一成可 JSON 化的 payload。"""
    raw = dict(getattr(cand, "raw", None) or {})
    source = getattr(cand, "source", "")
    source_id = getattr(cand, "source_id", "")
    raw.update(
        {
            "source": source,
            "source_id": source_id,
            "score": float(getattr(cand, "score", 0) or 0),
            "lyrics": getattr(cand, "lyrics", None),
            "is_chosen": bool((chosen or {}).get((source, source_id), getattr(cand, "is_chosen", False))),
        }
    )
    for name in ("title", "artists", "album", "album_artist", "cover_url"):
        value = getattr(cand, name, None)
        if value is not None and not raw.get(name):
            raw[name] = value
    return raw


async def snapshot_track(
    session: AsyncSession,
    track: Track,
    library: Library,
    applied: bool = False,
) -> str | None:
    """把一首曲目的当前成果写进档案。刮削完成 / 写入成功时调用。

    只在「有内容可复用」时落档：既没标签也没候选的空壳不值得记，否则
    重新加网盘时会把一堆空档案算成「已刮削」，反而挡住正常的刮削。
    """
    key = memory_key(track)
    if key is None:
        return None

    tags = (
        await session.execute(select(TrackTag).where(TrackTag.track_id == track.id))
    ).scalars().all()
    tag_snapshot = {
        t.field: {"value": t.value, "origin": t.origin, "confidence": t.confidence}
        for t in tags
        if t.value
    }

    # 候选从最新一次刮削任务读；局部导入避免与 scrape.runner 形成循环依赖
    from .scrape.runner import latest_scrape_job, load_candidates

    candidates = await load_candidates(session, track.id)
    chosen: dict[tuple[str, str], bool] = {}
    job = await latest_scrape_job(session, track.id)
    if job is not None:
        chosen = {
            (r.source, r.source_id): bool(r.is_chosen)
            for r in (await session.execute(select(CandidateRow).where(CandidateRow.job_id == job.id))).scalars().all()
        }
    cand_snapshot = [_candidate_payload(c, chosen) for c in candidates]
    if not tag_snapshot and not cand_snapshot:
        return None

    now = utcnow()
    row = await session.get(TrackMemory, key)
    if row is None:
        row = TrackMemory(
            key=key,
            library_key=library_key(library),
            library_name=library.name,
            library_kind=library.kind,
            scraped_at=now,
        )
        session.add(row)
    # 归属库更新为最近一次真正刮削过的库：档案要能回答"已在该网盘刮削"
    row.library_key = library_key(library)
    row.library_name = library.name
    row.library_kind = library.kind
    row.audio_hash = track.audio_hash
    row.rel_path = track.rel_path
    row.filename = track.rel_path.rsplit("/", 1)[-1]
    row.size = track.size
    row.status = track.status
    row.confidence = track.confidence
    row.tags_json = json.dumps(tag_snapshot, ensure_ascii=False)
    row.candidates_json = json.dumps(cand_snapshot, ensure_ascii=False)
    if not applied or row.scraped_at is None:
        row.scraped_at = now
    if applied:
        row.applied_at = row.applied_at or now
    row.updated_at = now
    await session.flush()
    return key


async def backfill_library(session: AsyncSession, library: Library) -> dict:
    """把当前库里**已经存在**的刮削成果补写进档案。

    老版本没有档案表，升级上来的用户手里已经刮削过的曲目不能凭空消失——
    扫描收尾和前端「归档现有成果」都走这里，把标签/候选一次性存好，之后
    删库重加才能复用。幂等：重复调用只是 upsert 同一批 key。
    """
    tracks = list(
        (
            await session.execute(
                select(Track).where(Track.library_id == library.id, Track.status != "missing")
            )
        ).scalars().all()
    )
    archived = 0
    for track in tracks:
        key = await snapshot_track(session, track, library, applied=track.status == "applied")
        if key:
            archived += 1
    await session.flush()
    return {"archived": archived, "skipped": len(tracks) - archived, "tracks": len(tracks)}


async def restore_library(session: AsyncSession, library: Library) -> dict:
    """扫描后按指纹回填历史成果。返回统计，供任务消息与前端提示使用。

    只处理还没复用过档案的曲目（``memory_hit`` 里没有记录），因此重复扫描、
    增量扫描都不会反复回填或覆盖用户后来的手动修改。
    """
    tracks = list(
        (
            await session.execute(
                select(Track).where(Track.library_id == library.id, Track.status != "missing")
            )
        ).scalars().all()
    )
    if not tracks:
        return {"restored": 0, "applied": 0, "with_candidates": 0, "tracks": 0}

    memories = {
        m.key: m
        for m in (await session.execute(select(TrackMemory))).scalars().all()
    }
    hit_ids = set(
        (
            await session.execute(
                select(MemoryHit.track_id).where(MemoryHit.track_id.in_([t.id for t in tracks]))
            )
        ).scalars().all()
    )
    existing_tags = {
        (t.track_id, t.field)
        for t in (
            await session.execute(
                select(TrackTag).where(TrackTag.track_id.in_([t.id for t in tracks]))
            )
        ).scalars().all()
    }

    restored = applied = with_candidates = 0
    for track in tracks:
        key = memory_key(track)
        mem = memories.get(key) if key else None
        if mem is None or track.id in hit_ids:
            continue
        try:
            tags = json.loads(mem.tags_json or "{}")
            candidates = json.loads(mem.candidates_json or "[]")
        except json.JSONDecodeError:
            continue

        # 文件自带的标签优先；档案只补库里缺的字段，不覆盖用户后来的编辑
        for field, info in tags.items():
            if (track.id, field) in existing_tags:
                continue
            session.add(
                TrackTag(
                    track_id=track.id,
                    field=field,
                    value=info.get("value"),
                    origin="memory",
                    confidence=info.get("confidence"),
                    updated_at=utcnow(),
                )
            )

        # 重建一次刮削任务记录：详情面板靠 scrape_job_id / candidates 判断
        # "已经刮削过"，避免打开曲目又自动触发一次全源搜索。
        job = ScrapeJob(
            track_id=track.id,
            status="success" if candidates else "skipped",
            attempts=1,
            finished_at=mem.scraped_at,
        )
        session.add(job)
        await session.flush()
        for cand in candidates:
            source = str(cand.get("source") or "")
            payload = json.dumps(cand, ensure_ascii=False)
            session.add(
                CandidateRow(
                    job_id=job.id,
                    source=source,
                    source_id=str(cand.get("source_id") or ""),
                    score=float(cand.get("score") or 0),
                    payload=payload,
                    is_chosen=1 if cand.get("is_chosen") else 0,
                )
            )

        track.confidence = mem.confidence if mem.confidence is not None else track.confidence
        track.status = "applied" if mem.applied_at else ("matched" if candidates else "not_found")
        track.updated_at = utcnow()
        session.add(
            MemoryHit(
                track_id=track.id,
                memory_key=mem.key,
                library_key=mem.library_key,
                applied_at=mem.applied_at,
                restored_at=utcnow(),
            )
        )
        mem.hits += 1
        restored += 1
        applied += 1 if mem.applied_at else 0
        with_candidates += 1 if candidates else 0

    await session.flush()
    return {
        "restored": restored,
        "applied": applied,
        "with_candidates": with_candidates,
        "tracks": len(tracks),
    }


def _hint(mem: TrackMemory | None, key: str, same_library: bool) -> dict | None:
    if mem is None:
        return None
    return {
        "hit": True,
        "library_name": mem.library_name,
        "library_kind": mem.library_kind,
        "library_key": mem.library_key,
        "same_library": same_library,
        "rel_path": mem.rel_path,
        "scraped_at": mem.scraped_at,
        "applied_at": mem.applied_at,
        "confidence": mem.confidence,
        "candidate_count": len(json.loads(mem.candidates_json or "[]")),
        "hits": mem.hits,
        "key": key,
    }


async def hit_map(
    session: AsyncSession, track_ids: list[int], library: Library | None = None
) -> dict[int, dict]:
    """批量取曲目的档案提示（列表页一次查完，不做 N+1）。"""
    if not track_ids:
        return {}
    hits = (
        await session.execute(select(MemoryHit).where(MemoryHit.track_id.in_(track_ids)))
    ).scalars().all()
    if not hits:
        return {}
    keys = {h.memory_key for h in hits}
    mems = {
        m.key: m
        for m in (await session.execute(select(TrackMemory).where(TrackMemory.key.in_(keys)))).scalars().all()
    }
    current = library_key(library) if library is not None else None
    out: dict[int, dict] = {}
    for hit in hits:
        mem = mems.get(hit.memory_key)
        hint = _hint(mem, hit.memory_key, bool(current and mem and mem.library_key == current))
        if hint:
            out[hit.track_id] = hint
    return out


async def detail_hint(session: AsyncSession, track_id: int, library: Library | None = None) -> dict | None:
    return (await hit_map(session, [track_id], library)).get(track_id)


async def is_hit(session: AsyncSession, track_id: int) -> bool:
    return (
        await session.execute(select(func.count()).select_from(MemoryHit).where(MemoryHit.track_id == track_id))
    ).scalar_one() > 0


async def memory_stats(session: AsyncSession, library: Library | None = None) -> dict:
    """档案总览：总数、按归属库的分组、已复用数量、当前库提示。"""
    mems = list((await session.execute(select(TrackMemory).order_by(TrackMemory.scraped_at.desc()))).scalars().all())
    by_lib: dict[str, dict[str, Any]] = {}
    for m in mems:
        g = by_lib.setdefault(
            m.library_key,
            {"key": m.library_key, "name": m.library_name, "kind": m.library_kind, "count": 0, "last_scraped_at": None},
        )
        g["count"] += 1
        if g["last_scraped_at"] is None or (m.scraped_at and m.scraped_at > g["last_scraped_at"]):
            g["last_scraped_at"] = m.scraped_at

    # 已复用的曲目按当前资料库分组（hint 是「本库已复用 N 首」）
    rows = (
        await session.execute(
            select(Track.library_id, func.count())
            .join(MemoryHit, MemoryHit.track_id == Track.id)
            .group_by(Track.library_id)
        )
    ).all()
    restored_by_library = {int(lid): int(n) for lid, n in rows if lid is not None}

    key = library_key(library) if library is not None else None
    hint = by_lib.get(key) if key else None
    return {
        "total": len(mems),
        "libraries": sorted(by_lib.values(), key=lambda g: g["count"], reverse=True),
        "restored": int(sum(restored_by_library.values())),
        "restored_by_library": restored_by_library,
        "hint": hint,
        "recent": [
            {
                "filename": m.filename,
                "library_name": m.library_name,
                "scraped_at": m.scraped_at,
                "applied_at": m.applied_at,
                "confidence": m.confidence,
            }
            for m in mems[:8]
        ],
    }


async def hint_for_key(session: AsyncSession, key: str) -> dict | None:
    """添加资料库时提示「这个网盘之前刮削过 N 首」。"""
    rows = list(
        (await session.execute(select(TrackMemory).where(TrackMemory.library_key == key))).scalars().all()
    )
    if not rows:
        return None
    last = max((m.scraped_at for m in rows if m.scraped_at), default=None)
    return {"count": len(rows), "last_scraped_at": last, "name": rows[0].library_name}
