"""SQLAlchemy 2.0 模型。

与计划 §6 的表结构一一对应，只有三处偏差，都是实现需要：

1. 新增 ``job`` 表：计划里 ``scrape_job`` 只服务单曲刮削，而扫描也需要
   可观测的后台任务（进度、错误、SSE）。用一张通用 ``job`` 覆盖
   scan / scrape / write 三类，``scrape_job`` 留给 P2 的逐曲重试语义。
2. ``entry`` 增加 ``child_state``：目录级增量要区分「列过且干净」与
   「列过但有变化」，靠单字段 ``state`` 表达不清。
3. 时间统一存 ``DateTime(timezone=True)``，SQLite 下落成 ISO 字符串，
   读出来补 UTC，避免各表混用 TEXT 后比较大小出错。
4. 新增 ``job_item``：P3 的断点续跑 / 单条重试 / 失败明细都要"逐条状态"，
   光有 ``job.done`` 只能整批重来。
5. 新增 ``setting``：字段级音源优先级这类"用户会在 UI 里改"的配置落库，
   不塞环境变量，也不为每个键建一张表。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Library(Base):
    __tablename__ = "library"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    root: Mapped[str] = mapped_column(Text, nullable=False)
    config_json: Mapped[str] = mapped_column("config", Text, nullable=False, default="{}")
    # 能力探测结果：bit0 range / bit1 put / bit2 move / bit3 props_mtime
    capabilities: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    writable: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    entries: Mapped[list["Entry"]] = relationship(back_populates="library", cascade="all, delete-orphan")

    __table_args__ = (CheckConstraint("kind IN ('local','webdav','alist')", name="ck_library_kind"),)


class Entry(Base):
    __tablename__ = "entry"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(ForeignKey("library.id", ondelete="CASCADE"), nullable=False)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("entry.id"))
    rel_path: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    size: Mapped[int] = mapped_column(Integer, default=0)
    mtime: Mapped[float | None] = mapped_column(Float)
    # 上次「列过这个目录」时的 mtime。必须和 mtime 分开存：
    # 父目录列一遍就会刷新 child.mtime，若拿它当比对基准，
    # 所有子目录都会被判成「没变化」而永久跳过。
    scan_mtime: Mapped[float | None] = mapped_column(Float)
    # 目录：列过没有 / 文件：读过标签没有
    state: Mapped[str] = mapped_column(String(12), nullable=False, default="none")
    # 目录专用：本轮是否有增删改（有 → 下轮必重列）
    child_state: Mapped[str] = mapped_column(String(12), nullable=False, default="none")
    missing_rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    library: Mapped[Library] = relationship(back_populates="entries")

    __table_args__ = (
        UniqueConstraint("library_id", "rel_path", name="uq_entry_path"),
        Index("idx_entry_parent", "library_id", "parent_id"),
        CheckConstraint("kind IN ('folder','audio','image')", name="ck_entry_kind"),
    )


class Track(Base):
    __tablename__ = "track"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(ForeignKey("library.id", ondelete="CASCADE"), nullable=False)
    entry_id: Mapped[int | None] = mapped_column(ForeignKey("entry.id"))
    rel_path: Mapped[str] = mapped_column(Text, nullable=False)

    format: Mapped[str | None] = mapped_column(String(16))
    duration: Mapped[float | None] = mapped_column(Float)
    bitrate: Mapped[int | None] = mapped_column(Integer)
    sample_rate: Mapped[int | None] = mapped_column(Integer)
    channels: Mapped[int | None] = mapped_column(Integer)
    size: Mapped[int | None] = mapped_column(Integer)
    mtime: Mapped[float | None] = mapped_column(Float)

    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    audio_hash: Mapped[str | None] = mapped_column(String(64))
    audio_hash_bytes: Mapped[int | None] = mapped_column(Integer)
    match_by: Mapped[str | None] = mapped_column(String(8))

    status: Mapped[str] = mapped_column(String(12), nullable=False, default="new")
    confidence: Mapped[float | None] = mapped_column(Float)
    missing_rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("library_id", "rel_path", name="uq_track_path"),
        Index("idx_track_status", "library_id", "status", "confidence"),
    )


class TrackTag(Base):
    __tablename__ = "track_tag"

    track_id: Mapped[int] = mapped_column(ForeignKey("track.id", ondelete="CASCADE"), primary_key=True)
    field: Mapped[str] = mapped_column(String(24), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Job(Base):
    __tablename__ = "job"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # scan | scrape | write
    library_id: Mapped[int | None] = mapped_column(ForeignKey("library.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message: Mapped[str | None] = mapped_column(Text)
    # 任务参数（如 scan 的 force），JSON 文本；不改表结构就能加参数
    options: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    error_code: Mapped[str | None] = mapped_column(String(32))
    error_msg: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("idx_job_status", "status", "id"),)


class JobItem(Base):
    """批量任务的逐条进度（P3）。

    为什么不能只靠 ``job.done/total``：断点续跑、单条重试、失败明细三件事都
    要求"知道第几条到哪一步了"。只存计数的话，进程一重启就得整批重来，而
    一批 300 首里重刮一遍是十几分钟外加几百次源请求。

    ``payload`` 存这条的最终输入（写入字段、封面 URL）与结果摘要。重试时直接
    用它，不再二次查候选——用户想重试的是"上一次那套值"，不是"重新猜一遍"。
    """

    __tablename__ = "job_item"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"), nullable=False)
    track_id: Mapped[int | None] = mapped_column(ForeignKey("track.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(32))
    error_msg: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("job_id", "track_id", name="uq_job_item"),
        Index("idx_job_item_status", "job_id", "status"),
        CheckConstraint(
            "status IN ('pending','running','success','failed','skipped')", name="ck_job_item_status"
        ),
    )


class Setting(Base):
    """单行键值配置（字段级音源优先级等）。

    不走环境变量：这些值用户会在 UI 里改，改完要立刻生效并跟着库一起备份。
    也不急着建专门的表——P4 的设置页会往这里塞更多键，一张宽表就够。
    """

    __tablename__ = "setting"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ScrapeJob(Base):
    __tablename__ = "scrape_job"

    id: Mapped[int] = mapped_column(primary_key=True)
    track_id: Mapped[int] = mapped_column(ForeignKey("track.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(32))
    error_msg: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Candidate(Base):
    __tablename__ = "candidate"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("scrape_job.id", ondelete="CASCADE"), nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False)
    source_id: Mapped[str] = mapped_column(String(64), nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    is_chosen: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ApplyLog(Base):
    __tablename__ = "apply_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    track_id: Mapped[int] = mapped_column(ForeignKey("track.id", ondelete="CASCADE"), nullable=False)
    mode: Mapped[str] = mapped_column(String(12), nullable=False)
    before: Mapped[str] = mapped_column(Text, nullable=False)
    after: Mapped[str] = mapped_column(Text, nullable=False)
    ok: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SourceConfig(Base):
    __tablename__ = "source_config"

    name: Mapped[str] = mapped_column(String(24), primary_key=True)
    enabled: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    credentials: Mapped[str | None] = mapped_column(Text)
    rate_limit: Mapped[float] = mapped_column(Float, nullable=False, default=3.0)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TrackMemory(Base):
    """刮削档案：按音频指纹记住「这首音乐之前刮削过」。

    与资料库**解耦**：删掉资料库时 Track / Entry / TrackTag / ScrapeJob /
    Candidate / ApplyLog 全被 ``ondelete=CASCADE`` 清掉，但本表保留。重新添加
    同一个网盘并扫描后，按指纹把标签、候选、置信度回填，不必再向音源发一遍请求。

    ``key`` 优先用 audio_hash（内容指纹，文件改名/换目录/换网盘都能认出）；
    没有指纹时用 ``文件名|大小`` 兜底，只在同一份文件上才成立。
    """

    __tablename__ = "track_memory"

    key: Mapped[str] = mapped_column(String(96), primary_key=True)
    audio_hash: Mapped[str | None] = mapped_column(String(64))
    library_key: Mapped[str] = mapped_column(String(64), nullable=False)
    library_name: Mapped[str] = mapped_column(String(200), nullable=False)
    library_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    rel_path: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="new")
    confidence: Mapped[float | None] = mapped_column(Float)
    # 标签快照 {field: {value, origin, confidence}} 与候选 payload 列表
    tags_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    candidates_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    scraped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("idx_memory_library", "library_key"),
        Index("idx_memory_hash", "audio_hash"),
    )


class MemoryHit(Base):
    """某首曲目已经复用过档案。

    删库时随 Track 一起级联删除（档案本身不删），这样同一个 Track 只恢复一次；
    重新添加资料库生成新 Track 后又会重新命中档案。
    """

    __tablename__ = "memory_hit"

    track_id: Mapped[int] = mapped_column(ForeignKey("track.id", ondelete="CASCADE"), primary_key=True)
    memory_key: Mapped[str] = mapped_column(String(96), nullable=False)
    library_key: Mapped[str] = mapped_column(String(64), nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    restored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (Index("idx_memory_hit_library", "library_key"),)
