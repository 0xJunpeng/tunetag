"""请求/响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class LibraryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["local", "webdav", "alist"] = "local"
    # local：绝对路径；webdav/alist：服务器地址（alist 也是 WebDAV 接口）
    root: str = ""
    url: str | None = None
    username: str = ""
    password: str = ""
    # 建立时是否跑写能力探测（会在库里建 .tunetag-probe/ 再删掉）
    probe_write: bool = False


class LibraryOut(BaseModel):
    id: int
    name: str
    kind: str
    root: str
    writable: bool
    capabilities: list[str]
    notes: list[str] = []
    created_at: datetime | None = None
    last_scan_at: datetime | None = None
    track_count: int = 0
    dir_count: int = 0
    # 添加资料库时的档案提示："这个网盘之前刮削过 N 首"
    memory_hint: dict | None = None


class TreeNode(BaseModel):
    rel_path: str
    name: str
    kind: Literal["folder", "audio", "image"]
    size: int = 0
    mtime: float | None = None
    audio_count: int = 0
    status_counts: dict[str, int] = {}
    format: str | None = None
    duration: float | None = None
    bitrate: int | None = None
    audio_hash: str | None = None
    children: list["TreeNode"] = []


class TrackOut(BaseModel):
    id: int
    library_id: int
    rel_path: str
    name: str
    format: str | None = None
    duration: float | None = None
    bitrate: int | None = None
    sample_rate: int | None = None
    channels: int | None = None
    size: int | None = None
    status: str
    confidence: float | None = None
    audio_hash: str | None = None
    audio_hash_bytes: int | None = None
    match_by: str | None = None
    last_seen_at: datetime | None = None
    # 刮削档案：这首是否复用了历史成果、来自哪个库、何时刮削
    memory_hit: bool = False
    memory_from: str | None = None
    memory_scraped_at: datetime | None = None
    memory_same_library: bool = False


class TrackPage(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[TrackOut]


class JobOut(BaseModel):
    id: int
    kind: str
    library_id: int | None
    status: str
    total: int
    done: int
    message: str | None = None
    error_code: str | None = None
    error_msg: str | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # 逐条状态计数：success / failed / skipped / pending，UI 用它显示"成功 N，失败 M"
    counts: dict[str, int] = {}
    options: dict = {}


class CurrentJobsOut(BaseModel):
    """「当前任务」入口的数据：正在跑的（可能不止一个）+ 最近结束的一个。

    前端刷新页面时靠它把进度条找回来，不必依赖浏览器内存里的任务 id。
    """

    active: list[JobOut] = []
    recent: JobOut | None = None


class StatsOut(BaseModel):
    libraries: int
    tracks: int
    size_bytes: int
    duration_seconds: float
    by_status: dict[str, int]
    by_format: dict[str, int]
    audio_hash_coverage: float
    last_scan_at: datetime | None = None
    scrape: dict = {}
    quota: dict = {}


# ---------------------------------------------------------------- P2


class ScrapeRequest(BaseModel):
    """单曲不传 track_ids 就是当前这一首；批量用 track_ids 或 dir/status。

    ``sources`` 指定本次只用哪几个源，例如 ``["qq"]``。不传 = 所有启用中的源。
    这是"按源单独跑一批"的入口：不需要跑到设置页把其他源逐个关掉再打开。
    """

    track_ids: list[int] | None = None
    library_id: int | None = None
    dir: str | None = None
    status_filter: str | None = None
    limit: int | None = Field(None, ge=1, le=5000)
    refresh_tags: bool = False
    sources: list[str] | None = None
    # 默认跳过已复用刮削档案的曲目，不重复向音源发请求；显式关掉可强制重刮
    skip_memory: bool = True


class ApplyRequest(BaseModel):
    # 逐字段：键存在 = 写；值为 null = 删除该字段；键不存在 = 保留原样
    fields: dict[str, str | None] = {}
    mode: Literal["preview", "write"] = "preview"
    cover_url: str | None = None
    # 用户上传封面的令牌（POST /tracks/{id}/cover 返回）。优先级高于 cover_url。
    cover_upload: str | None = None
    remove_cover: bool = False
    # 备用：详情接口拿不到封面 URL 时，用来源 + id 再取一次
    cover_source: str | None = None
    cover_source_id: str | None = None
    # 附属文件开关：None = 跟全局设置走；False = 这次不生成 .lrc / 封面文件
    write_lrc: bool | None = None
    write_folder_cover: bool | None = None


class BatchApplyItem(BaseModel):
    track_id: int
    fields: dict[str, str | None] = {}
    cover_url: str | None = None


class BatchApplyRequest(BaseModel):
    items: list[BatchApplyItem] | None = None
    track_ids: list[int] | None = None
    library_id: int | None = None
    dir: str | None = None
    # 只有 top score 达到这个分数的曲目才进写入队列。
    # 0.86 = 只写自动档；0.60 = 连人工队列一起写（"一键写入"）
    min_confidence: float = Field(0.86, ge=0, le=1)
    # 默认跳过已经写过的曲目，避免"再点一次"把整库重写一遍
    skip_applied: bool = True
    # 附属文件开关：None = 跟全局设置走；False = 这批不生成 .lrc / 封面文件
    write_lrc: bool | None = None
    write_folder_cover: bool | None = None


class RenameRequest(BaseModel):
    """音乐信息里改文件名：只给文件名（可带或不带扩展名），目录不变。"""

    filename: str = Field(min_length=1, max_length=255)
    # 同名 .lrc 歌词文件跟着改名
    move_lyrics: bool = True


class MemoryRestoreRequest(BaseModel):
    library_id: int


class RollbackRequest(BaseModel):
    log_id: int


class ClassifyRequest(BaseModel):
    """按「歌手/专辑」整理（含可选重命名）的预览与执行参数。"""

    library_id: int
    dir: str | None = None
    # 缺歌手/专辑时用「未知歌手」「未知专辑」兜底；默认跳过，避免造垃圾目录
    missing_as_unknown: bool = False
    # 同时移动同名的 .lrc 歌词文件；改文件名时 .lrc 会跟着改成同名
    move_lyrics: bool = True
    # 文件名命名规则，keep = 保持原文件名
    filename_rule: Literal[
        "keep", "artist_title", "title", "title_artist", "track_title", "artist_album_title"
    ] = "keep"
    # 多片段规则的连接符，默认 " - "
    filename_separator: str = Field(" - ", max_length=8)
    # 执行时仅移动预览中确认的条目（预览后标签若变了会跳过）
    plan: list[dict] | None = None


class SourceUpdate(BaseModel):
    enabled: bool | None = None
    priority: int | None = None
    rate_limit: float | None = Field(None, gt=0, le=20)
    # 老字段：只剩 cookie 一个凭据的源（网易云 / QQ）仍可用它
    cookie: str | None = None
    # 新字段：多凭据源（Spotify 的 client_id/secret、汽水的 base_url）。合并语义：
    # 只更新传进来的键；传空串表示删除该键；合并后为空则整条清空。
    credentials: dict[str, str] | None = None


class FieldPriorityUpdate(BaseModel):
    """字段级优先级：``{field: {lang: [source, ...]}}``。整表覆盖，不做部分合并——
    顺序表做部分合并只会得到互相矛盾的次序，不如让前端提交完整矩阵。"""

    fields: dict[str, dict[str, list[str]]]


class JobItemOut(BaseModel):
    id: int
    track_id: int | None = None
    rel_path: str | None = None
    status: str
    attempts: int = 0
    error_code: str | None = None
    error_msg: str | None = None
    # payload 里的结果摘要；刮削进度要显示每首的分数/分流，写入进度显示写了哪些字段
    score: float | None = None
    bucket: str | None = None
    fields: list[str] = []
    updated_at: datetime | None = None


TreeNode.model_rebuild()
