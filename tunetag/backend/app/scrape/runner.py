"""单曲刮削编排。

顺序是刻意的：

1. **先拿"当前值"**：``track_tag`` 里没有才去远程读文件标签。读不到就用文件名。
   这是脏库的常态，不是异常路径。
2. **搜索 → 粗排 → 补详情 → 精排**。QQ 的搜索接口不给时长，而时长是区分
   「晴天」和「晴天 (Live)」最硬的判据；不补详情，同名不同版本会挤在一起。
3. **共识加分放在最后**。它只影响"这条能不能自动应用"，不影响"哪条排第一"。
4. **一次刮削 = 一条 ``scrape_job`` + N 条 ``candidate``**。重刮不覆盖历史，
   用户能回看"上次为什么选了那条"。

不做自动写回：P2 的 auto 阈值只把状态标成 ``matched`` 并给 UI 一个"可自动"
标记。真正无人值守的批量写入放 P3——在没有 30 首基准集之前，自动改文件
是不负责任的。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..match import AUTO, NOT_FOUND, REVIEW, apply_consensus, build_query, decide, explain, score_candidate
from ..models import Candidate as CandidateRow
from ..models import Library, ScrapeJob, Track, TrackTag, utcnow
from ..sources import Candidate, SourceAdapter, SourceError, TrackQuery
from ..storage.base import StorageAdapter
from ..write.remote import read_tags_remote


@dataclass
class ScrapeOutcome:
    track_id: int
    status: str = "failed"
    confidence: float = 0.0
    bucket: str = NOT_FOUND
    candidate_count: int = 0
    best: dict | None = None
    query: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    elapsed: float = 0.0

    def as_dict(self) -> dict:
        return {
            "track_id": self.track_id,
            "status": self.status,
            "confidence": round(self.confidence, 4),
            "bucket": self.bucket,
            "candidate_count": self.candidate_count,
            "best": self.best,
            "query": self.query,
            "notes": self.notes,
            "elapsed": round(self.elapsed, 2),
        }


async def current_tags(session: AsyncSession, adapter: StorageAdapter | None, track: Track, refresh: bool = False) -> dict:
    """当前标签：DB 优先，DB 空（或要求刷新）时读文件。"""
    rows = (await session.execute(select(TrackTag).where(TrackTag.track_id == track.id))).scalars().all()
    if rows and not refresh:
        return {r.field: (r.value or "") for r in rows if r.value}

    if adapter is None or track.size is None:
        return {}

    tags = await read_tags_remote(adapter, track.rel_path, track.size)
    if not tags:
        return {}
    existing = {r.field: r for r in rows}
    for name, value in tags.items():
        row = existing.get(name)
        if row is None:
            session.add(
                TrackTag(track_id=track.id, field=name, value=value, origin="file", confidence=1.0, updated_at=utcnow())
            )
        elif row.origin != "apply":
            row.value = value
            row.origin = "file"
            row.updated_at = utcnow()
    await session.flush()
    return tags


async def _search_one(adapter: SourceAdapter, query: TrackQuery) -> tuple[list[Candidate], str | None]:
    try:
        return await adapter.search(query), None
    except SourceError as exc:
        return [], f"{adapter.label}: {exc.code} {exc.message}"
    except Exception as exc:  # noqa: BLE001 - 单源失败绝不能拖垮整曲
        return [], f"{adapter.label}: {type(exc).__name__}"


async def scrape_track(
    session: AsyncSession,
    library: Library,
    track: Track,
    sources: list[SourceAdapter],
    adapter: StorageAdapter | None = None,
    limit: int | None = None,
    refresh_tags: bool = False,
) -> ScrapeOutcome:
    t0 = time.time()
    settings = get_settings()
    outcome = ScrapeOutcome(track_id=track.id)

    tags = await current_tags(session, adapter, track, refresh=refresh_tags)
    query = build_query(track.rel_path, tags, duration=track.duration)
    outcome.query = {
        "title": query.title,
        "artists": query.artists,
        "album": query.album,
        "duration": query.duration,
        "from_tag": bool(tags.get("title")),
    }

    # ---- 1. 各源搜索（源间并发，源内限速）----
    results = await asyncio.gather(*(_search_one(src, query) for src in sources))
    pool: list[Candidate] = []
    for cands, note in results:
        if note:
            outcome.notes.append(note)
        pool.extend(cands)
    if not pool:
        outcome.status = "not_found"
        outcome.notes.append("所有源都没有返回结果")
        outcome.elapsed = time.time() - t0
        await _persist(session, track, query, [], outcome)
        return outcome

    for cand in pool:
        cand.score = score_candidate(query, cand)

    # ---- 2. 每个源补 top-N 详情。QQ 的搜索阶段没有时长，非补不可 ----
    by_source: dict[str, list[Candidate]] = {}
    for cand in pool:
        by_source.setdefault(cand.source, []).append(cand)

    detail_jobs: list[tuple[int, Candidate]] = []
    for cands in by_source.values():
        cands.sort(key=lambda c: c.score, reverse=True)
        for idx, cand in enumerate(cands[: settings.detail_top]):
            detail_jobs.append((id(cand), cand))

    adapters = {src.name: src for src in sources}
    detailed: dict[int, Candidate] = {}

    async def _detail(cand: Candidate) -> None:
        src = adapters.get(cand.source)
        if src is None:
            return
        try:
            full = await src.detail(cand.source_id)
        except Exception:  # noqa: BLE001 - 详情失败就保留搜索阶段的字段
            return
        if full is not None:
            detailed[id(cand)] = full

    if detail_jobs:
        await asyncio.gather(*(_detail(cand) for _, cand in detail_jobs))

    merged: list[Candidate] = []
    for cand in pool:
        full = detailed.get(id(cand))
        if full is None:
            merged.append(cand)
            continue
        # 详情缺的字段用搜索阶段的补（网易云详情有时不给某些字段）
        for name in ("title", "album", "duration", "cover_url"):
            if not getattr(full, name) and getattr(cand, name):
                setattr(full, name, getattr(cand, name))
        if not full.artists:
            full.artists = cand.artists
        full.field_origin = {**cand.field_origin, **full.field_origin}
        merged.append(full)

    for cand in merged:
        cand.score = score_candidate(query, cand)
    merged.sort(key=lambda c: c.score, reverse=True)

    consensus = apply_consensus(merged)
    if consensus:
        outcome.notes.append(f"{consensus} 组跨源共识")
        merged.sort(key=lambda c: c.score, reverse=True)

    # ---- 3. 分流 ----
    best = merged[0]
    outcome.confidence = best.score
    outcome.bucket = decide(best.score)
    outcome.status = "not_found" if outcome.bucket == NOT_FOUND else "matched"
    outcome.candidate_count = len(merged)
    outcome.best = {
        "source": best.source,
        "title": best.title,
        "artists": best.artists,
        "album": best.album,
        "duration": best.duration,
        "score": best.score,
        "has_cover": bool(best.cover_url),
        "has_lyrics": bool(best.lyrics),
    }

    await _persist(session, track, query, merged, outcome)
    outcome.elapsed = time.time() - t0
    return outcome


async def _persist(
    session: AsyncSession,
    track: Track,
    query: TrackQuery,
    candidates: list[Candidate],
    outcome: ScrapeOutcome,
) -> None:
    job = ScrapeJob(
        track_id=track.id,
        status="success" if candidates else "skipped",
        attempts=1,
        finished_at=utcnow(),
    )
    session.add(job)
    await session.flush()

    for cand in candidates:
        payload = cand.as_row()
        payload["lyrics"] = cand.lyrics
        payload["explain"] = explain(query, cand)
        session.add(
            CandidateRow(
                job_id=job.id,
                source=cand.source,
                source_id=cand.source_id,
                score=cand.score,
                payload=json.dumps(payload, ensure_ascii=False),
                is_chosen=1 if outcome.best and cand.source == outcome.best["source"] and cand.title == outcome.best["title"] else 0,
            )
        )

    track.status = outcome.status
    track.confidence = round(outcome.confidence, 4)
    track.updated_at = utcnow()
    await session.flush()


async def scrape_many(
    session: AsyncSession,
    library: Library,
    tracks: list[Track],
    sources: list[SourceAdapter],
    adapter: StorageAdapter | None = None,
    progress=None,
) -> list[ScrapeOutcome]:
    """串行逐曲。

    为什么不并发：SQLite 的 async session 既不是线程安全也不是协程安全，
    多曲目并发会让每条曲目各自 flush（P1 踩过 ``Session is already flushing``）。
    曲目内已经有多源并发了，瓶颈在源的 QPS 上，曲目级并发收益很小。
    """
    out: list[ScrapeOutcome] = []
    total = len(tracks)
    for idx, track in enumerate(tracks, start=1):
        try:
            result = await scrape_track(session, library, track, sources, adapter)
        except Exception as exc:  # noqa: BLE001
            result = ScrapeOutcome(track_id=track.id, notes=[f"{type(exc).__name__}: {exc}"])
            track.status = "failed"
        out.append(result)
        await session.commit()
        if progress:
            await progress(idx, total, f"已刮 {idx}/{total}，命中 {sum(1 for r in out if r.status == 'matched')}")
    return out


# ---------------------------------------------------------------- 读回候选


def candidate_from_payload(payload: dict) -> Candidate:
    return Candidate(
        source=str(payload.get("source") or ""),
        source_id=str(payload.get("source_id") or ""),
        title=payload.get("title") or "",
        artists=list(payload.get("artists") or []),
        album=payload.get("album"),
        album_artist=payload.get("album_artist"),
        duration=payload.get("duration"),
        track_no=payload.get("track_no"),
        track_total=payload.get("track_total"),
        disc_no=payload.get("disc_no"),
        year=payload.get("year"),
        genre=payload.get("genre"),
        composer=payload.get("composer"),
        isrc=payload.get("isrc"),
        lyrics=payload.get("lyrics"),
        cover_url=payload.get("cover_url"),
        field_origin=dict(payload.get("field_origin") or {}),
        raw=payload,
        score=float(payload.get("score") or 0.0),
    )


async def latest_scrape_job(session: AsyncSession, track_id: int) -> ScrapeJob | None:
    return (
        await session.execute(
            select(ScrapeJob).where(ScrapeJob.track_id == track_id).order_by(ScrapeJob.id.desc()).limit(1)
        )
    ).scalar_one_or_none()


async def load_candidates(session: AsyncSession, track_id: int, job_id: int | None = None) -> list[Candidate]:
    if job_id is None:
        job = await latest_scrape_job(session, track_id)
        if job is None:
            return []
        job_id = job.id
    rows = (
        await session.execute(select(CandidateRow).where(CandidateRow.job_id == job_id).order_by(CandidateRow.score.desc()))
    ).scalars().all()
    out: list[Candidate] = []
    for row in rows:
        try:
            payload = json.loads(row.payload)
        except json.JSONDecodeError:
            continue
        cand = candidate_from_payload(payload)
        cand.score = row.score
        out.append(cand)
    return out


async def suggest_for_track(session: AsyncSession, track: Track) -> dict:
    """给 UI 的"建议值"：逐字段按音源优先级取，不是整条候选照搬。"""
    from ..match import SETTING_KEY, detect_lang, merge_matrix, suggest_fields
    from ..prefs import get_json

    matrix = merge_matrix(await get_json(session, SETTING_KEY, None))
    # 语言档看路径而不是候选标题：外语歌常带中文译名（"Shape of You" 在中文库里
    # 叫《 Shape of You》或带中文副标题），路径上的艺人是更好的判据。
    lang = detect_lang(track.rel_path)
    cands = await load_candidates(session, track.id)
    if not cands:
        rows = (await session.execute(select(TrackTag).where(TrackTag.track_id == track.id))).scalars().all()
        return {
            "top_score": 0.0,
            "bucket": NOT_FOUND,
            "lang": lang,
            "fields": {r.field: {"field": r.field, "value": r.value, "origin": r.origin, "confidence": 1.0} for r in rows},
        }
    rows = (await session.execute(select(TrackTag).where(TrackTag.track_id == track.id))).scalars().all()
    current = {r.field: (r.value or "") for r in rows}
    merged = suggest_fields(cands, current, lang=lang, matrix=matrix)
    top = max((c.score for c in cands), default=0.0)
    return {
        "top_score": round(top, 4),
        "bucket": decide(top),
        "lang": lang,
        "fields": {
            name: {"field": name, "value": m.value, "origin": m.origin, "confidence": m.confidence}
            for name, m in merged.items()
        },
    }

