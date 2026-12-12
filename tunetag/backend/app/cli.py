"""命令行入口：不开服务也能扫库、看结果。

    python -m app.cli init
    python -m app.cli add-local /path/to/music --name 本地库
    python -m app.cli add-webdav https://host/webdav/ --user u --password p --name 网盘
    python -m app.cli scan 1 [--force]
    python -m app.cli stats

扫描日志直接打在终端——P1 阶段它的实际用途就是「跑一遍真库看结论」。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

import typer
from sqlalchemy import select

from .config import get_settings
from .db import get_session_factory, init_schema
from .models import Entry, Job, Library, Track
from .core.crypto import encrypt
from .scan.scanner import scan_library
from .storage import create_adapter
from .storage.base import CAP_PUT, merge_capabilities

app = typer.Typer(help="TuneTag CLI", no_args_is_help=True)


def _run(coro):
    return asyncio.run(coro)


@app.command("init")
def cmd_init() -> None:
    _run(init_schema())
    typer.echo(f"数据库就绪：{get_settings().database_url}")


@app.command("add-local")
def cmd_add_local(path: str, name: str = "本地库") -> None:
    async def _inner():
        await init_schema()
        factory = get_session_factory()
        async with factory() as session:
            lib = Library(name=name, kind="local", root=path, config_json="{}")
            session.add(lib)
            await session.commit()
            await session.refresh(lib)
        async with factory() as session:
            lib = await session.get(Library, lib.id)
            adapter = create_adapter(lib)
            caps = await adapter.test(write=True)
            await adapter.close()
            lib.capabilities = caps.bits
            lib.writable = 1 if caps.has(CAP_PUT) else 0
            await session.commit()
            typer.echo(f"已添加 #{lib.id} {lib.name} 能力={caps.as_dict()['capabilities']}")

    _run(_inner())


@app.command("add-webdav")
def cmd_add_webdav(
    url: str,
    user: str = typer.Option("", "--user"),
    password: str = typer.Option("", "--password", help="留空则读 TUNETAG_WEBDAV_PASSWORD，避免密码进 shell 历史"),
    name: str = "网盘",
    probe_write: bool = typer.Option(False, "--probe-write", help="在库里建 .tunetag-probe/ 测试写能力"),
) -> None:
    if not password:
        import os

        password = os.environ.get("TUNETAG_WEBDAV_PASSWORD", "")
    if not user:
        import os

        user = os.environ.get("TUNETAG_WEBDAV_USER", "")

    async def _inner():
        await init_schema()
        factory = get_session_factory()
        config = {"url": url, "username": user, "password": encrypt(password) if password else ""}
        async with factory() as session:
            lib = Library(name=name, kind="webdav", root=url, config_json=json.dumps(config))
            adapter = create_adapter(lib)
            try:
                caps = await adapter.test(write=probe_write)
            finally:
                await adapter.close()
            config["_notes"] = caps.notes
            lib.config_json = json.dumps(config)
            lib.capabilities = caps.bits
            lib.writable = 1 if caps.has(CAP_PUT) else 0
            session.add(lib)
            await session.commit()
            await session.refresh(lib)
            typer.echo(f"已添加 #{lib.id} {lib.name}")
            typer.echo(json.dumps(caps.as_dict(), ensure_ascii=False, indent=2))

    _run(_inner())


@app.command("test")
def cmd_test(library_id: int, probe_write: bool = typer.Option(False, "--probe-write")) -> None:
    async def _inner():
        await init_schema()
        factory = get_session_factory()
        async with factory() as session:
            lib = await session.get(Library, library_id)
            if lib is None:
                typer.echo(f"没有 #{library_id}", err=True)
                raise typer.Exit(1)
            adapter = create_adapter(lib)
            try:
                caps = await adapter.test(write=probe_write)
            finally:
                await adapter.close()
            lib.capabilities = merge_capabilities(lib.capabilities, caps, probe_write)
            lib.writable = 1 if (lib.capabilities & CAP_PUT) else 0
            config = json.loads(lib.config_json or "{}")
            config["_notes"] = caps.notes
            lib.config_json = json.dumps(config)
            await session.commit()
            typer.echo(json.dumps(caps.as_dict(), ensure_ascii=False, indent=2))

    _run(_inner())


@app.command("scan")
def cmd_scan(library_id: int, force: bool = typer.Option(False, "--force", help="忽略目录 mtime，全量重列")) -> None:
    async def _inner():
        await init_schema()
        factory = get_session_factory()
        async with factory() as session:
            lib = await session.get(Library, library_id)
            if lib is None:
                typer.echo(f"没有 #{library_id}", err=True)
                raise typer.Exit(1)

            t0 = time.time()
            last = [0.0]

            async def progress(done: int, total: int, message: str) -> None:
                now = time.time()
                if now - last[0] < 1.0:
                    return
                last[0] = now
                typer.echo(f"  [{now - t0:6.1f}s] {message}")

            stats = await scan_library(session, lib, force=force, progress=progress)
            typer.echo(json.dumps(stats.as_dict(), ensure_ascii=False, indent=2))

    _run(_inner())


@app.command("scrape")
def cmd_scrape(
    library_id: int,
    track: list[int] = typer.Option(None, "--track", help="只刮这几首（可重复）"),
    dir: str = typer.Option("", "--dir", help="只刮这个目录（含子目录）"),
    limit: int = typer.Option(0, "--limit", help="最多几首，0 = 不限"),
    refresh: bool = typer.Option(False, "--refresh", help="重新从文件读标签"),
) -> None:
    """跑一遍刮削，把每首的分数与 top 候选打出来。调命中率主要靠它。"""

    async def _inner():
        from sqlalchemy import select

        from .scrape.runner import scrape_many
        from .sources import build_sources

        await init_schema()
        factory = get_session_factory()
        async with factory() as session:
            lib = await session.get(Library, library_id)
            if lib is None:
                typer.echo(f"没有 #{library_id}", err=True)
                raise typer.Exit(1)
            sources = await build_sources(session)
            if not sources:
                typer.echo("没有启用的音源", err=True)
                raise typer.Exit(1)

            stmt = select(Track).where(Track.library_id == library_id, Track.status != "missing")
            if track:
                stmt = stmt.where(Track.id.in_(track))
            if dir:
                stmt = stmt.where(Track.rel_path.like(dir.rstrip("/") + "/%"))
            if limit:
                stmt = stmt.limit(limit)
            rows = list((await session.execute(stmt.order_by(Track.rel_path))).scalars().all())

            adapter = create_adapter(lib)
            t0 = time.time()
            try:
                outcomes = await scrape_many(session, lib, rows, sources, adapter)
            finally:
                await adapter.close()

            for o in outcomes:
                tr = await session.get(Track, o.track_id)
                best = o.best or {}
                typer.echo(
                    f"  {o.confidence:0.3f} [{o.bucket:9s}] {tr.rel_path if tr else o.track_id}"
                    f"  ← {best.get('source', '-')} {best.get('title', '')}"
                )
                for note in o.notes:
                    typer.echo(f"        · {note}")
            hit = sum(1 for o in outcomes if o.status == "matched")
            auto = sum(1 for o in outcomes if o.bucket == "auto")
            typer.echo(
                f"\n{len(outcomes)} 首，命中 {hit}（{hit / max(1, len(outcomes)):.0%}），"
                f"可自动 {auto}，耗时 {time.time() - t0:.1f}s"
            )

    _run(_inner())


@app.command("apply")
def cmd_apply(
    track_id: int,
    auto: bool = typer.Option(True, "--auto/--no-auto", help="用建议值（默认）；给定 --fields 时忽略"),
    fields: str = typer.Option("", "--fields", help='JSON，例如 {"album":"叶惠美"}'),
    write: bool = typer.Option(False, "--write", help="真写；默认只预览"),
) -> None:
    """单曲写入（默认预览）。"""

    async def _inner():
        from .scrape.runner import suggest_for_track
        from .write.apply import apply_fields

        await init_schema()
        factory = get_session_factory()
        async with factory() as session:
            tr = await session.get(Track, track_id)
            if tr is None:
                typer.echo(f"没有曲目 #{track_id}", err=True)
                raise typer.Exit(1)
            lib = await session.get(Library, tr.library_id)
            if lib is None:
                raise typer.Exit(1)

            values = json.loads(fields) if fields else {}
            if not values and auto:
                sug = await suggest_for_track(session, tr)
                values = {
                    k: v["value"]
                    for k, v in sug["fields"].items()
                    if v.get("value") and str(v.get("origin", "")).startswith("suggest")
                }
            if not values:
                typer.echo("没有可写字段")
                raise typer.Exit(0)

            typer.echo(f"将写入 {len(values)} 个字段：{json.dumps(values, ensure_ascii=False)[:300]}")
            result = await apply_fields(session, lib, tr, values, mode="write" if write else "preview")
            await session.commit()
            typer.echo(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))

    _run(_inner())


@app.command("rollback")
def cmd_rollback(track_id: int, log_id: int = typer.Option(0, "--log", help="0 = 最近一条成功的写入")) -> None:
    async def _inner():
        from sqlalchemy import select

        from .models import ApplyLog
        from .write.apply import rollback

        await init_schema()
        factory = get_session_factory()
        async with factory() as session:
            tr = await session.get(Track, track_id)
            if tr is None:
                typer.echo(f"没有曲目 #{track_id}", err=True)
                raise typer.Exit(1)
            lib = await session.get(Library, tr.library_id)
            target = log_id
            if not target:
                row = (
                    await session.execute(
                        select(ApplyLog)
                        .where(ApplyLog.track_id == track_id, ApplyLog.ok == 1)
                        .order_by(ApplyLog.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if row is None:
                    typer.echo("没有可回滚的写入记录")
                    raise typer.Exit(0)
                target = row.id
            result = await rollback(session, lib, tr, target)
            await session.commit()
            typer.echo(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))

    _run(_inner())


@app.command("stats")
def cmd_stats() -> None:
    async def _inner():
        await init_schema()
        factory = get_session_factory()
        async with factory() as session:
            from sqlalchemy import func, select

            libs = (await session.execute(select(Library))).scalars().all()
            for lib in libs:
                tracks = (await session.execute(select(func.count()).select_from(Track).where(Track.library_id == lib.id))).scalar_one()
                dirs = (
                    await session.execute(
                        select(func.count()).select_from(Entry).where(Entry.library_id == lib.id, Entry.kind == "folder")
                    )
                ).scalar_one()
                size = (
                    await session.execute(select(func.coalesce(func.sum(Track.size), 0)).where(Track.library_id == lib.id))
                ).scalar_one()
                typer.echo(f"#{lib.id} {lib.name} [{lib.kind}] 目录 {dirs} 曲目 {tracks} {size / 1024**3:.1f} GiB")
            jobs = (await session.execute(select(Job).order_by(Job.id.desc()).limit(5))).scalars().all()
            for job in jobs:
                typer.echo(f"  job {job.id} {job.kind} {job.status} {job.done}/{job.total} {job.message or ''}")

    _run(_inner())


@app.command("job")
def cmd_job(
    job_id: int = typer.Argument(0, help="0 = 只看任务列表"),
    action: str = typer.Option("show", "--do", help="show / items / pause / resume / cancel / retry"),
    only_failed: bool = typer.Option(True, "--only-failed/--all", help="retry 时是否只重跑失败项"),
) -> None:
    """任务查看与控制。无人值守跑批时，用它在中途查看进度或叫停。

    注意：CLI 只改数据库里的任务状态，**真正干活的是服务进程里的 worker**。
    所以 ``pause`` 之后要看服务日志（或 ``--do show``）确认它真的停了。
    """

    async def _inner():
        from .jobs import job_counts, reset_items

        await init_schema()
        factory = get_session_factory()
        async with factory() as session:
            if not job_id:
                rows = (await session.execute(select(Job).order_by(Job.id.desc()).limit(15))).scalars().all()
                for job in rows:
                    counts = await job_counts(session, job.id)
                    detail = " ".join(f"{k}={v}" for k, v in sorted(counts.items()))
                    typer.echo(f"  #{job.id:<4} {job.kind:9s} {job.status:9s} {job.done}/{job.total}  {detail}")
                    if job.message:
                        typer.echo(f"        {job.message}")
                return

            job = await session.get(Job, job_id)
            if job is None:
                typer.echo(f"没有任务 #{job_id}", err=True)
                raise typer.Exit(1)

            if action == "pause":
                if job.status not in ("running", "pending"):
                    typer.echo(f"#{job_id} 当前是 {job.status}，不能暂停", err=True)
                    raise typer.Exit(1)
                job.status = "paused"
            elif action == "resume":
                job.status = "pending"
                job.finished_at = None
            elif action == "cancel":
                job.status = "cancelled"
            elif action == "retry":
                reset = await reset_items(session, job, only_failed=only_failed)
                typer.echo(f"已重置 {reset} 条")
            elif action == "items":
                from .models import JobItem

                rows = (
                    await session.execute(select(JobItem).where(JobItem.job_id == job_id).order_by(JobItem.id))
                ).scalars().all()
                for item in rows:
                    line = f"  {item.status:8s} #{item.track_id} attempts={item.attempts}"
                    if item.error_code:
                        line += f" {item.error_code}: {item.error_msg or ''}"
                    typer.echo(line)
                return
            await session.commit()
            await session.refresh(job)
            typer.echo(f"#{job.id} {job.kind} → {job.status}  {job.done}/{job.total}  {job.message or ''}")

    _run(_inner())


if __name__ == "__main__":
    sys.exit(app())
