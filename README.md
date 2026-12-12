# TuneTag

自托管的音乐元数据刮削站。**只改元数据，不动音频内容**——不下载音频、不转码、不移动文件。

核心能力：

- **多源候选并排 + 字段级混选**：网易云 / QQ 音乐 / Spotify / AList 等音源候选同屏对比，每个字段单独挑来源。
- **写入前快照 + 一键回滚**：写标签前留快照，回读校验，出问题一键还原。
- **置信度分流**：自动 / 人工队列 / 未找到，避免串歌。
- **资料库管理**：本地目录、WebDAV、AList 三类资料库；封面支持原图 / 上传 / 刮削三选一；浅色 / 深色主题。
- **Docker 一键部署**：两阶段构建，启动时自动跑数据库迁移。

详细使用说明见 [tunetag/README.md](tunetag/README.md)。

## 快速开始

```bash
cd tunetag
docker compose up -d --build
# 打开 http://localhost:8003
```

首次打开后添加资料库，然后「扫描 → 刮削本目录 → 自动应用高分」。

## 项目结构

```
tunetag/
├── backend/          FastAPI + SQLAlchemy 后端
│   ├── app/          应用代码（音源、匹配、写入、任务、API）
│   ├── migrations/   Alembic 数据库迁移
│   └── tests/        测试
├── web/              React + Vite + TypeScript 前端
├── docker/           容器启动脚本（含自动迁移）
├── Dockerfile        两阶段构建
└── docker-compose.yml
```

## 隐私与安全

- 运行时数据（数据库、密钥、封面缓存、快照、配额）全部落在 `tunetag/data/`，已通过 `.gitignore` 排除，不会进版本库。
- 网盘密码在数据库中加密存储，密钥单独保存于 `data/secret.key`，两者都不提交。
- 自行部署时请自行保管 `data/` 目录。

## 开发

```bash
# 后端测试
cd tunetag/backend && python -m pytest -q

# 前端构建
cd tunetag/web && npm install && npm run build
```
