# TuneTag

自托管的音乐元数据刮削站。**只改元数据，不动音频内容**——不下载音频、不转码；可选的「自动分类」会按 歌手/专辑 移动文件位置。

三个不会砍掉的能力：**多源候选并排 + 字段级混选**、**写入前快照 + 一键回滚**、
**置信度分流（自动 / 人工队列 / 未找到）**。

> 项目已开源，全部核心功能可用。详细功能见下文「现在能做什么」。
> 当前版本 **v0.3.0**；每次推送划分独立版本并打 git tag，版本记录与回溯方法见 [../CHANGELOG.md](../CHANGELOG.md)。

---

## 快速开始

```bash
cd tunetag
docker compose up -d --build
# 打开 http://localhost:8003
```

数据（SQLite、密钥、快照、配额、封面缓存）都落在 `./data`，只需备份这个目录。
首次打开会让你添加资料库，然后「扫描 → 刮削本目录 → 自动应用高分」。

镜像启动时会自动跑数据库迁移（`docker/entrypoint.sh`）：全新库由 Alembic 建表，
老库（没有版本表的）会先 `stamp head` 打基线再增量升级，不需要手动干预。
健康检查基于 `/api/health`，`docker compose ps` 能看到状态。

**添加本地音乐库（Windows 路径怎么填）**

服务跑在 Docker 里（Linux 容器），所以网页里要填**容器内的路径**，不是 Windows 的
`D:\Music` —— 容器看不到 Windows 盘符。做法是先把 Windows 目录挂进容器：

```yaml
# docker-compose.yml 的 volumes 里加一行（注意用正斜杠 /，不要用反斜杠）
volumes:
  - ./data:/data
  - "D:/Music:/music:ro"     # Windows 的 D:\Music → 容器里的 /music
  # 要写回标签就把 :ro 去掉；rclone/WinFsp 挂载的盘同样适用
```

改完执行 `docker compose up -d` 重建容器，然后网页「＋ 添加资料库」→ 本地目录 →
绝对路径填 **`/music`**（容器内的路径）。之后正常扫描即可。

如果挂的是多个盘或子目录，就多挂几条、各给不同的容器内路径：
```yaml
  - "D:/Music:/music/a:ro"
  - "E:/Music:/music/b:ro"
```
网页里分别添加两个本地库，路径填 `/music/a` 和 `/music/b`。

> 只有**不用 Docker、直接在 Windows 上跑 Python 服务**时，才填原生路径如 `D:\Music`
> （反斜杠在代码里会自动转成 `/`）。Docker 场景一律填容器内路径。

**macOS / Linux 宿主机**同理：把宿主机的音乐目录挂到 `/music`，网页里填 `/music`。

**权限**：容器以 uid 10001 运行，若 `./data` 不可写会启动失败，执行
`sudo chown -R 10001:10001 ./data` 一次即可。

**日常体积限制**（每日写回配额 / 封面大小 / 远程读取预算）已改成网页里可调：
打开「总览 → 体积限制」，填 0 = 不限，改完立即生效。

### 本地开发

```bash
python3 -m venv ../.venv && ../.venv/bin/pip install -r backend/requirements.txt

# 后端
cd backend
TUNETAG_DATA_DIR=../data ../../.venv/bin/python -m alembic upgrade head
TUNETAG_DATA_DIR=../data ../../.venv/bin/python -m uvicorn app.main:app --reload --port 8003

# 前端（另一个终端，代理到 8003）
cd web && npm install && npm run dev
```

想不开浏览器先扫一遍：

```bash
cd backend
export TUNETAG_DATA_DIR=../data
../../.venv/bin/python -m app.cli init
../../.venv/bin/python -m app.cli add-local /path/to/music --name 本地库
../../.venv/bin/python -m app.cli add-webdav https://webdav.example.com/dav/ --name 网盘
../../.venv/bin/python -m app.cli scan 1
../../.venv/bin/python -m app.cli scrape 1 --limit 30
../../.venv/bin/python -m app.cli stats
../../.venv/bin/python -m app.cli job          # 任务列表
../../.venv/bin/python -m app.cli job 6 --do pause
../../.venv/bin/python -m app.cli job 6 --do retry
```

---

## 现在能做什么

**存储**：本地目录、WebDAV（常见网盘 / Alist / NAS / Nextcloud 等），能力探测决定可写性。
rclone 挂载盘按本地目录处理。

**扫描**：目录级增量（mtime 未变整棵跳过）、指纹去重、软删除、移动识别。
大体积网盘库首扫按批推进，增量扫描只检查 mtime 变化的目录，通常秒级完成。

**刮削**：网易云、QQ 音乐为华语主力；Spotify 提供 ISRC 与欧美元数据；
汽水走自建代理（官方接口需动态签名，默认关闭）。四源各自限速、并发搜索、
每个源补 top-3 详情后再精排。加权打分 + 版本惩罚 + 跨源共识 + 0.86 / 0.60 分流。

**混选**：字段级 `source_priority[field][lang]`——中文曲的专辑优先 QQ、ISRC 优先
Spotify、歌词优先网易云；只有分数贴近第一名的候选能参与混选，ISRC / 音轨号
禁止从低分候选兜底，防止串歌。歌词和音轨号固定取第一名，不跨版本拼接。

**写入**：ID3v2.3/2.4、Vorbis、MP4、APEv2；内嵌封面 + `cover.jpg` + `.lrc`。
写完立即回读校验（字段 + 时长 ±1 s + `audio_hash` 不变），失败自动还原。
每日上传配额可在「总览 → 体积限制」里调整，填 0 = 不限；三项限制（每日配额 / 封面大小 / 远程读取预算）都在这个面板。

**回滚**：每条写入记录都是完整快照；回滚时连 `.lrc` 和 `cover.jpg` 一起还原/删除。

**批量**：扫描/刮削/写入/回滚都走 DB 任务队列 + SSE 进度；逐条 `job_item` 状态，
支持暂停、继续、取消、只重试失败项、进程重启自动断点续跑。
扫描进度按「已发现 / 已处理」实时推进，列目录与读标签阶段每秒推送心跳消息
（阶段、列目录数、读标签数、耗时），慢网盘也不会看起来卡死。
顶栏「当前任务」列出正在跑的任务和最近一次任务，可显示进度条、暂停/继续/取消；
关掉进度条或刷新页面后是从这里找回任务。
任务运行期间前端每 2 秒刷新曲目列表、目录树和统计，配合后端每 16 首一批提交，
扫描结果边扫边可见；点开曲目详情会自动补读文件标签并发一次单曲刮削，
候选出现后面板自动刷新，不必手动点「重新刮削」。

**试听与歌词**：底部播放条走 `GET /api/tracks/{id}/stream`，按 HTTP Range 从存储适配器分块流式读取（本地 / WebDAV / AList 同一条路径），不下载整首、不改动音频。支持 200 / 206 / 416；开放式 `bytes=0-` 一次只回 2 MiB，浏览器拿到首块即起播，播完再按需请求后续区间，大体积 FLAC 也能快速开播。进度条支持即时点击与拖动（界面先跳、音频按节流下发 Range），进度条上方同步显示当前歌词、条上以刻度标出每句时间点，悬停可预览该处歌词；点左下角封面展开大封面与自动滚动歌词，点歌词即可跳到对应时间。歌词来源按「文件内嵌 → 同目录 `.lrc` → 刮削候选」优先级读取（`GET /api/tracks/{id}/lyrics`）。曲目行与详情面板都有「＋ 下一首播放」，播放条右侧 `☰` 打开播放列表，支持选曲、移出、清空，空格键播放/暂停。

**刮削档案（避免重复刮削）**：每首刮削过的曲目会按音频指纹（`audio_hash`，缺指纹时用 `文件名|大小` 兜底）把文件标签、刮削候选、歌词、置信度、归属库与刮削时间存进与资料库无关的 `track_memory` 表。删掉资料库或清空后重新添加同一个网盘，扫描收尾会自动按指纹回填标签与候选、重建刮削任务记录，并标为「已刮削」：曲目行显示 `♻ 已刮削`，详情面板提示「该音乐已在该网盘刮削过」，添加资料库时也会先提示「这个网盘之前刮削过 N 首」，音乐库顶部有档案横幅与「仅待刮削 / ♻ 已刮削」筛选。批量刮削默认跳过已复用档案的曲目（`skip_memory=false` 可强制重刮），单曲 `POST /api/tracks/{id}/scrape` 命中档案时返回 `skipped` 与提示，只有 `force=true`（面板里的「重新刮削」）才真正再查音源。档案只存元数据，不存音频，删库不会删档案；备份数据库快照即可一并带走。老版本升级上来时，扫描收尾会顺便把库里已有的刮削成果归档，也可点档案横幅里的「归档现有 N 首刮削成果」立即补档。接口：`GET /api/tracks/memory`、`POST /api/tracks/memory/backfill`、`POST /api/tracks/memory/restore`、`GET /api/tracks?memory=hit|new`。

**分类浏览**：音乐库筛选区可切换「按歌手 / 按专辑」，列出全部分组及各组曲目数，点分组只列该组曲目，可与目录、状态、全局搜索、分页叠加。归属判定与自动分类同源：优先文件标签（含 `album_artist` 与同专辑归属推断），没有标签时按 `歌手/专辑/文件名` 的目录结构兜底，因此刚扫进来还没写标签的曲目也能分类浏览；全部按目录推断的分组会标一个朱红小点。接口为 `GET /api/tracks/facets`，分组名可直接作为 `GET /api/tracks` 的 `artist` / `album` 参数。

**自动分类（真实移动 / 改名文件）**：音乐库顶部「自动分类（移动文件）」以资料库根目录 `/` 为基准，把**网盘和本地目录里的文件**真实移动为 `歌手/专辑/文件名`（缺目录自动新建）：WebDAV / AList 走 `MOVE`（`Overwrite: F`，绝不覆盖已有文件），本地目录直接移动文件。多歌手合作时按「这首歌属于哪个歌手的专辑」判定归属：本曲 `album_artist` 优先，其次同专辑其他曲目的 `album_artist`，再按同专辑艺人出现频次，最后才取第一歌手——不会按每位歌手各复制一份。

文件名默认保持原样；在弹窗的「文件名规则」里可改为 `歌手 - 曲名`、`仅曲名`、`曲名 - 歌手`、`音轨号. 曲名`、`歌手 - 专辑 - 曲名`，连接符（默认 ` - `）也可自定义。命名取当前标签的 `title` / `artists` / `album` / `track_no`，扩展名始终保留；缺曲名标签时退回原文件名主体并在预览里提示，音轨号按 `03` 补零。改文件名时同名 `.lrc` 会一起改成新名，音频标签内容不受影响；同目录内算出重名会判为冲突并跳过，绝不覆盖。

执行前给出逐条 `from → to` 预览（含归属依据、跳过与冲突原因）并支持只整理当前目录、缺失标签归入「未知歌手/未知专辑」、连同同名 `.lrc` 一起移动；确认后走 `classify` 后台任务，不覆盖已有文件，移动成功即同步 `Track`/`Entry` 索引，可暂停、取消、只重试失败项。

**音乐信息里改文件名**：曲目详情左栏「文件名」区可直接输入新文件名（只填曲名也行，扩展名自动按原文件保留），点「改文件名」即真实移动网盘 / 本地文件；点「保存」时会先改名再写入音频标签，改名失败不会继续写标签。改名走 `POST /api/tracks/{id}/rename`（同步返回，不排后台任务），同名 `.lrc` 跟随改名，目标已存在、路径穿越、Windows 保留名、非法字符一律拒绝，绝不覆盖；索引同步失败会把文件移回原路径。详情接口的 `library.can_move` 决定改名按钮是否可用，不支持 MOVE 的只读库会禁用并提示。

**界面**：「声库·志」纸墨朱三视图（音乐库 / 音乐源 / 刮削中心），纸白与深褐双主题；刊头全局搜索、目录下拉树、置信度队列、详情双栏编辑与封面三选一，均沿用原有功能。

**总览**：统计、写入历史归组与 CSV 导出、运行参数、数据库快照下载。

---

## 音源凭据怎么填

| 源 | 凭据 | 获取方式 |
|---|---|---|
| 网易云 | Cookie（可选） | 浏览器登录 music.163.com，从开发者工具复制 `MUSIC_U=...`；匿名也能搜，cookie 主要为了高清封面和降风控 |
| QQ 音乐 | Cookie（可选） | y.qq.com 登录后的完整 cookie；匿名也能用 |
| Spotify | Client ID + Client Secret | developer.spotify.com 建应用 → 选 Client Credentials 流；**搜索只取前 10 条，无歌词** |
| 汽水音乐 | 代理根地址 | 官方接口返回空 body（需动态签名），自建/社区代理填 `http://127.0.0.1:3000`；默认关闭 |

凭据 AES-GCM 加密后存在 `data/tunetag.db`，界面只显示"已配置哪些键"，不回显原文。

---

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 存活、DB、数据目录可写、worker 当前任务 |
| GET | `/api/libraries` | 资料库（能力、曲目数） |
| POST | `/api/libraries` | 新增并同步做能力探测 |
| POST | `/api/libraries/{id}/scan?force=` | 扫描，返回 `job_id` |
| GET | `/api/libraries/{id}/tree?depth=` | 目录树 + 每层状态汇总 |
| GET | `/api/tracks?library_id=&dir=&bucket=&page=` | 曲目分页，`bucket=auto/review/not_found`，可按 `artist` / `album` 分组筛选，`memory=hit/new` 按刮削档案筛选 |
| GET | `/api/tracks/facets?library_id=&by=artist` | 分类浏览：`by=artist` 或 `album`，列出分组及各组曲目数 |
| GET | `/api/tracks/memory?library_id=` | 刮削档案总览：归档数、按归属库分布、已复用数、本库提示 |
| POST | `/api/tracks/memory/backfill` | 把本库已有的刮削成果存入档案（扫描结束时自动执行） |
| POST | `/api/tracks/memory/restore` | 按档案回填当前库（扫描结束时自动执行，这里可手动触发） |
| GET | `/api/tracks/{id}` | 详情：当前标签、建议值、候选、写入历史、配额、阈值 |
| GET | `/api/tracks/{id}/stream` | 音频流，支持 Range / 206（开放式 Range 按 2 MiB 分块） |
| GET | `/api/tracks/{id}/lyrics` | 播放器歌词，按内嵌标签 → `.lrc` → 刮削候选取值 |
| POST | `/api/tracks/{id}/refresh-tags` | 从文件重读标签（Range，不下载） |
| POST | `/api/tracks/batch-scrape` | 批量刮削 |
| POST | `/api/tracks/batch-apply` | 批量写入；不传 `items` 时按 `min_confidence` 无人值守 |
| POST | `/api/tracks/{id}/apply` | `mode=preview` 同步算 diff；`mode=write` 入队 |
| POST | `/api/tracks/{id}/rollback` | 按 `log_id` 回滚 |
| POST | `/api/tracks/{id}/rename` | 音乐信息里改文件名（真实 MOVE，同步返回） |
| POST | `/api/tracks/classify/preview` | 预览 `歌手/专辑` 分类计划（不移动文件），`filename_rule` 可选命名规则 |
| POST | `/api/tracks/classify` | 按确认的计划入队 `classify` 后台任务（含改名） |
| GET | `/api/jobs`、`/api/jobs/current`、`/api/jobs/{id}/items` | 任务列表、当前任务 + 最近一次任务、逐条状态 |
| POST | `/api/jobs/{id}/pause\|resume\|cancel\|retry` | 任务控制 |
| GET | `/api/jobs/{id}/events` | SSE 进度 |
| GET | `/api/sources`、`PUT /api/sources/{name}` | 四源开关、优先级、QPS、凭据 |
| GET/PUT/DELETE | `/api/sources/priority` | 字段级来源优先级 |
| GET | `/api/sources/config/effective` | 生效的匹配/写入参数 |
| GET | `/api/sources/quota` | 今日上传配额 |
| GET | `/api/logs`、`/api/logs/export.csv` | 写入历史归组、CSV 导出 |
| GET | `/api/backup`、`/api/backup/info` | 数据库一致性快照 |

交互式文档：`/api/docs`。

---

## 备份

界面「总览 → 下载数据库快照」走 SQLite 在线备份 API，WAL 下也是一致快照。
**务必同时保存 `data/secret.key`**，否则已配置的凭据解不开。

---

## 常见问题

**扫完是 0 首？** 先看资料库是否显示曲目数；若目录树有节点但曲目为 0，多半是标签解析失败，
点「扫描」时勾选 force 重读一次。rclone 挂载盘按「本地目录」添加，不要按 WebDAV 添加。

**为什么有些曲目标题还是文件名？** 看该曲的置信度：0.60 以下进了「未找到」，说明四源都没给出
可信候选；0.60~0.86 进「待确认」，需要人工在详情页逐字段选。批量自动写入只碰 ≥0.86 的。

**点了写入没反应？** 检查资料库是不是只读（能力探测里没有 PUT/MOVE）。只读库只能扫描刮削。
有写权限时写入走后台任务，页面上方会出现进度条，关掉页面也不会停。

**任务停在某个百分比不动？** 先看任务条消息：扫描是逐层列目录、逐批读标签，
「已发现 / 已处理」会分批增长，消息里的列目录数、读标签数和耗时每秒刷新；
大网盘列目录慢时数字会停一会儿，只要耗时在走就是正常的。顶栏「当前任务」
可以找回被关掉的进度条。也可能有人暂停了，点任务条上的「继续」。
进程被重启也没关系——任务条目落在数据库里，重启后自动从下一条续跑。

**歌词串到别的版本？** 歌词和音轨号固定取第一名候选，不跨候选混选。如果仍不对，说明第一名
本身就是别的版本，去详情页手选后单曲写入。

**上传太慢？** 去「总览」看今日已用与配额上限（可在「体积限制」里改，0 = 不限）。300 MB 的 WAV 整文件上传约
4 分钟/首，属于网盘限制，不是卡死。

**汽水为什么说要代理？** 官方接口返回的 JSON 是空的（需要运行时签名参数），无法稳定直连。
填一个自建代理地址即可；不填就保持关闭，不影响其他三个源。

**换机器后凭据全失效？** `data/secret.key` 没一起拷。AES-GCM 密钥变了，旧密文解不开——
需要重新在「音源设置」里粘贴一次。

---

## 已知边界

- 只读库只能扫描和刮削，写回/回滚按钮会禁用；可导出写入历史人工处理。
- Spotify 无歌词、无曲目流派；汽水需自建代理。
- 播放只做流式 Range 读取，不缓存整首音频到本地；自动分类只对可写库开放，不做多用户权限。
- 每日上传上限可在网页「总览 → 体积限制」调整，0 = 不限。

界面截图见 [项目首页](../README.md#界面预览)。
