export type Library = {
  id: number
  name: string
  kind: 'local' | 'webdav'
  root: string
  writable: boolean
  capabilities: string[]
  notes: string[]
  track_count: number
  dir_count: number
  last_scan_at: string | null
  /** 添加资料库时返回：这个网盘之前刮削过多少首 */
  memory_hint?: { count: number; last_scraped_at: string | null; name: string } | null
}

export type TreeNode = {
  rel_path: string
  name: string
  kind: 'folder' | 'audio' | 'image'
  size: number
  mtime: number | null
  audio_count: number
  status_counts: Record<string, number>
  format: string | null
  duration: number | null
  bitrate: number | null
  audio_hash: string | null
  children: TreeNode[]
}

export type Track = {
  id: number
  library_id: number
  rel_path: string
  name: string
  format: string | null
  duration: number | null
  bitrate: number | null
  sample_rate: number | null
  channels: number | null
  size: number | null
  status: string
  confidence: number | null
  audio_hash: string | null
  audio_hash_bytes: number | null
  match_by: string | null
  /** 刮削档案：这首是否复用了历史成果 */
  memory_hit?: boolean
  memory_from?: string | null
  memory_scraped_at?: string | null
  memory_same_library?: boolean
}

/** 一首曲目的刮削档案提示。 */
export type MemoryHint = {
  hit: boolean
  library_name: string
  library_kind: string
  library_key: string
  same_library: boolean
  rel_path: string
  scraped_at: string | null
  applied_at: string | null
  confidence: number | null
  candidate_count: number
  hits: number
  key: string
}

export type MemoryStats = {
  total: number
  libraries: { key: string; name: string; kind: string; count: number; last_scraped_at: string | null }[]
  restored: number
  restored_by_library: Record<string, number>
  hint: { key: string; name: string; kind: string; count: number; last_scraped_at: string | null } | null
  recent: {
    filename: string
    library_name: string
    scraped_at: string | null
    applied_at: string | null
    confidence: number | null
  }[]
}

export type TrackPage = {
  total: number
  page: number
  page_size: number
  items: Track[]
}

export type Job = {
  id: number
  kind: string
  library_id: number | null
  status: 'pending' | 'running' | 'paused' | 'success' | 'failed' | 'cancelled'
  total: number
  done: number
  message: string | null
  error_code: string | null
  error_msg: string | null
  created_at?: string | null
  started_at?: string | null
  finished_at?: string | null
  counts?: Record<string, number>
  options?: Record<string, unknown>
}

export type CurrentJobs = { active: Job[]; recent: Job | null }

export type JobItem = {
  id: number
  track_id: number | null
  rel_path: string | null
  status: string
  attempts: number
  error_code: string | null
  error_msg: string | null
  score?: number | null
  bucket?: string | null
  fields?: string[]
}

export type Stats = {
  libraries: number
  tracks: number
  size_bytes: number
  duration_seconds: number
  by_status: Record<string, number>
  by_format: Record<string, number>
  audio_hash_coverage: number
  last_scan_at: string | null
  scrape?: {
    auto: number
    review: number
    not_found: number
    scraped: number
    coverage: number
    thresholds: { auto: number; review: number }
  }
  quota?: { used: number; limit: number; remaining: number; date: string; unlimited?: boolean }
}

export type CandidateRow = {
  source: string
  source_id: string
  title: string
  artists: string[]
  album: string | null
  album_artist: string | null
  duration: number | null
  track_no: number | null
  track_total: number | null
  disc_no: number | null
  year: number | null
  genre: string | null
  composer: string | null
  isrc: string | null
  cover_url: string | null
  lyrics: string | null
  has_lyrics?: boolean
  score: number
  field_origin?: Record<string, string>
  explain?: Record<string, unknown>
}

export type FieldValue = { value: string | null; origin: string; confidence: number | null }

export type TrackDetail = {
  id: number
  library_id: number
  rel_path: string
  name: string
  format: string | null
  duration: number | null
  bitrate: number | null
  sample_rate: number | null
  channels: number | null
  size: number | null
  status: string
  confidence: number | null
  audio_hash: string | null
  audio_hash_bytes: number | null
  match_by: string | null
  updated_at: string | null
  tags: Record<string, FieldValue>
  suggest: {
    top_score: number
    bucket: 'auto' | 'review' | 'not_found'
    fields: Record<string, FieldValue>
  }
  scrape_job_id: number | null
  scraped_at: string | null
  memory: MemoryHint | null
  candidates: CandidateRow[]
  logs: {
    id: number
    mode: string
    ok: boolean
    created_at: string | null
    before: Record<string, unknown>
    after: Record<string, unknown>
  }[]
  library: { id: number | null; writable: boolean; can_move: boolean; kind: string | null }
  quota: { used: number; limit: number; remaining: number; date: string }
  thresholds: { auto: number; review: number }
}

export type CredentialField = {
  name: string
  label: string
  secret?: boolean
  placeholder?: string
  help?: string
}

export type SourceInfo = {
  name: string
  label: string
  capabilities: string[]
  enabled: boolean
  priority: number
  rate_limit: number
  has_credentials: boolean
  credential_fields: CredentialField[]
  credential_names: string[]
}

export type PriorityMatrix = {
  sources: string[]
  fields: Record<string, Record<'zh' | 'other', string[]>>
}

export type PriorityPayload = {
  matrix: PriorityMatrix
  custom: boolean
}

/** 音乐库分类浏览的一个分组（歌手或专辑）。 */
export type FacetGroup = {
  name: string
  count: number
  tagged: number
}

export type FacetResult = {
  by: 'artist' | 'album'
  total: number
  groups: FacetGroup[]
}

export type ClassifyItem = {
  track_id: number
  from: string
  to: string | null
  artist: string | null
  album: string | null
  basis: string
  action: 'move' | 'skip'
  reason?: string | null
  /** 命名规则的兜底说明（如「无曲名标签，沿用原文件名」） */
  name_note?: string
}

export type ClassifyPlan = {
  items: ClassifyItem[]
  total: number
  to_move: number
  skipped: number
  conflicts: number
}

export type LogGroup = {
  track_id: number
  rel_path: string | null
  date: string
  total: number
  succeeded: number
  failed: number
  last_id: number
  last_mode: string
  last_at: string | null
}

export type BackupInfo = {
  db: string
  db_bytes: number
  secret_key: string
  has_secret: boolean
  hint: string
}

export type LimitItem = {
  name: string
  label: string
  unit: string
  description: string
  default: number
  value: number
}

export type EffectiveConfig = {
  match: Record<string, number | string | boolean>
  write: Record<string, number | string | boolean>
  sources: SourceInfo[]
}

export type ApplyResult = {
  ok: boolean
  mode: string
  log_id: number | null
  error_code: string | null
  error_msg: string | null
  changed: Record<string, { before: string | null; after: string | null }>
  cover_changed: boolean
  bytes_uploaded: number
  elapsed: number
  verify: Record<string, unknown>
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  })
  if (!resp.ok) {
    let message = `${resp.status} ${resp.statusText}`
    try {
      const body = await resp.json()
      message = body?.detail?.message ?? body?.detail ?? message
    } catch {
      /* 非 JSON 错误体，保留状态码 */
    }
    throw new Error(message)
  }
  if (resp.status === 204) return undefined as T
  return resp.json() as Promise<T>
}

const post = <T,>(path: string, body?: unknown) =>
  req<T>(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) })

export const api = {
  libraries: () => req<Library[]>('/api/libraries'),  createLibrary: (payload: Record<string, unknown>) => post<Library>('/api/libraries', payload),
  deleteLibrary: (id: number) => req<void>(`/api/libraries/${id}`, { method: 'DELETE' }),
  testLibrary: (id: number, probeWrite = false) =>
    post<{ id: number; capabilities: string[]; writable: boolean; notes: string[] }>(
      `/api/libraries/${id}/test?probe_write=${probeWrite}`,
    ),
  tree: (id: number, depth = 3) => req<TreeNode>(`/api/libraries/${id}/tree?depth=${depth}`),
  scan: (id: number, force = false) => post<{ job_id: number; status: string }>(`/api/libraries/${id}/scan?force=${force}`),
  tracks: (params: Record<string, string | number | undefined>) => {
    const qs = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== '') qs.set(k, String(v))
    })
    return req<TrackPage>(`/api/tracks?${qs.toString()}`)
  },
  track: (id: number) => req<TrackDetail>(`/api/tracks/${id}`),
  fields: () => req<{ fields: { name: string; label: string }[] }>('/api/tracks/fields'),
  /** 单曲刮削。已复用档案时后端默认返回 skipped（不重复打音源），force 才强制重刮。 */
  scrape: (id: number, refresh = false, sources?: string[], force = false) =>
    post<{ job_id: number | null; status: string; skipped?: boolean; message?: string; memory?: MemoryHint }>(
      `/api/tracks/${id}/scrape?refresh=${refresh}&force=${force}${sources?.length ? `&sources=${sources.join(',')}` : ''}`,
    ),
  batchScrape: (payload: Record<string, unknown>) => post<{ job_id: number; status: string }>('/api/tracks/batch-scrape', payload),
  refreshTags: (id: number) => post<{ ok: boolean; message?: string; tags: Record<string, string> }>(`/api/tracks/${id}/refresh-tags`),
  preview: (id: number, payload: Record<string, unknown>) => post<ApplyResult>(`/api/tracks/${id}/apply`, { ...payload, mode: 'preview' }),
  apply: (id: number, payload: Record<string, unknown>) => post<{ job_id: number; status: string }>(`/api/tracks/${id}/apply`, { ...payload, mode: 'write' }),
  /** 音乐信息里改文件名：真实移动文件并同步索引，同步返回结果（非后台任务）。 */
  renameTrack: (id: number, filename: string, moveLyrics = true) =>
    post<{ ok: boolean; changed: boolean; rel_path: string; name: string; note?: string; message: string }>(
      `/api/tracks/${id}/rename`, { filename, move_lyrics: moveLyrics },
    ),
  rollback: (id: number, logId: number) => post<{ job_id: number }>(`/api/tracks/${id}/rollback`, { log_id: logId }),
  batchApply: (payload: Record<string, unknown>) => post<{ job_id: number | null; count: number; message?: string }>('/api/tracks/batch-apply', payload),
  /** 刮削档案总览：多少首之前刮削过、按归属库分布、本库已复用多少首。 */
  memory: (libraryId?: number) =>
    req<MemoryStats>(`/api/tracks/memory${libraryId ? `?library_id=${libraryId}` : ''}`),
  /** 把本库已有的刮削成果存入档案（升级后第一次扫描会自动做）。 */
  backfillMemory: (libraryId: number) =>
    post<{ archived: number; tracks: number; message: string }>('/api/tracks/memory/backfill', { library_id: libraryId }),
  /** 手动按档案回填一次（扫描结束时会自动做）。 */
  restoreMemory: (libraryId: number) =>
    post<{ restored: number; tracks: number; message: string }>('/api/tracks/memory/restore', { library_id: libraryId }),
  /** 音乐库分类浏览：按歌手或专辑列出分组及各组曲目数。 */
  facets: (params: { library_id: number; by: 'artist' | 'album'; dir?: string; q?: string }) => {
    const qs = new URLSearchParams({ library_id: String(params.library_id), by: params.by })
    if (params.dir) qs.set('dir', params.dir)
    if (params.q) qs.set('q', params.q)
    return req<FacetResult>(`/api/tracks/facets?${qs.toString()}`)
  },
  /** 预览「歌手/专辑」分类计划，不改动文件。 */
  classifyPreview: (payload: Record<string, unknown>) => post<ClassifyPlan>('/api/tracks/classify/preview', payload),
  /** 按确认过的计划排入后台分类任务。 */
  classify: (payload: Record<string, unknown>) => post<{ job_id: number | null; count: number; message?: string }>('/api/tracks/classify', payload),
  sources: () => req<{ items: SourceInfo[] }>('/api/sources'),
  updateSource: (name: string, payload: Record<string, unknown>) =>
    req<SourceInfo>(`/api/sources/${name}`, { method: 'PUT', body: JSON.stringify(payload) }),
  testSource: (name: string) => post<{ ok: boolean; message: string; sample?: unknown }>(`/api/sources/${name}/test`),
  priority: () => req<PriorityPayload>('/api/sources/priority'),
  savePriority: (fields: PriorityMatrix['fields']) =>
    req<PriorityPayload>('/api/sources/priority', { method: 'PUT', body: JSON.stringify({ fields }) }),
  resetPriority: () => req<PriorityPayload>('/api/sources/priority', { method: 'DELETE' }),
  job: (id: number) => req<Job>(`/api/jobs/${id}`),
  jobs: (active = false) => req<Job[]>(`/api/jobs?active=${active}`),
  /** 当前在跑的任务 + 最近结束的一个；刷新页面靠它把进度条找回来。 */
  currentJobs: () => req<CurrentJobs>('/api/jobs/current'),
  jobItems: (id: number, status?: string) =>
    req<JobItem[]>(`/api/jobs/${id}/items${status ? `?status=${status}` : ''}`),
  pauseJob: (id: number) => post<Job>(`/api/jobs/${id}/pause`),
  resumeJob: (id: number) => post<Job>(`/api/jobs/${id}/resume`),
  cancelJob: (id: number) => post<Job>(`/api/jobs/${id}/cancel`),
  retryJob: (id: number, onlyFailed = true) =>
    post<Job>(`/api/jobs/${id}/retry?only_failed=${onlyFailed}`),
  stats: () => req<Stats>('/api/stats'),
  logs: (days = 30) => req<{ groups: LogGroup[]; total: number }>(`/api/logs?days=${days}`),
  log: (id: number) => req<{ id: number; rel_path: string | null; ok: boolean; before: Record<string, unknown>; after: Record<string, unknown> }>(`/api/logs/${id}`),
  backupInfo: () => req<BackupInfo>('/api/backup/info'),
  effectiveConfig: () => req<EffectiveConfig>('/api/sources/config/effective'),
  limits: () => req<{ items: LimitItem[] }>('/api/settings/limits'),
  saveLimits: (values: Record<string, number>) =>
    req<{ items: LimitItem[] }>('/api/settings/limits', {
      method: 'PUT',
      body: JSON.stringify({ values }),
    }),
  /** 文件里当前内嵌的封面。bust 用来在写入后绕过浏览器缓存。 */
  coverUrl: (id: number, bust?: number | string) => `/api/tracks/${id}/cover${bust ? `?v=${bust}` : ''}`,
  /** 流式播放地址，支持 Range 拖动进度。 */
  streamUrl: (id: number) => `/api/tracks/${id}/stream`,
  /** 播放器歌词：内嵌标签 → 同目录 .lrc → 刮削候选。 */
  lyrics: (id: number) =>
    req<{ lyrics: string | null; source: 'file' | 'sidecar' | 'candidate' | 'none'; source_name?: string }>(
      `/api/tracks/${id}/lyrics`,
    ),
  /** 上传一张本地图片作为封面，返回令牌，写回时随 apply 提交 cover_upload。 */
  uploadCover: async (id: number, file: File): Promise<{ token: string; mime: string; url: string }> => {
    const body = new FormData()
    body.append('file', file)
    // 不要设 Content-Type，交给浏览器带 boundary
    const resp = await fetch(`/api/tracks/${id}/cover`, { method: 'POST', body })
    if (!resp.ok) {
      let message = `${resp.status} ${resp.statusText}`
      try {
        const data = await resp.json()
        message = data?.detail?.message ?? data?.detail ?? message
      } catch {
        /* 非 JSON 错误体 */
      }
      throw new Error(message)
    }
    return resp.json()
  },
}

/** 用 EventSource 订阅任务进度：比轮询省事，断线浏览器会自己重连。 */
export function watchJob(jobId: number, onUpdate: (job: Job) => void, onDone?: (job: Job) => void) {
  const es = new EventSource(`/api/jobs/${jobId}/events`)
  es.onmessage = (ev) => {
    const job = JSON.parse(ev.data) as Job
    onUpdate(job)
    if (['success', 'failed', 'cancelled'].includes(job.status)) {
      es.close()
      onDone?.(job)
    }
  }
  es.onerror = () => es.close()
  return () => es.close()
}

export function fmtSize(bytes: number | null | undefined): string {
  if (!bytes) return '—'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let value = bytes
  let i = 0
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024
    i++
  }
  return `${value.toFixed(value >= 100 || i === 0 ? 0 : 1)} ${units[i]}`
}

export function fmtDuration(seconds: number | null | undefined): string {
  if (!seconds) return '—'
  const total = Math.round(seconds)
  const m = Math.floor(total / 60)
  const s = total % 60
  return `${m}:${String(s).padStart(2, '0')}`
}

export function fmtPct(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return `${Math.round(value * 100)}%`
}
