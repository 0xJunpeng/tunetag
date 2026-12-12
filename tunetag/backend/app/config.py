"""运行时配置。

所有可调项都用环境变量覆盖，前缀 ``TUNETAG_``。默认值面向「单机单用户」：
数据落 ``./data``，端口 8003（见计划 §12）。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TUNETAG_", env_file=".env", extra="ignore")

    data_dir: Path = Path("data")
    db_url: str | None = None

    host: str = "0.0.0.0"
    port: int = 8003

    # 扫描并发：远程库按存储限速，本地库可以更高
    scan_concurrency: int = 8
    # 单个文件读元数据时，最多发起多少次 Range 请求（防止病态文件把扫描拖死）
    range_fetch_budget: int = 8
    # 缺失几轮才判定为 missing（§7.2：永不物理删除）
    missing_rounds: int = 3

    # 凭据加密：留空则首次启动生成 data/secret.key
    secret: str | None = None

    # ---- 匹配（§7.4）----
    auto_threshold: float = 0.86
    review_threshold: float = 0.60
    # 每个源搜索返回条数；补 detail 的条数（QQ 的搜索只给 mid，必须补）
    search_limit: int = 8
    detail_top: int = 3
    # 搜索缓存天数（(source, query_hash) → 候选）
    source_cache_ttl_days: int = 7

    # ---- 写入（§7.5）----
    # preview：只算 diff 不落盘（UI 默认）；write：真写
    write_mode: str = "preview"
    id3_version: int = 4
    embed_cover_px: int = 1000
    write_folder_cover: bool = True
    write_lrc: bool = True
    # R8：154 首 300 MB WAV × 4 min/首。默认每日 20 GiB 上限，防止把上行打满
    write_daily_quota_gib: float = 20.0
    # 写回并发（WebDAV 上传串行度，默认 2）
    write_concurrency: int = 2

    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    @property
    def cache_dir(self) -> Path:
        path = self.data_dir / "cache"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def snapshot_dir(self) -> Path:
        path = self.data_dir / "snapshots"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def database_url(self) -> str:
        if self.db_url:
            return self.db_url
        return f"sqlite+aiosqlite:///{self.data_dir / 'tunetag.db'}"

    @property
    def sync_database_url(self) -> str:
        """Alembic 与 CLI 用同步驱动，指向同一个文件。"""
        url = self.database_url
        return url.replace("+aiosqlite", "")


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return settings
