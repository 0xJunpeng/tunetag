import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  api,
  fmtDuration,
  fmtPct,
  fmtSize,
  watchJob,
  type CurrentJobs,
  type Job,
  type Library,
  type PriorityMatrix,
  type SourceInfo,
  type Stats,
  type TreeNode,
} from './api'
import { TrackDetail } from './TrackDetail'
import { useTheme } from './theme'

const JOB_KIND: Record<string, string> = { scan: '扫描', scrape: '刮削', apply: '写入', rollback: '回滚' }
const JOB_STATUS: Record<string, string> = {
  pending: '排队中', running: '运行中', paused: '已暂停',
  success: '已完成', failed: '失败', cancelled: '已取消',
}
const ACTIVE_STATUS = ['pending', 'running', 'paused']

function fmtClock(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m ${s % 60}s`
  return `${Math.floor(m / 60)}h ${m % 60}m`
}

/** 后端存的是 UTC naive datetime（无 Z 后缀），必须补 Z 再解析，否则本地时区会多算 8 小时。 */
function parseUtc(value: string): number | null {
  const text = value.includes('T') ? value : value.replace(' ', 'T')
  const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(text)
  const t = new Date(hasZone ? text : `${text}Z`).getTime()
  return Number.isFinite(t) ? t : null
}

function jobElapsed(job: Job): string | null {
  if (!job.started_at) return null
  const start = parseUtc(job.started_at)
  if (start === null) return null
  const end = job.finished_at ? (parseUtc(job.finished_at) ?? Date.now()) : Date.now()
  return fmtClock((end - start) / 1000)
}

const STATUS: Record<string, { label: string; color: string }> = {
  new: { label: '未刮削', color: 'var(--new)' },
  scanned: { label: '已扫描', color: 'var(--accent)' },
  matched: { label: '待确认', color: 'var(--warn)' },
  not_found: { label: '未找到', color: 'var(--st-notfound)' },
  applied: { label: '已应用', color: 'var(--ok)' },
  rolled_back: { label: '已回滚', color: 'var(--st-rolledback)' },
  failed: { label: '失败', color: 'var(--err)' },
  missing: { label: '已丢失', color: 'var(--st-missing)' },
}

function StatusDot({ status }: { status: string }) {
  const meta = STATUS[status] ?? { label: status, color: 'var(--new)' }
  return <span className="dot" style={{ background: meta.color }} title={meta.label} />
}

function Dots({ counts }: { counts: Record<string, number> }) {
  const entries = Object.entries(counts).filter(([, n]) => n > 0)
  if (!entries.length) return null
  return (
    <span className="dots">
      {entries.map(([status, n]) => (
        <span
          key={status}
          className="dot"
          style={{ background: STATUS[status]?.color ?? 'var(--new)' }}
          title={`${STATUS[status]?.label ?? status}: ${n}`}
        />
      ))}
    </span>
  )
}

/** 目录树按名称过滤：命中节点保留其整棵子树，其余只保留命中后代的分支 */
function filterTree(node: TreeNode, q: string): TreeNode | null {
  if (!q) return node
  const hit = node.name.toLowerCase().includes(q)
  const children = node.children
    .map((c) => filterTree(c, q))
    .filter((c): c is TreeNode => c !== null)
  if (!hit && !children.length) return null
  return { ...node, children: hit ? node.children : children }
}

function TreeView({
  node,
  depth,
  selected,
  onSelect,
  forceOpen = false,
}: {
  node: TreeNode
  depth: number
  selected: string
  onSelect: (rel: string) => void
  forceOpen?: boolean
}) {
  const [open, setOpen] = useState(depth < 2)
  const hasChildren = node.children.some((c) => c.kind === 'folder')
  const isOpen = forceOpen || open
  return (
    <div className="tree-node">
      <div
        className={`tree-row ${selected === node.rel_path ? 'active' : ''}`}
        onClick={() => {
          onSelect(node.rel_path)
          if (hasChildren && !isOpen) setOpen(true)
        }}
      >
        <span
          className="caret"
          title={hasChildren ? (isOpen ? '收起子目录' : '展开子目录') : undefined}
          onClick={(e) => {
            e.stopPropagation()
            if (hasChildren) setOpen((v) => !v)
          }}
        >
          {hasChildren ? (isOpen ? '▾' : '▸') : '·'}
        </span>
        <span className="name" title={node.rel_path}>{node.name || '/'}</span>
        <Dots counts={node.status_counts} />
        <span className="count">{node.audio_count || ''}</span>
      </div>
      {isOpen && hasChildren && (
        <div className="tree-children">
          {node.children
            .filter((c) => c.kind === 'folder')
            .map((child) => (
              <TreeView
                key={child.rel_path}
                node={child}
                depth={depth + 1}
                selected={selected}
                onSelect={onSelect}
                forceOpen={forceOpen}
              />
            ))}
        </div>
      )}
    </div>
  )
}

type LibKind = 'local' | 'webdav' | 'alist'

const LIB_KIND_LABEL: Record<LibKind, string> = {
  local: '本地目录',
  webdav: 'WebDAV 网盘',
  alist: 'AList 网盘',
}

const LIB_KIND_HINT: Record<LibKind, string> = {
  local: '填服务所在系统的绝对路径。Docker 部署时填容器内路径（如 /music），不是 Windows 的 W:\\；Windows 原生运行时才填 W:\\音乐。',
  webdav: '标准 WebDAV 服务地址，例如 https://dav.example.com/。',
  alist: 'AList 开启 WebDAV 后的地址，通常是 https://你的域名/dav。',
}

function AddLibrary({ onDone, onClose }: { onDone: () => void; onClose?: () => void }) {
  const [kind, setKind] = useState<LibKind>('webdav')
  const [name, setName] = useState('')
  const [root, setRoot] = useState('')
  const [user, setUser] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const qc = useQueryClient()
  const remote = kind !== 'local'

  const create = useMutation({
    mutationFn: () =>
      api.createLibrary({
        name: name || (remote ? LIB_KIND_LABEL[kind] : '本地库'),
        kind,
        root,
        url: remote ? root : undefined,
        username: user,
        password,
        probe_write: remote,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['libraries'] })
      onDone()
      onClose?.()
    },
    onError: (e: Error) => setError(e.message),
  })

  const form = (
    <div className="card lib-card">
      <div className="source-head">
        <h3 style={{ margin: 0 }}>添加资料库</h3>
        <div className="spacer" />
        {onClose && <button className="ghost" onClick={onClose}>关闭</button>}
      </div>
      <div className="field">
        <label>类型</label>
        <select value={kind} onChange={(e) => setKind(e.target.value as LibKind)}>
          {(Object.keys(LIB_KIND_LABEL) as LibKind[]).map((k) => (
            <option key={k} value={k}>{LIB_KIND_LABEL[k]}</option>
          ))}
        </select>
      </div>
      <div className="field">
        <label>名称</label>
        <input value={name} onChange={(e) => setName(e.target.value)} placeholder="例如：123pan 音频" />
      </div>
      <div className="field">
        <label>{remote ? '服务地址' : '绝对路径'}</label>
        <input
          value={root}
          onChange={(e) => setRoot(e.target.value)}
          placeholder={kind === 'local' ? '/music（Docker）或 W:\\音乐（Windows 原生）' : 'https://host/dav/'}
        />
      </div>
      <div className="hint">{LIB_KIND_HINT[kind]}</div>
      {remote && (
        <>
          <div className="field">
            <label>用户名</label>
            <input value={user} onChange={(e) => setUser(e.target.value)} autoComplete="off" />
          </div>
          <div className="field">
            <label>密码 / 应用密码</label>
            <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="off" />
          </div>
          <div className="hint">
            建立前会做能力探测：Range 决定能否只读文件头，PUT/MOVE 决定能否写回。探测会在库里建一个
            <code> .tunetag-probe/ </code>然后删掉。
          </div>
        </>
      )}
      {error && <div className="error">{error}</div>}
      <button className="primary" disabled={!root || create.isPending} onClick={() => create.mutate()}>
        {create.isPending ? '探测中…' : '添加'}
      </button>
    </div>
  )

  return onClose ? (
    <div className="modal" onClick={onClose}>
      <div className="modal-card lib-modal" onClick={(e) => e.stopPropagation()}>{form}</div>
    </div>
  ) : (
    <div className="empty">{form}</div>
  )
}

function SourceSettings({ onClose }: { onClose: () => void }) {
  const qc = useQueryClient()
  const sources = useQuery({ queryKey: ['sources'], queryFn: api.sources })
  const priority = useQuery({ queryKey: ['priority'], queryFn: api.priority })
  const [creds, setCreds] = useState<Record<string, Record<string, string>>>({})
  const [tested, setTested] = useState<Record<string, string>>({})
  const [matrix, setMatrix] = useState<PriorityMatrix | null>(null)
  const [lang, setLang] = useState<'zh' | 'other'>('zh')

  useEffect(() => {
    if (priority.data) setMatrix(priority.data.matrix)
  }, [priority.data])

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ['sources'] })
    qc.invalidateQueries({ queryKey: ['priority'] })
  }

  const update = useMutation({
    mutationFn: ({ name, payload }: { name: string; payload: Record<string, unknown> }) => api.updateSource(name, payload),
    onSuccess: () => {
      refresh()
      setTested({})
    },
  })

  const test = useMutation({
    mutationFn: (name: string) => api.testSource(name),
    onSuccess: (res, name) => setTested((prev) => ({ ...prev, [name]: `${res.ok ? '✓' : '✗'} ${res.message}` })),
    onError: (e: Error, name) => setTested((prev) => ({ ...prev, [name]: `✗ ${e.message}` })),
  })

  const savePriority = useMutation({
    mutationFn: () => api.savePriority(matrix!.fields),
    onSuccess: () => refresh(),
  })
  const resetPriority = useMutation({
    mutationFn: () => api.resetPriority(),
    onSuccess: () => refresh(),
  })

  const move = (field: string, source: string, delta: number) => {
    setMatrix((prev) => {
      if (!prev) return prev
      const order = [...prev.fields[field][lang]]
      const i = order.indexOf(source)
      const j = i + delta
      if (i < 0 || j < 0 || j >= order.length) return prev
      ;[order[i], order[j]] = [order[j], order[i]]
      return { ...prev, fields: { ...prev.fields, [field]: { ...prev.fields[field], [lang]: order } } }
    })
  }

  return (
    <div className="modal" onClick={onClose}>
      <div className="modal-card wide" onClick={(e) => e.stopPropagation()}>
        <h3 style={{ margin: 0 }}>音源设置</h3>
        <div className="hint">
          网易云 / QQ 匿名可用；Spotify 需要开发者应用的 Client ID / Secret；汽水官方接口需要动态签名，
          只能接自建代理（默认关闭）。凭据加密存本地库，界面不回显原文。
        </div>
        {(sources.data?.items ?? []).map((s: SourceInfo) => {
          const fields = s.credential_fields ?? []
          return (
            <div key={s.name} className="source-row">
              <div className="source-head">
                <b>{s.label}</b>
                <span className="mono">{s.name}</span>
                <label className="switch">
                  <input
                    type="checkbox"
                    checked={s.enabled}
                    onChange={(e) => update.mutate({ name: s.name, payload: { enabled: e.target.checked } })}
                  />
                  <span>{s.enabled ? '启用' : '停用'}</span>
                </label>
                <span className="hint" style={{ marginLeft: 'auto' }}>
                  {s.credential_names?.length ? `已配 ${s.credential_names.join('、')}` : '未配凭据'}
                </span>
              </div>
              <div className="source-meta">
                <label>
                  顺序
                  <input
                    type="number"
                    value={s.priority}
                    onChange={(e) => update.mutate({ name: s.name, payload: { priority: Number(e.target.value) } })}
                  />
                </label>
                <label>
                  QPS
                  <input
                    type="number"
                    min={0.1}
                    max={20}
                    step={0.5}
                    value={s.rate_limit}
                    onChange={(e) => update.mutate({ name: s.name, payload: { rate_limit: Number(e.target.value) } })}
                  />
                </label>
                <span className="hint">能力：{(s.capabilities ?? []).join(' / ')}</span>
              </div>
              <div className="source-body">
                {fields.map((f) => (
                  <input
                    key={f.name}
                    type={f.secret ? 'password' : 'text'}
                    title={f.help}
                    placeholder={f.placeholder ?? `${f.label}（留空不改）`}
                    value={creds[s.name]?.[f.name] ?? ''}
                    onChange={(e) =>
                      setCreds((prev) => ({
                        ...prev,
                        [s.name]: { ...(prev[s.name] ?? {}), [f.name]: e.target.value },
                      }))
                    }
                    autoComplete="off"
                  />
                ))}
                <button
                  className="ghost"
                  disabled={!Object.values(creds[s.name] ?? {}).some(Boolean)}
                  onClick={() =>
                    update.mutate({ name: s.name, payload: { credentials: creds[s.name] } })
                  }
                >
                  保存凭据
                </button>
                <button className="ghost" disabled={test.isPending} onClick={() => test.mutate(s.name)}>
                  测试
                </button>
              </div>
              {tested[s.name] && <div className="hint">{tested[s.name]}</div>}
            </div>
          )
        })}

        <div className="priority-block">
          <div className="source-head">
            <b>字段级来源优先级</b>
            <span className="hint">同一首歌的字段从不同源取：ISRC 优先 Spotify，华语专辑优先 QQ，歌词优先网易云</span>
            <div className="spacer" />
            <button className={`ghost ${lang === 'zh' ? 'active' : ''}`} onClick={() => setLang('zh')}>中文曲</button>
            <button className={`ghost ${lang === 'other' ? 'active' : ''}`} onClick={() => setLang('other')}>外语曲</button>
          </div>
          {matrix ? (
            <div className="priority-grid">
              {Object.entries(matrix.fields).map(([field, langs]) => (
                <div key={field} className="priority-row">
                  <span className="field-label">{field}</span>
                  {langs[lang].map((source, idx) => (
                    <span key={source} className="priority-chip">
                      <button className="mini" disabled={idx === 0} onClick={() => move(field, source, -1)}>‹</button>
                      <span>{source}</span>
                      <button className="mini" disabled={idx === langs[lang].length - 1} onClick={() => move(field, source, 1)}>›</button>
                    </span>
                  ))}
                </div>
              ))}
            </div>
          ) : (
            <div className="hint">加载中…</div>
          )}
          <div className="hint">
            只有分数贴近第一名的候选才参与混选（±0.10）；ISRC / 音轨号禁止从低分候选兜底，防止串歌。
            歌词与音轨号固定取第一名候选，不跨版本拼接。
          </div>
          <div className="source-body">
            <button className="primary" disabled={!matrix || savePriority.isPending} onClick={() => savePriority.mutate()}>
              保存优先级
            </button>
            <button className="ghost" onClick={() => resetPriority.mutate()}>恢复默认</button>
            {priority.data?.custom && <span className="hint">当前使用自定义顺序</span>}
          </div>
        </div>
        <button className="ghost" onClick={onClose}>关闭</button>
      </div>
    </div>
  )
}

function Overview({ onClose }: { onClose: () => void }) {
  const [days, setDays] = useState(30)
  const [detail, setDetail] = useState<number | null>(null)
  const stats = useQuery<Stats>({ queryKey: ['stats'], queryFn: api.stats })
  const logs = useQuery({ queryKey: ['logs', days], queryFn: () => api.logs(days) })
  const backup = useQuery({ queryKey: ['backup-info'], queryFn: api.backupInfo })
  const config = useQuery({ queryKey: ['effective-config'], queryFn: api.effectiveConfig })
  const qc = useQueryClient()
  const limits = useQuery({ queryKey: ['limits'], queryFn: api.limits })
  const [limitDraft, setLimitDraft] = useState<Record<string, string>>({})
  useEffect(() => {
    if (!limits.data) return
    setLimitDraft(Object.fromEntries(limits.data.items.map((i) => [i.name, String(i.value)])))
  }, [limits.data])
  const saveLimits = useMutation({
    mutationFn: () =>
      api.saveLimits(
        Object.fromEntries(limits.data?.items.map((i) => [i.name, Number(limitDraft[i.name] ?? i.value)]) ?? []),
      ),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['limits'] })
      qc.invalidateQueries({ queryKey: ['stats'] })
      qc.invalidateQueries({ queryKey: ['effective-config'] })
    },
  })
  const logDetail = useQuery({
    queryKey: ['log-detail', detail],
    queryFn: () => api.log(detail!),
    enabled: detail !== null,
  })
  const scrape = stats.data?.scrape
  return (
    <div className="modal" onClick={onClose}>
      <div className="modal-card wide" onClick={(e) => e.stopPropagation()}>
        <h3 style={{ margin: 0 }}>总览与记录</h3>

        <div className="overview-grid">
          <div className="stat-tile"><span>曲目</span><b>{stats.data?.tracks ?? '—'}</b></div>
          <div className="stat-tile"><span>体积</span><b>{fmtSize(stats.data?.size_bytes)}</b></div>
          <div className="stat-tile"><span>指纹覆盖</span><b>{fmtPct(stats.data?.audio_hash_coverage)}</b></div>
          <div className="stat-tile"><span>可自动</span><b>{scrape?.auto ?? '—'}</b></div>
          <div className="stat-tile"><span>待确认</span><b>{scrape?.review ?? '—'}</b></div>
          <div className="stat-tile"><span>刮削覆盖</span><b>{fmtPct(scrape?.coverage)}</b></div>
        </div>
        <div className="hint">
          今日上传 {fmtSize(stats.data?.quota?.used)} /{' '}
          {stats.data?.quota?.unlimited ? '不限' : fmtSize(stats.data?.quota?.limit)}，
          {stats.data?.quota?.unlimited ? '' : `剩余 ${fmtSize(stats.data?.quota?.remaining)}。`}
          阈值：自动 ≥ {fmtPct(scrape?.thresholds.auto)}，人工 ≥ {fmtPct(scrape?.thresholds.review)}。
        </div>

        <div className="overview-section">
          <div className="source-head">
            <b>写入历史</b>
            <span className="hint">按曲目 + 日期归组，共 {logs.data?.total ?? 0} 组</span>
            <div className="spacer" />
            <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
              <option value={7}>近 7 天</option>
              <option value={30}>近 30 天</option>
              <option value={90}>近 90 天</option>
            </select>
            <a className="ghost linkbtn" href={`/api/logs/export.csv?days=${days}`}>导出 CSV</a>
          </div>
          <div className="log-list">
            {(logs.data?.groups ?? []).map((g) => (
              <div key={`${g.track_id}-${g.date}`} className="log-row" onClick={() => setDetail(g.last_id)}>
                <span className="mono">{g.date}</span>
                <span className="log-path">{g.rel_path ?? `#${g.track_id}`}</span>
                <span className={g.failed ? 'bad' : 'ok'}>{g.succeeded} 成功 / {g.failed} 失败</span>
              </div>
            ))}
            {logs.data?.groups?.length === 0 && <div className="hint">这段时间还没有写入记录</div>}
          </div>
          {detail !== null && logDetail.data && (
            <div className="preview-box">
              <b>写入 #{detail}</b> · {logDetail.data.rel_path} · {logDetail.data.ok ? '成功' : '失败'}
              <pre>{JSON.stringify({ before: logDetail.data.before, after: logDetail.data.after }, null, 2)}</pre>
            </div>
          )}
        </div>

        <div className="overview-section">
          <div className="source-head"><b>备份与恢复</b></div>
          <div className="hint">
            {backup.data?.hint} 当前数据库 {fmtSize(backup.data?.db_bytes)}。
            {!backup.data?.has_secret && ' ⚠️ secret.key 不存在，已有凭据可能无法解密。'}
          </div>
          <div className="source-body">
            <a className="ghost linkbtn" href="/api/backup">下载数据库快照</a>
          </div>
        </div>

        <div className="overview-section">
          <div className="source-head">
            <b>体积限制</b>
            <span className="hint">改完立即生效，跟着数据库一起备份 · 填 0 = 不限制</span>
            <div className="spacer" />
            <button className="ghost" disabled={saveLimits.isPending} onClick={() => saveLimits.mutate()}>
              {saveLimits.isPending ? '保存中…' : '保存限制'}
            </button>
          </div>
          <div className="limit-list">
            {(limits.data?.items ?? []).map((item) => (
              <div key={item.name} className="limit-row">
                <div className="limit-top">
                  <b>{item.label}</b>
                  <span className="hint">默认 {item.default} {item.unit}</span>
                  <div className="spacer" />
                  <div className="limit-input">
                    <input
                      type="number"
                      min="0"
                      step="any"
                      aria-label={item.label}
                      value={limitDraft[item.name] ?? String(item.value)}
                      onChange={(e) => setLimitDraft((prev) => ({ ...prev, [item.name]: e.target.value }))}
                    />
                    <span>{item.unit}</span>
                  </div>
                </div>
                <div className="hint">{item.description}</div>
              </div>
            ))}
            {!limits.data && <div className="hint">加载中…</div>}
          </div>
        </div>

        <div className="overview-section">
          <div className="source-head"><b>运行参数</b><span className="hint">环境变量生效值，改完要重启服务</span></div>
          <div className="kv-grid">
            {Object.entries(config.data?.match ?? {}).map(([k, v]) => (
              <span key={k}><span className="hint">{k}</span> <b>{String(v)}</b></span>
            ))}
            {Object.entries(config.data?.write ?? {}).map(([k, v]) => (
              <span key={k}><span className="hint">{k}</span> <b>{String(v)}</b></span>
            ))}
          </div>
        </div>
        <button className="ghost" onClick={onClose}>关闭</button>
      </div>
    </div>
  )
}

function JobBanner({ job, onChange, onClose }: { job: Job; onChange: (j: Job) => void; onClose: () => void }) {
  const [showItems, setShowItems] = useState(false)
  // 每秒重渲染一次，让「用时」持续走动——慢网盘列目录时这也是一条活着的心跳
  const [, forceTick] = useState(0)
  const qc = useQueryClient()
  const active = ACTIVE_STATUS.includes(job.status)
  useEffect(() => {
    if (!active) return
    const timer = window.setInterval(() => forceTick((v) => v + 1), 1000)
    return () => window.clearInterval(timer)
  }, [active])
  const items = useQuery({
    queryKey: ['job-items', job.id],
    queryFn: () => api.jobItems(job.id),
    enabled: showItems,
    refetchInterval: showItems && ['pending', 'running'].includes(job.status) ? 2000 : false,
  })
  const ctrl = useMutation({
    mutationFn: (action: 'pause' | 'resume' | 'cancel' | 'retry') => {
      if (action === 'pause') return api.pauseJob(job.id)
      if (action === 'resume') return api.resumeJob(job.id)
      if (action === 'cancel') return api.cancelJob(job.id)
      return api.retryJob(job.id, true)
    },
    onSuccess: (res) => {
      onChange(res)
      qc.invalidateQueries({ queryKey: ['tree'] })
      qc.invalidateQueries({ queryKey: ['tracks'] })
      qc.invalidateQueries({ queryKey: ['stats'] })
      qc.invalidateQueries({ queryKey: ['current-jobs'] })
      qc.invalidateQueries({ queryKey: ['jobs-history'] })
    },
    onError: (e: Error) => window.alert(e.message),
  })
  const counts = job.counts ?? {}
  const failedCount = counts.failed ?? 0
  const pct = job.total ? Math.min(100, Math.round((job.done / job.total) * 100)) : 0
  const listing = jobListing(job)
  const msg = job.status === 'failed' ? job.error_msg : job.message ?? JOB_STATUS[job.status] ?? job.status
  const elapsed = active ? jobElapsed(job) : null
  return (
    <>
      <div className={`banner ${job.status === 'failed' ? 'failed' : ''} ${job.status === 'paused' ? 'paused' : ''}`}>
        <span className={`job-state ${job.status}`}>{JOB_STATUS[job.status] ?? job.status}</span>
        <span><b>{JOB_KIND[job.kind] ?? job.kind}</b> 任务 #{job.id}</span>
        {active && <span className="live-dot" title="后台任务实时运行中，进度每秒刷新" />}
        <span className="banner-msg" title={msg ?? ''}>{msg}</span>
        <div className={`progress ${active ? 'running' : ''} ${job.total && !listing ? '' : 'indeterminate'}`}>
          <i style={{ width: job.total && !listing ? `${pct}%` : '30%' }} />
        </div>
        <span className="num">
          {listing ? `列目录中 · 已发现 ${job.done} 首` : job.total ? `${pct}% · ${job.done}/${job.total}` : '正在列目录…'}
        </span>
        {elapsed && <span className="count-chip">用时 {elapsed}</span>}
        <span className="count-chip ok">{counts.success ?? 0} 成功</span>
        {!!failedCount && <span className="count-chip bad">{failedCount} 失败</span>}
        {!!counts.pending && <span className="count-chip">{counts.pending} 待处理</span>}
        <button className="ghost" onClick={() => setShowItems((v) => !v)}>
          {showItems ? '收起逐条' : '查看逐条'}
        </button>
        {active && job.status !== 'paused' && (
          <button className="ghost" disabled={ctrl.isPending} onClick={() => ctrl.mutate('pause')}>暂停</button>
        )}
        {(job.status === 'paused' || job.status === 'failed') && (
          <button className="ghost" disabled={ctrl.isPending} onClick={() => ctrl.mutate('resume')}>继续</button>
        )}
        {active && (
          <button className="ghost" disabled={ctrl.isPending} onClick={() => ctrl.mutate('cancel')}>取消</button>
        )}
        {!active && !!failedCount && (
          <button className="ghost" disabled={ctrl.isPending} onClick={() => ctrl.mutate('retry')}>重试失败项</button>
        )}
        <button className="ghost" onClick={onClose} title="隐藏进度条（任务仍会在后台继续）">×</button>
      </div>
      {showItems && (
        <div className="failed-list">
          {items.isLoading && <div className="hint">加载逐条进度…</div>}
          {items.data?.length === 0 && <div className="hint">这个任务没有逐条记录（扫描任务除外）</div>}
          {items.data?.map((item) => (
            <div key={item.id} className={`failed-row item-${item.status}`}>
              <span className={`item-state ${item.status}`}>{item.status}</span>
              <span className="mono">#{item.track_id}</span>
              <span className="log-path">{item.rel_path ?? '（曲目已删除）'}</span>
              <span className="mono">
                {item.bucket ? `${item.bucket} ${fmtPct(item.score)}` : item.fields?.length ? item.fields.join(' ') : ''}
              </span>
              <span className="hint">{item.error_msg}</span>
            </div>
          ))}
        </div>
      )}
    </>
  )
}

function History({ onClose, onJob }: { onClose: () => void; onJob: (j: Job) => void }) {
  const [tab, setTab] = useState<'write' | 'jobs'>('write')
  const [days, setDays] = useState(30)
  const [detail, setDetail] = useState<number | null>(null)
  const qc = useQueryClient()
  const logs = useQuery({ queryKey: ['logs', days], queryFn: () => api.logs(days) })
  const jobs = useQuery({ queryKey: ['jobs-history'], queryFn: () => api.jobs(false) })
  const logDetail = useQuery({
    queryKey: ['log-detail', detail],
    queryFn: () => api.log(detail!),
    enabled: detail !== null,
  })
  const retry = useMutation({
    mutationFn: (id: number) => api.retryJob(id, true),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['jobs-history'] }),
    onError: (e: Error) => window.alert(e.message),
  })
  return (
    <div className="modal" onClick={onClose}>
      <div className="modal-card wide" onClick={(e) => e.stopPropagation()}>
        <div className="source-head">
          <h3 style={{ margin: 0 }}>操作历史</h3>
          <div className="spacer" />
          <button className={`ghost ${tab === 'write' ? 'active' : ''}`} onClick={() => setTab('write')}>写入记录</button>
          <button className={`ghost ${tab === 'jobs' ? 'active' : ''}`} onClick={() => setTab('jobs')}>批量任务</button>
        </div>

        {tab === 'write' ? (
          <>
            <div className="hint">
              按「曲目 + 日期」归组，共 {logs.data?.total ?? 0} 组。每条写入都有快照，可到曲目详情页回滚。
            </div>
            <div className="source-head">
              <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
                <option value={7}>近 7 天</option>
                <option value={30}>近 30 天</option>
                <option value={90}>近 90 天</option>
                <option value={365}>近一年</option>
              </select>
              <div className="spacer" />
              <a className="ghost linkbtn" href={`/api/logs/export.csv?days=${days}`}>导出 CSV</a>
            </div>
            <div className="log-list">
              {(logs.data?.groups ?? []).map((g) => (
                <div key={`${g.track_id}-${g.date}`} className="log-row" onClick={() => setDetail(g.last_id)}>
                  <span className="mono">{g.date}</span>
                  <span className="log-path">{g.rel_path ?? `#${g.track_id}`}</span>
                  <span className={g.failed ? 'bad' : 'ok'}>{g.succeeded} 成功 / {g.failed} 失败</span>
                </div>
              ))}
              {logs.data?.groups?.length === 0 && <div className="hint">这段时间还没有写入记录</div>}
            </div>
            {detail !== null && logDetail.data && (
              <div className="preview-box">
                <b>写入 #{detail}</b> · {logDetail.data.rel_path} · {logDetail.data.ok ? '成功' : '失败'}
                <pre>{JSON.stringify({ before: logDetail.data.before, after: logDetail.data.after }, null, 2)}</pre>
              </div>
            )}
          </>
        ) : (
          <>
            <div className="hint">失败的任务可以只重跑失败条目，不会把成功的几百首再跑一遍。</div>
            <div className="log-list">
              {(jobs.data ?? []).map((j) => (
                <div key={j.id} className="log-row job-history-row">
                  <span className="mono">#{j.id} {j.kind}</span>
                  <span className="log-path">{j.message ?? '—'}</span>
                  <span>
                    <span className={`job-state ${j.status}`}>{j.status}</span>
                    <span className="mono"> {j.done}/{j.total}</span>
                    {!['pending', 'running', 'paused'].includes(j.status) && (j.counts?.failed ?? 0) > 0 && (
                      <button className="ghost mini-btn" onClick={() => retry.mutate(j.id)}>重试失败</button>
                    )}
                    <button className="ghost mini-btn" onClick={() => { onJob(j); onClose() }}>进度</button>
                  </span>
                </div>
              ))}
            </div>
          </>
        )}
        <button className="ghost" onClick={onClose}>关闭</button>
      </div>
    </div>
  )
}

/** 扫描列目录阶段 done == total 只是「这一层处理完了」，不能显示 100%，
 *  否则慢网盘上又变回用户说的「4/4 就不动」。 */
function jobListing(job: Job): boolean {
  return job.kind === 'scan' && ACTIVE_STATUS.includes(job.status) && (job.message ?? '').includes('正在列目录')
}

type JobAction = 'pause' | 'resume' | 'cancel' | 'retry'

function JobCard({
  job, onPick, onAction, busy,
}: {
  job: Job
  onPick: (j: Job) => void
  onAction: (id: number, action: JobAction) => void
  busy: boolean
}) {
  const active = ACTIVE_STATUS.includes(job.status)
  const listing = jobListing(job)
  const pct = job.total ? Math.min(100, Math.round((job.done / job.total) * 100)) : 0
  const failed = job.counts?.failed ?? 0
  return (
    <div className="job-card">
      <div className="job-card-head">
        <span className={`job-state ${job.status}`}>{JOB_STATUS[job.status] ?? job.status}</span>
        <b>{JOB_KIND[job.kind] ?? job.kind} #{job.id}</b>
        <span className="mono">{listing ? '列目录中' : `${job.done}/${job.total}`}</span>
        {jobElapsed(job) && <span className="hint">用时 {jobElapsed(job)}</span>}
        <div className="spacer" />
        <button className="ghost mini-btn" onClick={() => onPick(job)}>显示进度条</button>
      </div>
      <div className={`progress ${active ? 'running' : ''} ${job.total && !listing ? '' : 'indeterminate'}`}>
        <i style={{ width: job.total && !listing ? `${pct}%` : '30%' }} />
      </div>
      <div className="hint job-card-msg" title={job.message ?? ''}>{job.message ?? '—'}</div>
      <div className="job-card-actions">
        {active && job.status !== 'paused' && (
          <button className="ghost mini-btn" disabled={busy} onClick={() => onAction(job.id, 'pause')}>暂停</button>
        )}
        {(job.status === 'paused' || job.status === 'failed') && (
          <button className="ghost mini-btn" disabled={busy} onClick={() => onAction(job.id, 'resume')}>继续</button>
        )}
        {active && (
          <button className="ghost mini-btn" disabled={busy} onClick={() => onAction(job.id, 'cancel')}>取消</button>
        )}
        {!active && failed > 0 && (
          <button className="ghost mini-btn" disabled={busy} onClick={() => onAction(job.id, 'retry')}>重试失败项</button>
        )}
      </div>
    </div>
  )
}

function CurrentJob({
  data, onClose, onJob,
}: {
  data?: CurrentJobs
  onClose: () => void
  onJob: (j: Job) => void
}) {
  const qc = useQueryClient()
  const ctrl = useMutation({
    mutationFn: ({ id, action }: { id: number; action: JobAction }) => {
      if (action === 'pause') return api.pauseJob(id)
      if (action === 'resume') return api.resumeJob(id)
      if (action === 'cancel') return api.cancelJob(id)
      return api.retryJob(id, true)
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['current-jobs'] })
      qc.invalidateQueries({ queryKey: ['jobs-history'] })
      qc.invalidateQueries({ queryKey: ['tree'] })
      qc.invalidateQueries({ queryKey: ['tracks'] })
      qc.invalidateQueries({ queryKey: ['stats'] })
    },
    onError: (e: Error) => window.alert(e.message),
  })
  const active = data?.active ?? []
  const recent = data?.recent ?? null
  const pick = (j: Job) => { onJob(j); onClose() }
  const act = (id: number, action: JobAction) => ctrl.mutate({ id, action })
  return (
    <div className="modal" onClick={onClose}>
      <div className="modal-card wide" onClick={(e) => e.stopPropagation()}>
        <div className="source-head">
          <h3 style={{ margin: 0 }}>当前任务</h3>
          <div className="spacer" />
          <button className="ghost" onClick={() => qc.invalidateQueries({ queryKey: ['current-jobs'] })}>刷新</button>
          <button className="ghost" onClick={onClose}>×</button>
        </div>
        <div className="hint">
          后台任务不会因为关掉进度条或关闭页面而停止，刷新后可从这里找回。
          扫描大网盘时「已发现 / 已处理」会随列目录逐步增长，进度数字停留时请看消息里的耗时是否在走。
        </div>
        {!data && <div className="hint">加载中…</div>}
        {data && active.length === 0 && <div className="empty-jobs">当前没有运行中的任务</div>}
        {active.map((j) => (
          <JobCard key={j.id} job={j} onPick={pick} onAction={act} busy={ctrl.isPending} />
        ))}
        {recent && (
          <>
            <div className="section-title">最近一次任务</div>
            <JobCard job={recent} onPick={pick} onAction={act} busy={ctrl.isPending} />
          </>
        )}
        <button className="ghost" onClick={onClose}>关闭</button>
      </div>
    </div>
  )
}

export default function App() {
  const qc = useQueryClient()
  // 位置同步到 URL：便于直接分享「某个库某个目录」，也方便无头截图核对。
  // 注意必须在使用它的 useState 之前求值——放到下面会踩 TDZ，整页白屏。
  const initial = new URLSearchParams(window.location.search)
  const [libraryId, setLibraryId] = useState<number | null>(() => {
    const lib = initial.get('lib')
    return lib ? Number(lib) : null
  })
  const [selectedDir, setSelectedDir] = useState(() => initial.get('dir') ?? '')
  const [dirFilter, setDirFilter] = useState('')
  const [pageSize, setPageSize] = useState(200)
  const [bucket, setBucket] = useState('')
  const [selectedTrack, setSelectedTrack] = useState<number | null>(null)
  const [job, setJob] = useState<Job | null>(null)
  const [showCurrentJob, setShowCurrentJob] = useState(false)
  // 用户主动 × 掉的进度条不要被 5 秒一次的「当前任务」轮询又弹回来
  const dismissedJob = useRef<number | null>(null)
  const [showSettings, setShowSettings] = useState(false)
  const [showOverview, setShowOverview] = useState(false)
  const [showHistory, setShowHistory] = useState(false)
  const [showAddLibrary, setShowAddLibrary] = useState(false)
  const [confirmDeleteLib, setConfirmDeleteLib] = useState<Library | null>(null)
  // 本批次只用哪个源；空串 = 所有启用源。设置页的开关管"默认"，这里管"这一次"。
  const [scrapeSource, setScrapeSource] = useState('')
  const [writeScope, setWriteScope] = useState<'all' | 'auto'>('all')
  // 批量写入的附属文件开关（默认不生成，跟详情页一致）
  const [batchSideLrc, setBatchSideLrc] = useState(false)
  const [batchSideCover, setBatchSideCover] = useState(false)
  const [theme, toggleTheme] = useTheme()

  // 顶栏徽标 + 刷新恢复：服务端才是任务状态的唯一真相
  const currentJobs = useQuery({
    queryKey: ['current-jobs'],
    queryFn: api.currentJobs,
    refetchInterval: 5000,
  })
  const activeJobs = currentJobs.data?.active ?? []
  // 扫描/刮削/写入在后端都是分批提交、数据逐步可见的。旧行为只在任务 success
  // 时 invalidate 一次，用户看到的就是「扫描完才一次性蹦出来」。有活跃任务时
  // 让列表、目录树、统计跟着后端节奏一起长出来。
  const liveRefresh = activeJobs.length > 0 || !!(job && ACTIVE_STATUS.includes(job.status))
  const libraries = useQuery({
    queryKey: ['libraries'],
    queryFn: api.libraries,
    refetchInterval: liveRefresh ? 2000 : false,
  })
  const stats = useQuery({ queryKey: ['stats'], queryFn: api.stats, refetchInterval: liveRefresh ? 2000 : false })
  const sourceOptions = useQuery({ queryKey: ['sources'], queryFn: api.sources })
  const libs = libraries.data ?? []

  useEffect(() => {
    if (libraryId === null && libs.length) setLibraryId(libs[0].id)
  }, [libs, libraryId])

  useEffect(() => {
    if (libraryId === null) return
    const qs = new URLSearchParams()
    qs.set('lib', String(libraryId))
    if (selectedDir) qs.set('dir', selectedDir)
    window.history.replaceState(null, '', `?${qs.toString()}`)
  }, [libraryId, selectedDir])

  const lib: Library | undefined = useMemo(() => libs.find((l) => l.id === libraryId), [libs, libraryId])
  const tree = useQuery({
    queryKey: ['tree', libraryId],
    queryFn: () => api.tree(libraryId!),
    enabled: libraryId !== null,
    refetchInterval: liveRefresh ? 2000 : false,
  })
  useEffect(() => { setPageSize(200) }, [libraryId, selectedDir, bucket])
  const filteredTree = useMemo(
    () => (tree.data ? filterTree(tree.data, dirFilter.trim().toLowerCase()) : null),
    [tree.data, dirFilter],
  )
  const tracks = useQuery({
    queryKey: ['tracks', libraryId, selectedDir, bucket, pageSize],
    queryFn: () =>
      api.tracks({
        library_id: libraryId!,
        dir: selectedDir || undefined,
        bucket: bucket || undefined,
        page_size: Math.min(500, pageSize),
      }),
    enabled: libraryId !== null,
    refetchInterval: liveRefresh ? 2000 : false,
  })

  // 刷新页面 / 切资料库 / 关掉进度条之后，把服务端仍在跑的任务找回来
  useEffect(() => {
    if (!activeJobs.length) return
    const latest = activeJobs[0]
    setJob((prev) => {
      if (prev && ACTIVE_STATUS.includes(prev.status)) return prev
      if (dismissedJob.current === latest.id) return prev
      return latest
    })
  }, [currentJobs.data])

  const startJob = (jobId: number) => {
    dismissedJob.current = null
    setJob({ id: jobId, kind: '', library_id: libraryId, status: 'pending', total: 0, done: 0, message: '排队中', error_code: null, error_msg: null })
    qc.invalidateQueries({ queryKey: ['current-jobs'] })
  }

  const scan = useMutation({
    mutationFn: () => api.scan(libraryId!, false),
    onSuccess: (data) => startJob(data.job_id),
  })

  const deleteLib = useMutation({
    mutationFn: (id: number) => api.deleteLibrary(id),
    onSuccess: (_res, id) => {
      if (libraryId === id) {
        setLibraryId(null)
        setSelectedDir('')
        setSelectedTrack(null)
      }
      setConfirmDeleteLib(null)
      qc.invalidateQueries({ queryKey: ['libraries'] })
      qc.invalidateQueries({ queryKey: ['stats'] })
    },
    onError: (e: Error) => window.alert(`删除失败：${e.message}`),
  })

  const batchScrape = useMutation({
    mutationFn: () =>
      api.batchScrape({
        library_id: libraryId,
        dir: selectedDir || undefined,
        limit: 300,
        sources: scrapeSource ? [scrapeSource] : [],
      }),
    onSuccess: (data) => {
      if (data.job_id) startJob(data.job_id)
      else window.alert('没有符合条件的曲目')
    },
    onError: (e: Error) => window.alert(e.message),
  })

  const batchApply = useMutation({
    mutationFn: () =>
      api.batchApply({
        library_id: libraryId,
        dir: selectedDir || undefined,
        // all = 连人工队列一起写（用户要的"一键写入"）；auto = 只写高分
        min_confidence:
          writeScope === 'all'
            ? (stats.data?.scrape?.thresholds.review ?? 0.6)
            : (stats.data?.scrape?.thresholds.auto ?? 0.86),
        skip_applied: true,
        write_lrc: batchSideLrc,
        write_folder_cover: batchSideCover,
      }),
    onSuccess: (res) => {
      if (res.job_id) startJob(res.job_id)
      else window.alert(res.message ?? '没有达到阈值的曲目')
    },
    onError: (e: Error) => window.alert(e.message),
  })

  useEffect(() => {
    if (!job || ['success', 'failed', 'cancelled'].includes(job.status)) return
    const stop = watchJob(job.id, setJob, (done) => {
      setJob(done)
      qc.invalidateQueries({ queryKey: ['tree'] })
      qc.invalidateQueries({ queryKey: ['tracks'] })
      qc.invalidateQueries({ queryKey: ['libraries'] })
      qc.invalidateQueries({ queryKey: ['stats'] })
      qc.invalidateQueries({ queryKey: ['track'] })
    })
    return stop
  }, [job?.id, job?.status])

  if (!libraries.isLoading && libs.length === 0) {
    return (
      <div className="app">
        <header className="topbar">
          <div className="brand">
            <div className="logo-mark">♪</div>
            <b>TuneTag</b>
            <span>音乐元数据刮削站</span>
          </div>
        </header>
        <AddLibrary onDone={() => libraries.refetch()} />
      </div>
    )
  }

  // paused 也算"占用"：一个任务还没处理完，别让用户再叠一个上去。
  // 以服务端的活跃任务为准——用户关掉进度条后本地 job 是 null，但后台还在跑。
  const running = liveRefresh
  const items = tracks.data?.items ?? []
  const scrape = stats.data?.scrape

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <div className="logo-mark">♪</div>
          <b>TuneTag</b>
          <span>音乐元数据刮削站</span>
        </div>
        <div className="chips">
          <span>曲目<b>{stats.data?.tracks ?? 0}</b></span>
          <span>已刮<b>{scrape?.scraped ?? 0}</b></span>
          <span>可自动<b>{scrape?.auto ?? 0}</b></span>
          <span>待确认<b>{scrape?.review ?? 0}</b></span>
          <span>体积<b>{fmtSize(stats.data?.size_bytes)}</b></span>
        </div>
        <button className="ghost" onClick={() => setShowOverview(true)}>总览</button>
        <button
          className={`ghost task-entry ${activeJobs.length ? 'busy' : ''}`}
          onClick={() => { currentJobs.refetch(); setShowCurrentJob(true) }}
          title="查看当前正在运行的任务，或找回刷新前的进度"
        >
          {activeJobs.length > 0 && <span className="task-pulse" />}
          当前任务{activeJobs.length ? ` · ${activeJobs.length}` : ''}
        </button>
        <button className="ghost" onClick={() => setShowHistory(true)}>历史</button>
        <button className="ghost" onClick={() => setShowSettings(true)}>音源</button>
        <button className="ghost theme-toggle" onClick={toggleTheme} title={theme === 'dark' ? '切换到浅色模式' : '切换到深色模式'}>
          <span className="tt-ico">{theme === 'dark' ? '☀' : '☾'}</span>
          {theme === 'dark' ? '浅色' : '深色'}
        </button>
      </header>

      <div className="layout">
        <aside className="sidebar">
          <div className="section-title row">
            <span>资料库</span>
            <button className="mini add-lib" title="添加资料库（本地 / WebDAV / AList）" onClick={() => setShowAddLibrary(true)}>＋</button>
          </div>
          <div className="libbars">
            {libs.map((l) => (
              <div
                key={l.id}
                className={`libitem ${l.id === libraryId ? 'active' : ''}`}
                onClick={() => {
                  setLibraryId(l.id)
                  setSelectedDir('')
                  setSelectedTrack(null)
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{l.name}</div>
                  <div className="hint">{l.track_count} 首 · {l.writable ? '可写' : '只读'}</div>
                </div>
                <div className="libitem-tail">
                  <span className={`badge ${l.writable ? 'rw' : 'ro'} meta`}>{LIB_KIND_LABEL[l.kind as LibKind] ?? l.kind}</span>
                  <button
                    className="mini lib-del"
                    title={`删除资料库「${l.name}」及其索引记录（不删除源文件）`}
                    disabled={deleteLib.isPending}
                    onClick={(e) => { e.stopPropagation(); setConfirmDeleteLib(l) }}
                  >✕</button>
                </div>
              </div>
            ))}
          </div>
          <div className="section-title">目录</div>
          {tree.data && (
            <div className="tree-tools">
              <input
                className="tree-search"
                placeholder="搜索目录名…"
                value={dirFilter}
                onChange={(e) => setDirFilter(e.target.value)}
              />
            </div>
          )}
          {filteredTree ? (
            <TreeView
              node={filteredTree}
              depth={0}
              selected={selectedDir}
              forceOpen={!!dirFilter.trim()}
              onSelect={(rel) => {
                setSelectedDir(rel)
                setSelectedTrack(null)
              }}
            />
          ) : tree.data ? (
            <div className="tree-empty">没有匹配的目录</div>
          ) : (
            <div className="hint" style={{ padding: 10 }}>
              {tree.isLoading ? '加载中…' : '还没有数据，点右上「扫描」'}
            </div>
          )}
        </aside>

        <main className="main">
          <div className="mainbar">
            <div>
              <div style={{ fontWeight: 600 }}>{selectedDir || lib?.name || '—'}</div>
              <div className="path">
                {selectedDir ? `/${selectedDir}` : lib?.root} · {tracks.data?.total ?? 0} 首
              </div>
            </div>
            <div className="spacer" />
            <select className="bucket" value={bucket} onChange={(e) => setBucket(e.target.value)}>
              <option value="">全部状态</option>
              <option value="auto">可自动（≥{fmtPct(scrape?.thresholds.auto ?? 0.86)}）</option>
              <option value="review">待确认</option>
              <option value="not_found">未找到</option>
            </select>
            <select
              className="bucket"
              value={scrapeSource}
              onChange={(e) => setScrapeSource(e.target.value)}
              title="指定本次刮削使用哪个音源；不指定则用所有启用中的源"
            >
              <option value="">音源：全部</option>
              {(sourceOptions.data?.items ?? []).map((s: SourceInfo) => (
                <option key={s.name} value={s.name}>音源：{s.label}{s.enabled ? '' : '（已停用）'}</option>
              ))}
            </select>
            <button className="ghost" disabled={!lib || !!running} onClick={() => batchScrape.mutate()}>
              {scrapeSource ? `用${sourceOptions.data?.items.find((s: SourceInfo) => s.name === scrapeSource)?.label ?? ''}刮削本目录` : '刮削本目录'}
            </button>
            <select
              className="bucket"
              value={writeScope}
              onChange={(e) => setWriteScope(e.target.value as 'all' | 'auto')}
              title="一键写入的范围"
            >
              <option value="all">写入：全部已刮削（≥{fmtPct(scrape?.thresholds.review ?? 0.6)}）</option>
              <option value="auto">写入：仅高分（≥{fmtPct(scrape?.thresholds.auto ?? 0.86)}）</option>
            </select>
            <label className="sidecar" title="勾选后批量写入会另外生成 歌名.lrc 歌词文件">
              <input type="checkbox" checked={batchSideLrc} onChange={(e) => setBatchSideLrc(e.target.checked)} />
              .lrc
            </label>
            <label className="sidecar" title="勾选后批量写入会在目录放一张 cover.jpg">
              <input type="checkbox" checked={batchSideCover} onChange={(e) => setBatchSideCover(e.target.checked)} />
              cover.jpg
            </label>
            <button
              className="primary"
              disabled={!lib || !lib.writable || !!running}
              onClick={() => {
                const scope = writeScope === 'all' ? '全部已刮削' : '仅高分'
                const extras = [batchSideLrc && '.lrc', batchSideCover && 'cover.jpg'].filter(Boolean).join('、')
                const side = extras ? `\n并生成附属文件：${extras}` : '\n不生成 .lrc / cover.jpg 附属文件，只写进音频内嵌标签'
                if (window.confirm(`一键写入${scope}的曲目？${side}\n写入前自动快照，写完可逐首回滚；已写入的曲目会跳过。`)) {
                  batchApply.mutate()
                }
              }}
            >
              一键写入
            </button>
            <button className="ghost" disabled={!lib} onClick={() => tree.refetch()}>
              刷新
            </button>
            <button className="primary" disabled={!lib || !!running} onClick={() => scan.mutate()}>
              {running ? '运行中…' : '扫描'}
            </button>
          </div>

          {lib && !lib.writable && (
            <div className="readonly-tip">
              这个库是只读的：可以扫描和刮削，但写回/回滚按钮不会开放。要真写标签，请添加本地目录库，
              或在网盘侧开通 WebDAV 写权限后重新探测。当前仍可从「总览」导出写入历史做人工处理。
            </div>
          )}

          {job && (
            <JobBanner
              job={job}
              onChange={setJob}
              onClose={() => { dismissedJob.current = job.id; setJob(null) }}
            />
          )}

          {liveRefresh && (
            <div className="live-tip">
              <span className="live-dot" />
              任务进行中，曲目、目录和统计会陆续出现，不用等扫描结束
            </div>
          )}

          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th style={{ width: '40%' }}>文件</th>
                  <th>状态</th>
                  <th className="num">置信度</th>
                  <th>格式</th>
                  <th className="num">时长</th>
                  <th className="num">码率</th>
                  <th className="num">大小</th>
                  <th>指纹</th>
                </tr>
              </thead>
              <tbody>
                {items.map((t) => (
                  <tr
                    key={t.id}
                    className={selectedTrack === t.id ? 'selected' : ''}
                    onClick={() => setSelectedTrack(t.id)}
                    style={{ cursor: 'pointer' }}
                  >
                    <td>
                      <div className="filename">
                        <StatusDot status={t.status} />
                        <span title={t.rel_path}>{t.name}</span>
                      </div>
                    </td>
                    <td><span className="status-pill" style={{ color: STATUS[t.status]?.color ?? 'var(--muted)' }}>{STATUS[t.status]?.label ?? t.status}</span></td>
                    <td className="num" style={{ color: t.confidence ? undefined : 'var(--muted)' }}>
                      {fmtPct(t.confidence)}
                    </td>
                    <td className="mono">{t.format ?? '—'}</td>
                    <td className="num">{fmtDuration(t.duration)}</td>
                    <td className="num">{t.bitrate ? `${Math.round(t.bitrate / 1000)}k` : '—'}</td>
                    <td className="num">{fmtSize(t.size)}</td>
                    <td className="mono" title={t.match_by ?? ''}>
                      {t.audio_hash ? t.audio_hash.slice(0, 8) : '—'}
                    </td>
                  </tr>
                ))}
                {!items.length && (
                  <tr>
                    <td colSpan={8} style={{ padding: 40, textAlign: 'center', color: 'var(--muted)' }}>
                      {tracks.isLoading ? '加载中…' : '这个目录下没有曲目'}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
            {!!tracks.data?.total && items.length < tracks.data.total && (
              <div className="load-more">
                <span>已显示 {items.length} / {tracks.data.total} 首</span>
                <button
                  className="ghost"
                  disabled={pageSize >= 500 || tracks.isFetching}
                  onClick={() => setPageSize((v) => Math.min(500, v + 200))}
                >
                  {pageSize >= 500 ? '最多 500 首，选子目录查看' : '加载更多'}
                </button>
              </div>
            )}
          </div>
        </main>

        {selectedTrack !== null && (
          <TrackDetail
            trackId={selectedTrack}
            onClose={() => setSelectedTrack(null)}
            onJob={startJob}
            source={scrapeSource || undefined}
          />
        )}
      </div>

      {showOverview && <Overview onClose={() => setShowOverview(false)} />}
      {showCurrentJob && (
        <CurrentJob
          data={currentJobs.data}
          onClose={() => setShowCurrentJob(false)}
          onJob={(j) => { dismissedJob.current = null; setJob(j) }}
        />
      )}
      {showHistory && <History onClose={() => setShowHistory(false)} onJob={setJob} />}
      {showSettings && <SourceSettings onClose={() => setShowSettings(false)} />}
      {showAddLibrary && (
        <AddLibrary onDone={() => libraries.refetch()} onClose={() => setShowAddLibrary(false)} />
      )}
      {confirmDeleteLib && (
        <div className="modal" onClick={() => setConfirmDeleteLib(null)}>
          <div className="modal-card confirm-modal" onClick={(e) => e.stopPropagation()}>
            <h3 style={{ margin: '0 0 8px' }}>删除资料库？</h3>
            <div className="hint" style={{ marginBottom: 14 }}>
              「{confirmDeleteLib.name}」的索引记录（{confirmDeleteLib.track_count} 首曲目、标签、日志）会被删除。
              <b>不会删除源文件</b>，下次添加同一个库重新扫描即可。
            </div>
            <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
              <button className="ghost" onClick={() => setConfirmDeleteLib(null)}>取消</button>
              <button
                className="primary danger"
                disabled={deleteLib.isPending}
                onClick={() => deleteLib.mutate(confirmDeleteLib.id)}
              >
                {deleteLib.isPending ? '删除中…' : '确认删除'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
