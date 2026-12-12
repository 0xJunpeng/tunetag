"""音源开关 / 凭据 / 连通性 / 字段级优先级。

凭据只写不读：``GET`` 返回 ``has_credentials`` 与**键名**（不给值），不回显原文。
自托管单用户也守这条——回显意味着它会被打进浏览器缓存和截图里。

「测试连接」用各源自己的探针查询：网易云/QQ 用「晴天 周杰伦」，Spotify 用
英文（中文查询在它的 catalog 里覆盖率差，测出来的失败是假失败）。测试失败
一律给中文提示，不把堆栈甩给用户。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..match import SETTING_KEY, full_matrix, merge_matrix
from ..models import SourceConfig, utcnow
from ..prefs import delete as prefs_delete
from ..prefs import get_json, set_json
from ..schemas import FieldPriorityUpdate, SourceUpdate
from ..sources import (
    REGISTRY,
    build_sources,
    decrypt_credentials,
    encrypt_credentials,
    ensure_defaults,
    source_info,
)
from ..sources.base import TrackQuery

router = APIRouter(prefix="/api/sources", tags=["sources"])

# 各源的探针查询。用真实歌名而不是 "test"——空结果不好分清"接口挂了"和"没这首歌"。
PROBES = {
    "netease": TrackQuery(title="晴天", artists=["周杰伦"]),
    "qq": TrackQuery(title="晴天", artists=["周杰伦"]),
    "qishui": TrackQuery(title="晴天", artists=["周杰伦"]),
    "spotify": TrackQuery(title="Shape of You", artists=["Ed Sheeran"]),
}


@router.get("")
async def list_sources(session: AsyncSession = Depends(get_session)):
    await ensure_defaults(session)
    rows = {r.name: r for r in (await session.execute(select(SourceConfig))).scalars()}
    return {"items": [source_info(rows.get(name), name) for name in REGISTRY]}


@router.get("/priority")
async def get_priority(session: AsyncSession = Depends(get_session)):
    """字段 × 语言的音源优先序。未覆盖的字段回默认值。"""
    matrix = merge_matrix(await get_json(session, SETTING_KEY, None))
    return {"matrix": full_matrix(matrix), "custom": await get_json(session, SETTING_KEY, None) is not None}


@router.put("/priority")
async def put_priority(payload: FieldPriorityUpdate, session: AsyncSession = Depends(get_session)):
    from ..match import DEFAULT_FIELD_PRIORITY

    unknown = [f for f in payload.fields if f not in DEFAULT_FIELD_PRIORITY]
    if unknown:
        raise HTTPException(
            400, detail={"code": "priority.unknown_field", "message": f"没有这些字段：{', '.join(unknown)}"}
        )
    bad = [
        f"{field}.{lang}:{src}"
        for field, langs in payload.fields.items()
        for lang, order in langs.items()
        for src in order
        if src not in REGISTRY
    ]
    if bad:
        raise HTTPException(400, detail={"code": "priority.unknown_source", "message": f"未知音源：{', '.join(bad)}"})
    await set_json(session, SETTING_KEY, payload.fields)
    await session.commit()
    matrix = merge_matrix(payload.fields)
    return {"matrix": full_matrix(matrix), "custom": True}


@router.delete("/priority")
async def reset_priority(session: AsyncSession = Depends(get_session)):
    await prefs_delete(session, SETTING_KEY)
    await session.commit()
    return {"matrix": full_matrix(merge_matrix(None)), "custom": False}


@router.get("/quota")
async def get_quota():
    from ..write import quota_snapshot

    return quota_snapshot()


@router.get("/config/effective")
async def effective_config(session: AsyncSession = Depends(get_session)):
    """把运行中的匹配/写入参数吐出来，UI 上「为什么这条没自动过」时有据可查。"""
    from .. import limits
    from ..config import get_settings

    s = get_settings()
    return {
        "match": {
            "auto_threshold": s.auto_threshold,
            "review_threshold": s.review_threshold,
            "search_limit": s.search_limit,
            "detail_top": s.detail_top,
            "lang": "zh / other",
        },
        "write": {
            "mode": s.write_mode,
            "id3_version": f"2.{s.id3_version}",
            "embed_cover_px": s.embed_cover_px,
            "write_folder_cover": s.write_folder_cover,
            "write_lrc": s.write_lrc,
            "daily_quota_gib": limits.get("daily_write_gib"),
        },
        "sources": [
            source_info(await session.get(SourceConfig, name), name) for name in REGISTRY
        ],
    }


@router.put("/{name}")
async def update_source(name: str, payload: SourceUpdate, session: AsyncSession = Depends(get_session)):
    if name not in REGISTRY:
        raise HTTPException(404, detail={"code": "source.unknown", "message": f"没有这个音源：{name}"})
    await ensure_defaults(session)
    row = await session.get(SourceConfig, name)
    if row is None:
        raise HTTPException(404, detail={"code": "source.unknown", "message": f"没有这个音源：{name}"})

    if payload.enabled is not None:
        row.enabled = 1 if payload.enabled else 0
    if payload.priority is not None:
        row.priority = payload.priority
    if payload.rate_limit is not None:
        row.rate_limit = payload.rate_limit

    creds = decrypt_credentials(row.credentials)
    if payload.cookie is not None:
        # 空字符串表示清除 cookie
        if payload.cookie:
            creds["cookie"] = payload.cookie
        else:
            creds.pop("cookie", None)
    if payload.credentials is not None:
        for key, value in payload.credentials.items():
            if value:
                creds[key] = value
            else:
                creds.pop(key, None)
    row.credentials = encrypt_credentials(creds) if creds else None
    row.updated_at = utcnow()
    await session.commit()

    from ..sources.http import set_qps

    set_qps(name, row.rate_limit)
    # 提示"配了凭据但源默认关闭"这种半配置状态
    info = source_info(row, name)
    info["ready"] = bool(row.enabled) and (name not in ("spotify", "qishui") or bool(creds))
    return info


@router.post("/{name}/test")
async def test_source(name: str, session: AsyncSession = Depends(get_session)):
    """真实搜一次。只看"能不能拿到结果"，不做字段完整性判定。"""
    if name not in REGISTRY:
        raise HTTPException(404, detail={"code": "source.unknown", "message": f"没有这个音源：{name}"})
    sources = await build_sources(session, only=[name])
    if not sources:
        return {"ok": False, "message": "该音源未启用，先打开开关"}
    src = sources[0]
    query = PROBES.get(name) or TrackQuery(title="晴天")
    try:
        cands = await src.search(query, limit=3)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
    finally:
        await src.close()
    if not cands:
        row = await session.get(SourceConfig, name)
        creds = decrypt_credentials(row.credentials if row else None)
        hint = "" if creds else "（没有配置凭据，可能需要）"
        return {"ok": False, "message": f"搜索无结果{hint}", "count": 0}
    first = cands[0]
    return {
        "ok": True,
        "count": len(cands),
        "sample": {
            "title": first.title,
            "artists": first.artists,
            "album": first.album,
            "duration": first.duration,
            "has_cover": bool(first.cover_url),
        },
        "message": f"拿到 {len(cands)} 条结果",
    }
