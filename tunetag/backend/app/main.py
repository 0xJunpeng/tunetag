"""FastAPI 应用工厂。

启动顺序有讲究：
1. ``init_schema()`` —— 先保证表在，再让 worker 去捡任务
2. ``runner.start()`` —— worker 起来就会立刻捡到进程重启前没跑完的任务
3. 前端静态文件（构建过才挂）放最后，避免抢占 ``/api``
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .api import backup as backup_api
from .api import jobs as jobs_api
from .api import libraries as libraries_api
from .api import logs as logs_api
from .api import settings as settings_api
from .api import sources as sources_api
from .api import stats as stats_api
from .api import tracks as tracks_api
from .config import get_settings
from .db import get_engine, get_session_factory, init_schema, ping
from . import limits
from .jobs import runner
from .sources import ensure_defaults


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_schema()
    async with get_session_factory()() as session:
        await ensure_defaults(session)
        await limits.load_from_db(session)
    await runner.start()
    try:
        yield
    finally:
        await runner.stop()
        await get_engine().dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="TuneTag",
        version=__version__,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in settings.cors_origins.split(",") if o.strip()],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(libraries_api.router)
    app.include_router(tracks_api.router)
    app.include_router(jobs_api.router)
    app.include_router(stats_api.router)
    app.include_router(sources_api.router)
    app.include_router(logs_api.router)
    app.include_router(backup_api.router)
    app.include_router(settings_api.router)

    # ---- 错误文案（P4：说人话，不甩堆栈）----
    # 前端统一读 detail.message；FastAPI 默认的 422 detail 是一串 dict，
    # 直接展示会变成 "[{'loc': ...}]"。这里翻成一句中文。
    @app.exception_handler(RequestValidationError)
    async def bad_request(_request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in (first.get("loc") or ())[1:]) or "参数"
        return JSONResponse(
            status_code=400,
            content={"detail": {"code": "bad_request", "message": f"参数「{loc}」不对，请检查一下输入"}},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request, exc: StarletteHTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            return JSONResponse(status_code=exc.status_code, content={"detail": detail})
        if exc.status_code == 404:
            message = "没找到这个页面或接口（检查地址是否写错）"
        elif exc.status_code == 405:
            message = "这个操作方式不支持（刷新页面再试一次）"
        else:
            message = str(detail) or "请求没能完成，请稍后再试"
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": {"code": f"http.{exc.status_code}", "message": message}},
        )

    @app.get("/api/health")
    async def health():
        try:
            await ping()
            db = "ok"
        except Exception as exc:  # noqa: BLE001
            db = f"error: {type(exc).__name__}"
        data_ok = os.access(settings.data_dir, os.W_OK)
        return {
            "status": "ok" if db == "ok" and data_ok else "degraded",
            "version": __version__,
            "db": db,
            "data_dir": str(settings.data_dir),
            "data_writable": data_ok,
            "worker_job": runner.current_job_id,
        }

    # 前端产物可能在这两个位置：
    #   仓库里   tunetag/web/dist
    #   镜像里   /app/web/dist（backend 内容放在 /app）
    here = Path(__file__).resolve()
    dist = next(
        (d for d in (here.parent.parent / "web" / "dist", here.parent.parent.parent / "web" / "dist") if d.is_dir()),
        None,
    )
    if dist is not None:
        if (dist / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        @app.get("/{path:path}")
        async def spa(path: str):  # noqa: ANN202
            if path.startswith("api/"):
                return JSONResponse(
                    {"detail": {"code": "http.404", "message": "没有这个接口（检查地址是否写错）"}},
                    status_code=404,
                )
            candidate = dist / path
            if path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(dist / "index.html")

    return app


app = create_app()
