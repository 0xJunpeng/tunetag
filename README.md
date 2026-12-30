<div align="center">

# TuneTag

**自托管的音乐元数据刮削站 —— 只改标签、不改音频内容**

[![Python](https://img.shields.io/badge/Python-3.13-blue?logo=python&logoColor=white)](https://www.python.org/)
[![React](https://img.shields.io/badge/React-19-61dafb?logo=react&logoColor=white)](https://react.dev/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009485?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

</div>

TuneTag 从网易云 / QQ 音乐 / Spotify / 汽水音乐抓取歌曲元数据，让你在网页里**逐字段挑选**最准的信息，再写回音乐文件的标签。**不下载音频、不转码、不修改音频内容**；如需整理目录，可用可选的「自动分类」按歌手/专辑归档。

## 界面预览

| 音乐库 · 纸白 | 曲目详情 · 双栏编辑与候选 |
|---|---|
| ![音乐库浅色](docs/screenshots/01-library-light.png) | ![曲目详情](docs/screenshots/02-detail.png) |

| 播放展开 · 大封面与滚动歌词 | 音乐库 · 深褐 |
|---|---|
| ![播放展开](docs/screenshots/03-player-lyrics.png) | ![音乐库深色](docs/screenshots/04-library-dark.png) |

> 截图使用演示数据，不含任何真实音乐库或网盘信息。

## 为什么做这个

市面上的刮削工具大多是"一个源、一键覆盖"，结果经常串歌、歌词错位、封面张冠李戴。TuneTag 的思路是**把决定权留给你**：

- 多个音源的候选**并排展示**，哪个字段用哪个源，你自己点选
- 写入前留**完整快照**，回读校验，出问题一键回滚
- 低置信度的结果不自动写入，进人工队列等你确认

## 核心特性

| 特性 | 说明 |
|---|---|
| **多源候选并排** | 网易云、QQ 音乐、Spotify、汽水音乐同屏对比，字段级混选（中文曲专辑优先 QQ、ISRC 优先 Spotify、歌词优先网易云） |
| **安全写入** | 写入前快照 → 写标签 → 立即回读校验（字段 + 时长 + `audio_hash`）→ 失败自动还原 |
| **一键回滚** | 每条写入记录都是完整快照，回滚时连 `.lrc`、`cover.jpg` 一并还原 |
| **置信度分流** | ≥0.86 自动、0.60~0.86 人工确认、<0.60 未找到，杜绝串歌 |
| **封面三选一** | 文件原封面 / 本地上传 / 刮削候选，可放大预览 |
| **资料库管理** | 本地目录、WebDAV、AList 三类；能力探测自动判断能否写回 |
| **批量任务** | 扫描 / 刮削 / 写入 / 回滚全部状态化，支持暂停、继续、取消、重试、重启续跑；顶栏「当前任务」随时查看/找回进度 |
| **所见即所得** | 扫描分批落库，曲目、目录树和统计边扫边长出来；点开曲目自动补读文件标签并刮削一次，不用再手动点「重新刮削」 |
| **在线试听与歌词** | 底部播放条流式播放本地 / WebDAV / AList 音频，即时拖动进度、播放/暂停、切歌、音量；进度条显示同步歌词与时间点刻度，点封面展开大封面与滚动歌词；支持播放列表与「下一首播放」 |
| **分类浏览** | 音乐库可直接「按歌手」「按专辑」分组浏览，点分组只列该组曲目；归属与自动分类同源（文件标签优先、目录结构兜底），可与目录、状态、搜索、分页叠加 |
| **刮削档案（不再重刮）** | 按音频指纹把标签、候选与置信度存成与资料库无关的档案；删掉网盘再重新添加、扫描后自动回填并提示「该音乐已在该网盘刮削过」，曲目行显示 `♻ 已刮削`，批量刮削默认跳过它们，可切「仅待刮削 / 已刮削」或手动「重新刮削」 |
| **自动分类（真实移动 / 改名）** | 以资料库根目录 `/` 为基准，把**网盘和本地目录里的文件**真实移动成 `歌手/专辑/文件名`，文件名可选「保持原名 / 歌手 - 曲名 / 仅曲名 / 曲名 - 歌手 / 音轨号. 曲名 / 歌手 - 专辑 - 曲名」，连接符也可自定义；多歌手合作按「属于哪个歌手的专辑」判定归属，先看逐条预览清单再二次确认执行，WebDAV 走 MOVE、本地走文件移动，不覆盖已有文件、同名 `.lrc` 一并移动改名 |
| **音乐信息里改文件名** | 详情左栏「文件名」可直接改名（只填曲名也行，扩展名自动保留），点「改文件名」或「保存」都会真实移动网盘 / 本地文件并同步索引；同名 `.lrc` 跟随改名，不覆盖已有文件，保存时先改名再写标签 |
| **音乐志界面** | 纸白 / 深褐双主题，刊头三视图（音乐库 / 音乐源 / 刮削中心）、衬线大字与发丝线台账；目录可搜索、列表支持分页浏览与全局搜索 |

## 快速开始

需要 Docker 与 Docker Compose。

```bash
git clone https://github.com/0xJunpeng/tunetag.git
cd tunetag/tunetag
docker compose up -d --build
```

打开 <http://localhost:8003>，然后：

1. **＋ 添加资料库** —— 本地目录 / WebDAV / AList
2. **扫描** —— 把文件清单和标签读进数据库，列表会一边扫描一边出现
3. **点开任意曲目** —— 可直接点「▶ 从头播放」或行尾 ▶ 试听；点开详情会自动读取文件标签并发起单曲刮削，右栏出现各音源候选；也可用「批量刮削」一次跑完整个库
4. **挑字段 → 写入** —— 在详情页把右侧候选点进左栏，确认后写入

数据（SQLite、密钥、快照、配额、封面缓存）全部落在 `tunetag/data/`，备份只需这个目录。镜像启动时会自动执行数据库迁移，无需手动干预。

> 详细的部署、Windows 路径挂载、音源凭据配置、CLI 用法、API 列表、常见问题，见 **[完整文档](tunetag/README.md)**。

## 工作流程

```
添加资料库 → 扫描（读文件标签，命中刮削档案的曲目直接复用历史成果）→ 刮削（只拉还没刮过的候选）
                                      ↓
                    置信度分流：自动 / 人工 / 未找到
                                      ↓
                    详情页逐字段挑来源 + 选封面
                                      ↓
                    写入（快照 → 写标签 → 回读校验）
                                      ↓
                         出问题 → 一键回滚
```

## 技术栈

- **后端**：Python 3.13 · FastAPI · SQLAlchemy 2.0 (async) · SQLite WAL · Alembic
- **前端**：React 19 · Vite 6 · TypeScript · TanStack Query
- **标签**：mutagen（ID3v2.3/2.4、Vorbis、MP4、APEv2）
- **部署**：两阶段 Docker 构建，前端产物 + Python 3.13 slim

## 隐私与安全

- 全部自托管，不上传你的音乐文件；只向音源 API 发送曲名 / 歌手等检索词
- 网盘密码与音源 Cookie 用 **AES-GCM 加密**存库，密钥单独放在 `data/secret.key`，均不进版本库
- 换机器迁移时，`data/` 目录要整体拷贝；**`secret.key` 丢了，已存凭据就解不开**

## 项目结构

```
tunetag/
├── backend/              FastAPI 后端
│   ├── app/
│   │   ├── api/          HTTP 接口
│   │   ├── sources/      四个音源适配器（插件式）
│   │   ├── match/        打分与字段级混选
│   │   ├── write/        标签写入、封面、配额、回滚
│   │   ├── storage/      本地 / WebDAV 存储适配
│   │   └── core/         指纹、加密
│   ├── migrations/       Alembic 迁移
│   └── tests/            测试（117 条）
├── web/                  React 前端
├── docker/               容器启动与自动迁移脚本
├── Dockerfile            两阶段构建
└── docker-compose.yml
```

## 开发

```bash
# 后端
cd tunetag
python3 -m venv ../.venv && ../.venv/bin/pip install -r backend/requirements.txt
cd backend
TUNETAG_DATA_DIR=../data ../../.venv/bin/python -m alembic upgrade head
TUNETAG_DATA_DIR=../data ../../.venv/bin/python -m uvicorn app.main:app --reload --port 8003

# 前端（另一个终端）
cd tunetag/web && npm install && npm run dev
```

测试：`cd tunetag/backend && python -m pytest -q`

## 版本与回溯

每次推送对应一个独立版本（commit + 同版本号的 git tag + 一条更新记录），完整变更见 [CHANGELOG.md](CHANGELOG.md)。当前版本 **v0.3.0**，改动前基线为 **v0.1.0**（commit `16cec83`）。

```bash
git tag                          # 列出全部版本
git checkout v0.1.0               # 回到改动前的版本
git log --oneline v0.1.0..v0.2.0 # 看某一版改了什么
```

Docker 要回到指定版本：`git checkout v0.1.0 && cd tunetag && docker compose up -d --build`。

## 已知边界

- 只读资料库只能扫描和刮削，写回 / 回滚按钮会禁用
- Spotify 无歌词；汽水音乐官方接口需动态签名，走自建代理且默认关闭
- 播放走流式 Range 读取，不缓存整首音频到本地；不做多用户权限；自动分类只对支持 MOVE 的可写库开放，且执行前逐条预览并二次确认

## 许可

[MIT](LICENSE) —— 自由使用、修改、分发，保留版权声明即可。

---

<details>
<summary>查看更多常见问题</summary>

**扫完 0 首？** 确认资料库有曲目数；目录树有节点但曲目为 0，多半是标签解析失败，勾选 force 重扫。rclone 挂载盘按「本地目录」添加。

**写入没反应？** 检查资料库是否只读（能力探测无 PUT/MOVE）。只读库只能扫描刮削。

**扫描时列表一直空的？** 不会：后端每读一批（默认 16 首）就提交一次，前端在任务运行期间每 2 秒刷新曲目、目录树和统计，页面上有「任务进行中，曲目、目录和统计会陆续出现」的提示。

**点开曲目没有音乐信息？** 打开详情时会自动读文件标签并发一次单曲刮削，几秒后右栏出现候选、左栏显示文件已有标签；已刮过的曲目不会重复发任务，需要刷新时点「重新刮削」。

**任务卡住？** 先看顶栏「当前任务」：正在跑的任务会显示「正在列目录 / 正在读取标签」、已发现 / 已处理数和耗时，进度每秒刷新、分批推进；列目录阶段显示为「列目录中 · 已发现 N 首」的滚动条而不是 100%。网盘列目录或读标签慢时数字会停留一会儿，只要耗时在走就是正常的；可能被暂停了的话点「继续」。关掉进度条、切库甚至刷新页面都不会停任务，从「当前任务」可以把它找回来；进程重启后任务也会落库自动续跑。

**凭据失效？** 多半是 `secret.key` 没一起迁移，去「音源设置」重新粘贴一次。

</details>
