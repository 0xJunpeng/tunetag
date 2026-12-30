"""资料库：增删查、能力探测、目录树。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.crypto import encrypt
from ..db import get_session
from ..jobs import enqueue_scan
from ..memory import hint_for_key, library_key
from ..models import Entry, Library, Track
from ..schemas import LibraryCreate, LibraryOut, TreeNode
from ..storage import create_adapter
from ..storage.base import CAP_NAMES, CAP_PUT, Capabilities, StorageError, merge_capabilities

router = APIRouter(prefix="/api/libraries", tags=["libraries"])


def _to_out(library: Library, track_count: int = 0, dir_count: int = 0, memory_hint: dict | None = None) -> LibraryOut:
    config = json.loads(library.config_json or "{}")
    bits = library.capabilities
    caps = [name for bit, name in CAP_NAMES.items() if bits & bit]
    return LibraryOut(
        id=library.id,
        name=library.name,
        kind=library.kind,
        root=library.root,
        writable=bool(library.writable),
        capabilities=caps,
        notes=config.get("_notes", []),
        created_at=library.created_at,
        last_scan_at=library.last_scan_at,
        track_count=track_count,
        dir_count=dir_count,
        memory_hint=memory_hint,
    )


@router.get("", response_model=list[LibraryOut])
async def list_libraries(session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(Library).order_by(Library.id))).scalars().all()
    track_counts = dict(
        (await session.execute(select(Track.library_id, func.count()).group_by(Track.library_id))).all()
    )
    dir_counts = dict(
        (
            await session.execute(
                select(Entry.library_id, func.count()).where(Entry.kind == "folder").group_by(Entry.library_id)
            )
        ).all()
    )
    return [_to_out(lib, track_counts.get(lib.id, 0), dir_counts.get(lib.id, 0)) for lib in rows]


@router.post("", response_model=LibraryOut, status_code=status.HTTP_201_CREATED)
async def create_library(payload: LibraryCreate, session: AsyncSession = Depends(get_session)):
    if payload.kind == "local":
        root = payload.root.strip()
        if not root:
            raise HTTPException(400, detail={"code": "library.root_required", "message": "本地库必须填绝对路径"})
        config: dict = {}
    else:
        url = (payload.url or payload.root).strip()
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, detail={"code": "library.url_invalid", "message": "服务地址必须以 http(s):// 开头"})
        root = url
        config = {"url": url, "username": payload.username, "password": encrypt(payload.password) if payload.password else ""}

    library = Library(name=payload.name, kind=payload.kind, root=root, config_json=json.dumps(config))
    adapter = None
    try:
        adapter = create_adapter(library)
        caps = await adapter.test(write=payload.probe_write)
    except StorageError as exc:
        raise HTTPException(400, detail={"code": exc.code, "message": exc.message}) from exc
    finally:
        if adapter is not None:
            await adapter.close()

    config["_notes"] = caps.notes
    library.config_json = json.dumps(config)
    library.capabilities = caps.bits
    library.writable = 1 if caps.has(CAP_PUT) else 0

    session.add(library)
    await session.commit()
    await session.refresh(library)
    # 重新添加同一个网盘时立刻给出「之前刮削过 N 首」的提示，别等扫描完
    hint = await hint_for_key(session, library_key(library))
    return _to_out(library, memory_hint=hint)


@router.get("/{library_id}", response_model=LibraryOut)
async def get_library(library_id: int, session: AsyncSession = Depends(get_session)):
    library = await session.get(Library, library_id)
    if library is None:
        raise HTTPException(404, detail={"code": "library.not_found", "message": "资料库不存在"})
    return _to_out(library)


@router.post("/{library_id}/test")
async def test_library(library_id: int, probe_write: bool = False, session: AsyncSession = Depends(get_session)):
    library = await session.get(Library, library_id)
    if library is None:
        raise HTTPException(404, detail={"code": "library.not_found", "message": "资料库不存在"})
    adapter = create_adapter(library)
    try:
        caps = await adapter.test(write=probe_write)
    except StorageError as exc:
        raise HTTPException(400, detail={"code": exc.code, "message": exc.message}) from exc
    finally:
        await adapter.close()
    library.capabilities = merge_capabilities(library.capabilities, caps, probe_write)
    library.writable = 1 if (library.capabilities & CAP_PUT) else 0
    config = json.loads(library.config_json or "{}")
    config["_notes"] = caps.notes
    library.config_json = json.dumps(config)
    await session.commit()
    return {"id": library.id, **caps.as_dict()}


@router.delete("/{library_id}", status_code=204)
async def delete_library(library_id: int, session: AsyncSession = Depends(get_session)):
    library = await session.get(Library, library_id)
    if library is None:
        raise HTTPException(404, detail={"code": "library.not_found", "message": "资料库不存在"})
    # 这两个外键没写 ON DELETE：先断掉自引用目录链和曲目→目录的引用，
    # 再让 library 的 cascade 去清 entries / tracks，否则 SQLite 会报
    # FOREIGN KEY constraint failed（删 entry 时还有子 entry 指着它）。
    await session.execute(update(Track).where(Track.library_id == library_id).values(entry_id=None))
    await session.execute(update(Entry).where(Entry.library_id == library_id).values(parent_id=None))
    await session.delete(library)
    await session.commit()


@router.post("/{library_id}/scan")
async def trigger_scan(library_id: int, force: bool = False, session: AsyncSession = Depends(get_session)):
    library = await session.get(Library, library_id)
    if library is None:
        raise HTTPException(404, detail={"code": "library.not_found", "message": "资料库不存在"})
    job = await enqueue_scan(session, library_id, force=force)
    await session.commit()
    return {"job_id": job.id, "status": job.status}


@router.get("/{library_id}/tree", response_model=TreeNode)
async def get_tree(
    library_id: int,
    depth: int = Query(2, ge=1, le=12),
    session: AsyncSession = Depends(get_session),
):
    library = await session.get(Library, library_id)
    if library is None:
        raise HTTPException(404, detail={"code": "library.not_found", "message": "资料库不存在"})

    entries = (
        await session.execute(select(Entry).where(Entry.library_id == library_id).order_by(Entry.rel_path))
    ).scalars().all()
    tracks = {
        t.rel_path: t
        for t in (await session.execute(select(Track).where(Track.library_id == library_id))).scalars().all()
    }

    nodes: dict[str, TreeNode] = {"": TreeNode(rel_path="", name=library.name, kind="folder")}
    # 目录与图片来自 entry 表
    for entry in entries:
        if entry.kind == "audio":
            continue
        nodes[entry.rel_path] = TreeNode(
            rel_path=entry.rel_path,
            name=entry.name,
            kind=entry.kind,  # type: ignore[arg-type]
            size=entry.size or 0,
            mtime=entry.mtime,
        )

    # 音频节点来自 track 表，不是 entry 表：
    # 文件被移走/删掉后 entry 行还在（软删除），拿 entry 建树会留下一堆
    # 点进去空空的「幽灵文件」。track 才有状态，也才应该出现在列表里。
    for track in tracks.values():
        nodes[track.rel_path] = TreeNode(
            rel_path=track.rel_path,
            name=track.rel_path.rsplit("/", 1)[-1],
            kind="audio",
            size=track.size or 0,
            mtime=track.mtime,
            format=track.format,
            duration=track.duration,
            bitrate=track.bitrate,
            audio_hash=track.audio_hash,
            status_counts={track.status: 1},
            audio_count=1,
        )

    # 自底向上汇总：按路径深度倒序，父节点必然在子节点之后处理
    for rel in sorted(nodes, key=lambda r: -(r.count("/") + 1)):
        if not rel:
            continue
        node = nodes[rel]
        parent = nodes.get(rel.rsplit("/", 1)[0] if "/" in rel else "")
        if parent is None:
            continue
        parent.audio_count += node.audio_count
        for key, value in node.status_counts.items():
            parent.status_counts[key] = parent.status_counts.get(key, 0) + value

    # 挂树：只吐到 depth 层，深层节点仍参与上面的计数
    for rel, node in nodes.items():
        if not rel:
            continue
        if rel.count("/") + 1 > depth:
            continue
        parent = nodes.get(rel.rsplit("/", 1)[0] if "/" in rel else "")
        if parent is not None:
            parent.children.append(node)

    for node in nodes.values():
        if node.kind == "folder":
            node.children.sort(key=lambda n: (n.kind != "folder", n.name))
    return nodes[""]
