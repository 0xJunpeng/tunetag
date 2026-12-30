import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  api,
  fmtDuration,
  fmtPct,
  fmtSize,
  watchJob,
  type Job,
  type Library,
  type SourceInfo,
  type Track,
} from './api'
import { TrackDetail } from './TrackDetail'
import { ClassifyDialog } from './Classify'
import { Player, parseTrackTitle } from './Player'
import { useTheme } from './theme'
import {
  ACTIVE_STATUS,
  AddLibrary,
  CurrentJob,
  History,
  JobBanner,
  Overview,
  SourceSettings,
  STATUS,
  TreeView,
  filterTree,
  LIB_KIND_LABEL,
} from './Panels'

type View = 'lib' | 'src' | 'scr'
type LibFilter = 'all' | 'lossless' | 'applied' | 'review' | 'missing'
type ScrBucket = 'review' | 'auto' | 'not_found' | 'failed'

const LOSSLESS = new Set(['FLAC', 'WAV', 'ALAC', 'APE', 'AIFF', 'AIF'])
const VIEW_TITLE: Record<View, string> = { lib: '音乐库', src: '音乐源', scr: '刮削中心' }

function fmtDate(value: string | null): string {
  if (!value) return '尚未扫描'
  const text = value.includes('T') ? value : value.replace(' ', 'T')
  const t = new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(text) ? text : `${text}Z`)
  if (Number.isNaN(t.getTime())) return '尚未扫描'
  const diff = Date.now() - t.getTime()
  if (diff < 60_000) return '刚刚'
  if (diff < 3600_000) return `${Math.floor(diff / 60_000)} 分钟前`
  if (diff < 86400_000) return `${Math.floor(diff / 3600_000)} 小时前`
  return `${Math.floor(diff / 86400_000)} 天前`
}

export default function App() {
  const qc = useQueryClient()
  const initial = new URLSearchParams(window.location.search)
  const [view, setView] = useState<View>(() => {
    const v = initial.get('view')
    return v === 'src' || v === 'scr' ? v : 'lib'
  })
  const [libraryId, setLibraryId] = useState<number | null>(() => {
    const lib = initial.get('lib')
    return lib ? Number(lib) : null
  })
  const [selectedDir, setSelectedDir] = useState(() => initial.get('dir') ?? '')
  const [dirFilter, setDirFilter] = useState('')
  const [dirOpen, setDirOpen] = useState(false)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(50)
  const [bucket, setBucket] = useState('')
  const [libFilter, setLibFilter] = useState<LibFilter>('all')
  const [scrBucket, setScrBucket] = useState<ScrBucket>('review')
  const [globalQ, setGlobalQ] = useState('')
  const [selectedTrack, setSelectedTrack] = useState<number | null>(null)
  // 音乐库分类浏览：按歌手 / 按专辑分组，选中分组后只列该组曲目
  const [facetBy, setFacetBy] = useState<'' | 'artist' | 'album'>('')
  const [facetValue, setFacetValue] = useState('')
  const [facetFilter, setFacetFilter] = useState('')
  const [facetAll, setFacetAll] = useState(false)
  // 刮削档案筛选：'' 全部 / 'new' 仅待刮削 / 'hit' 已复用历史成果
  const [memoryFilter, setMemoryFilter] = useState<'' | 'new' | 'hit'>('')

  // 播放队列
  const [queue, setQueue] = useState<Track[]>([])
  const [queueIndex, setQueueIndex] = useState<number | null>(null)

  const [job, setJob] = useState<Job | null>(null)
  const [showCurrentJob, setShowCurrentJob] = useState(false)
  const dismissedJob = useRef<number | null>(null)
  const [showSettings, setShowSettings] = useState(false)
  const [showOverview, setShowOverview] = useState(false)
  const [showHistory, setShowHistory] = useState(false)
  const [showAddLibrary, setShowAddLibrary] = useState(false)
  const [showClassify, setShowClassify] = useState(false)
  const [confirmDeleteLib, setConfirmDeleteLib] = useState<Library | null>(null)
  const [scrapeSource, setScrapeSource] = useState('')
  const [writeScope, setWriteScope] = useState<'all' | 'auto'>('all')
  const [batchSideLrc, setBatchSideLrc] = useState(false)
  const [batchSideCover, setBatchSideCover] = useState(false)
  const [theme, toggleTheme] = useTheme()

  const dirPickerRef = useRef<HTMLDivElement | null>(null)
  const wrapRef = useRef<HTMLDivElement | null>(null)
  // 三个视图各自记住滚动位置，切视图互不干扰
  const scrollPos = useRef<Record<View, number>>({ lib: 0, src: 0, scr: 0 })
  const switchView = (v: View) => {
    if (v === view) return
    if (wrapRef.current) scrollPos.current[view] = wrapRef.current.scrollTop
    setView(v)
  }
  useLayoutEffect(() => {
    if (wrapRef.current) wrapRef.current.scrollTop = scrollPos.current[view]
  }, [view])
  useEffect(() => {
    if (selectedTrack === null) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setSelectedTrack(null) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [selectedTrack])
  useEffect(() => {
    if (!dirOpen) return
    const onDown = (e: MouseEvent) => {
      if (dirPickerRef.current && !dirPickerRef.current.contains(e.target as Node)) setDirOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [dirOpen])

  const currentJobs = useQuery({ queryKey: ['current-jobs'], queryFn: api.currentJobs, refetchInterval: 5000 })
  const activeJobs = currentJobs.data?.active ?? []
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
    const qs = new URLSearchParams()
    if (libraryId !== null) qs.set('lib', String(libraryId))
    if (selectedDir) qs.set('dir', selectedDir)
    if (view !== 'lib') qs.set('view', view)
    window.history.replaceState(null, '', qs.toString() ? `?${qs.toString()}` : window.location.pathname)
  }, [libraryId, selectedDir, view])

  const lib: Library | undefined = useMemo(() => libs.find((l) => l.id === libraryId), [libs, libraryId])

  const tree = useQuery({
    queryKey: ['tree', libraryId],
    queryFn: () => api.tree(libraryId!),
    enabled: libraryId !== null,
    refetchInterval: liveRefresh ? 2000 : false,
  })
  const filteredTree = useMemo(
    () => (tree.data ? filterTree(tree.data, dirFilter.trim().toLowerCase()) : null),
    [tree.data, dirFilter],
  )

  // 换库 / 换目录时清掉分类选中值，避免停在已不存在的分组上
  useEffect(() => { setFacetValue('') }, [libraryId, selectedDir])

  const facets = useQuery({
    queryKey: ['facets', libraryId, facetBy, selectedDir, globalQ],
    queryFn: () =>
      api.facets({
        library_id: libraryId!,
        by: facetBy as 'artist' | 'album',
        dir: selectedDir || undefined,
        q: globalQ || undefined,
      }),
    enabled: view === 'lib' && libraryId !== null && facetBy !== '',
    refetchInterval: liveRefresh ? 2000 : false,
  })
  // 刮削档案总览：本库有多少首之前刮削过、已经复用了多少首
  const memoryStats = useQuery({
    queryKey: ['memory', libraryId],
    queryFn: () => api.memory(libraryId ?? undefined),
    refetchInterval: liveRefresh ? 4000 : false,
  })
  const restoredHere = memoryStats.data?.restored_by_library?.[String(libraryId)] ?? 0
  const archiveHint = memoryStats.data?.hint

  const facetGroups = useMemo(() => {
    const all = facets.data?.groups ?? []
    const kw = facetFilter.trim().toLowerCase()
    return kw ? all.filter((g) => g.name.toLowerCase().includes(kw)) : all
  }, [facets.data, facetFilter])

  // 筛选条件一变就回到第 1 页
  useEffect(() => { setPage(1) }, [libraryId, selectedDir, bucket, libFilter, globalQ, pageSize, facetBy, facetValue, memoryFilter])

  const tracks = useQuery({
    queryKey: ['tracks', libraryId, selectedDir, bucket, libFilter, globalQ, page, pageSize, facetBy, facetValue, memoryFilter],
    queryFn: () =>
      api.tracks({
        library_id: libraryId!,
        dir: selectedDir || undefined,
        bucket: bucket || undefined,
        status: libFilter === 'applied' ? 'applied' : undefined,
        lossless: libFilter === 'lossless' ? 1 : undefined,
        q: globalQ || undefined,
        artist: facetBy === 'artist' ? facetValue || undefined : undefined,
        album: facetBy === 'album' ? facetValue || undefined : undefined,
        memory: memoryFilter || undefined,
        page,
        page_size: pageSize,
      }),
    enabled: view === 'lib' && libraryId !== null,
    refetchInterval: liveRefresh ? 2000 : false,
  })

  // 总数变少时把页码拉回有效范围
  useEffect(() => {
    if (!tracks.data) return
    const last = Math.max(1, Math.ceil(tracks.data.total / pageSize))
    if (page > last) setPage(last)
  }, [tracks.data?.total, pageSize, page])

  const scrapeQueue = useQuery({
    queryKey: ['scrape-queue', libraryId, scrBucket, globalQ],
    queryFn: () =>
      api.tracks({
        library_id: libraryId!,
        bucket: scrBucket === 'failed' ? undefined : scrBucket,
        status: scrBucket === 'failed' ? 'failed' : undefined,
        q: globalQ || undefined,
        page_size: 200,
      }),
    enabled: view === 'scr' && libraryId !== null,
    refetchInterval: liveRefresh ? 2000 : false,
  })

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

  useEffect(() => {
    if (!job || ['success', 'failed', 'cancelled'].includes(job.status)) return
    const stop = watchJob(job.id, setJob, () => {
      qc.invalidateQueries({ queryKey: ['tree'] })
      qc.invalidateQueries({ queryKey: ['tracks'] })
      qc.invalidateQueries({ queryKey: ['scrape-queue'] })
      qc.invalidateQueries({ queryKey: ['libraries'] })
      qc.invalidateQueries({ queryKey: ['stats'] })
      qc.invalidateQueries({ queryKey: ['track'] })
      qc.invalidateQueries({ queryKey: ['memory'] })
    })
    return stop
  }, [job?.id, job?.status])

  const scan = useMutation({
    mutationFn: (id: number) => api.scan(id, false),
    onSuccess: (data) => startJob(data.job_id),
    onError: (e: Error) => window.alert(e.message),
  })
  const testLib = useMutation({
    mutationFn: (id: number) => api.testLibrary(id),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ['libraries'] })
      window.alert(`已连接 · ${res.capabilities.join(' / ')}${res.notes.length ? `\n${res.notes.join('\n')}` : ''}`)
    },
    onError: (e: Error) => window.alert(`连接失败：${e.message}`),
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
  const backfillMemory = useMutation({
    mutationFn: () => api.backfillMemory(libraryId!),
    onSuccess: (r) => {
      qc.invalidateQueries({ queryKey: ['memory'] })
      window.alert(r.message)
    },
    onError: (e: Error) => window.alert(`归档失败：${e.message}`),
  })
  const restoreMemory = useMutation({
    mutationFn: () => api.restoreMemory(libraryId!),
    onSuccess: (r) => {
      qc.invalidateQueries({ queryKey: ['tracks'] })
      qc.invalidateQueries({ queryKey: ['memory'] })
      qc.invalidateQueries({ queryKey: ['track'] })
      qc.invalidateQueries({ queryKey: ['stats'] })
      window.alert(r.message)
    },
    onError: (e: Error) => window.alert(`回填失败：${e.message}`),
  })
  const batchScrape = useMutation({
    mutationFn: () =>
      api.batchScrape({
        library_id: libraryId,
        dir: selectedDir || undefined,
        limit: 300,
        sources: scrapeSource ? [scrapeSource] : [],
      }),
    onSuccess: (data) => { if (data.job_id) startJob(data.job_id); else window.alert('没有符合条件的曲目') },
    onError: (e: Error) => window.alert(e.message),
  })
  const batchApply = useMutation({
    mutationFn: () =>
      api.batchApply({
        library_id: libraryId,
        dir: selectedDir || undefined,
        min_confidence:
          writeScope === 'all'
            ? (stats.data?.scrape?.thresholds.review ?? 0.6)
            : (stats.data?.scrape?.thresholds.auto ?? 0.86),
        skip_applied: true,
        write_lrc: batchSideLrc,
        write_folder_cover: batchSideCover,
      }),
    onSuccess: (res) => { if (res.job_id) startJob(res.job_id); else window.alert(res.message ?? '没有达到阈值的曲目') },
    onError: (e: Error) => window.alert(e.message),
  })

  // ---------- 播放 ----------
  const playFrom = (list: Track[], index: number) => {
    if (!list.length) return
    setQueue(list)
    setQueueIndex(Math.max(0, Math.min(list.length - 1, index)))
  }
  const playTrackById = (id: number) => {
    const list = tracks.data?.items ?? scrapeQueue.data?.items ?? []
    const i = list.findIndex((t) => t.id === id)
    if (i >= 0) {
      playFrom(list, i)
      return
    }
    const placeholder: Track = {
      id, library_id: libraryId ?? 0, rel_path: `#${id}`, name: `#${id}`,
      format: null, duration: null, bitrate: null, sample_rate: null, channels: null,
      size: null, status: 'new', confidence: null, audio_hash: null,
      audio_hash_bytes: null, match_by: null,
    }
    playFrom([placeholder], 0)
  }
  const currentTrack = queueIndex !== null ? queue[queueIndex] ?? null : null

  /** 「下一首播放」：插在当前曲目后面，不打断正在播的歌。 */
  const playNextTrackById = (id: number) => {
    if (currentTrack?.id === id) return
    const list = tracks.data?.items ?? scrapeQueue.data?.items ?? []
    const item = list.find((t) => t.id === id)
    if (!item) return
    if (queueIndex === null || !queue.length) {
      playFrom([item], 0)
      return
    }
    const without = queue.filter((t) => t.id !== id)
    const cur = without.findIndex((t) => t.id === currentTrack?.id)
    const insertAt = cur >= 0 ? cur + 1 : Math.min(queueIndex + 1, without.length)
    const next = [...without]
    next.splice(insertAt, 0, item)
    setQueue(next)
    setQueueIndex(cur >= 0 ? cur : Math.min(queueIndex, next.length - 1))
  }
  const removeFromQueue = (index: number) => {
    if (index < 0 || index >= queue.length) return
    const next = queue.filter((_, i) => i !== index)
    setQueue(next)
    setQueueIndex((cur) => {
      if (cur === null || !next.length) return null
      if (index === cur) return Math.min(cur, next.length - 1)
      return index < cur ? cur - 1 : cur
    })
  }

  const items = tracks.data?.items ?? []
  const totalPages = Math.max(1, Math.ceil((tracks.data?.total ?? 0) / pageSize))
  const pageNumbers = useMemo(() => {
    const span = 7
    if (totalPages <= span) return Array.from({ length: totalPages }, (_, i) => i + 1)
    const start = Math.max(1, Math.min(page - 3, totalPages - span + 1))
    return Array.from({ length: span }, (_, i) => start + i)
  }, [page, totalPages])
  const scrape = stats.data?.scrape
  const running = liveRefresh

  // ---------- 刊头 ----------
  const mast = (
    <header className="mast">
      <span className="logo">声库<em>·</em>志</span>
      <nav>
        {(['lib', 'src', 'scr'] as View[]).map((v) => (
          <button key={v} className={view === v ? 'on' : ''} onClick={() => switchView(v)}>
            {VIEW_TITLE[v]}
          </button>
        ))}
      </nav>
      <div className="mast-tools">
        <input
          className="global-search"
          placeholder="搜索文件名、艺人、目录…"
          value={globalQ}
          onChange={(e) => setGlobalQ(e.target.value)}
        />
        <button className="ghost" onClick={() => setShowSettings(true)}>音源设置</button>
        <button className="ghost" onClick={() => setShowOverview(true)}>总览</button>
        <button className="ghost" onClick={() => setShowHistory(true)}>历史</button>
        <button
          className={`ghost task-entry ${activeJobs.length ? 'busy' : ''}`}
          onClick={() => { currentJobs.refetch(); setShowCurrentJob(true) }}
          title="查看当前正在运行的任务，或找回刷新前的进度"
        >
          {activeJobs.length > 0 && <span className="task-pulse" />}
          当前任务{activeJobs.length ? ` · ${activeJobs.length}` : ''}
        </button>
        <button
          className="ghost theme-toggle"
          onClick={toggleTheme}
          title={theme === 'dark' ? '切换到纸白' : '切换到深褐纸面'}
        >
          <span className="tt-ico">{theme === 'dark' ? '☀' : '☾'}</span>
          {theme === 'dark' ? '纸白' : '暗纸'}
        </button>
      </div>
    </header>
  )

  if (!libraries.isLoading && libs.length === 0) {
    return (
      <div className="app">
        {mast}
        <div className="view-wrap">
          <div className="view" style={{ maxWidth: 620, paddingTop: 48 }}>
            <p className="hint" style={{ letterSpacing: '.2em', color: 'var(--accent)', fontSize: 12 }}>开始 · 第一处音乐源</p>
            <h3 style={{ fontSize: 32, margin: '6px 0 10px' }}>把音乐库放进来</h3>
            <p className="hint" style={{ marginBottom: 20 }}>
              添加本地目录、WebDAV 或 AList，扫描后即可逐首试听、逐字段挑选最准的元数据。只改标签，不动音频。
            </p>
            <AddLibrary onDone={() => libraries.refetch()} />
          </div>
        </div>
      </div>
    )
  }

  // ---------- 音乐库 ----------
  const libView = (
    <div className="view" id="v-lib">
      <div className="hero">
        <HeroCover id={currentTrack?.id ?? null} />
        <div className="meta">
          <div className="tag">本期主打 · {selectedDir ? '当前目录' : '刚入库'}</div>
          <div className="title">{selectedDir ? (selectedDir.split('/').pop() || '/') : (lib?.name || '声库')}</div>
          <div className="artist">
            {lib ? LIB_KIND_LABEL[lib.kind as keyof typeof LIB_KIND_LABEL] ?? lib.kind : '音乐库'}
            {' · '}{tracks.data?.total ?? 0} 首
            {fmtSize(stats.data?.size_bytes) !== '—' ? ` · ${fmtSize(stats.data?.size_bytes)}` : ''}
            {lib?.last_scan_at ? ` · 上次扫描 ${fmtDate(lib.last_scan_at)}` : ''}
          </div>
          <div className="hero-actions">
            <button className="play" disabled={!items.length} onClick={() => playFrom(items, 0)}>▶ 从头播放</button>
            <button className="ghost" disabled={!lib || !!running} onClick={() => lib && scan.mutate(lib.id)}>
              {running ? '运行中…' : '扫描资料库'}
            </button>
            <button className="ghost" disabled={!lib || !!running} onClick={() => batchScrape.mutate()}>
              刮削当前目录
            </button>
            <button
              className="ghost"
              disabled={!lib || !!running || !lib.capabilities.includes('move')}
              title={lib && !lib.capabilities.includes('move') ? '该库不支持移动文件，请先测试写权限' : '把网盘 / 本地文件真实移动到 歌手/专辑 目录'}
              onClick={() => setShowClassify(true)}
            >
              自动分类（移动文件）
            </button>
          </div>
        </div>
      </div>

      <div className="filters">
        {([
          ['all', `全部 ${tracks.data?.total ?? 0}`],
          ['lossless', '无损'],
          ['applied', '已应用'],
          ['review', '待确认'],
          ['missing', '未找到'],
        ] as [LibFilter, string][]).map(([k, label]) => (
          <button key={k} className={`filter-tab ${libFilter === k ? 'on' : ''}`} onClick={() => setLibFilter(k)}>
            {label}
          </button>
        ))}
        <div className="filter-right">
          <div className="dir-picker" ref={dirPickerRef}>
            <button className="dir-picker-btn" onClick={() => setDirOpen((v) => !v)} title="选择目录">
              {selectedDir ? `目录：${selectedDir.split('/').pop()}` : '目录：全部'} ▾
            </button>
            {dirOpen && (
              <div className="dir-dropdown">
                <input
                  className="tree-search"
                  placeholder="搜索目录名…"
                  value={dirFilter}
                  onChange={(e) => setDirFilter(e.target.value)}
                />
                <div className="tree-row" onClick={() => { setSelectedDir(''); setDirOpen(false); setSelectedTrack(null) }}>
                  <span className="caret">·</span><span className="name">全部目录</span>
                  <span className="count">{lib?.track_count ?? 0}</span>
                </div>
                {filteredTree ? (
                  <TreeView
                    node={filteredTree}
                    depth={0}
                    selected={selectedDir}
                    forceOpen={!!dirFilter.trim()}
                    onSelect={(rel) => { setSelectedDir(rel); setDirOpen(false); setSelectedTrack(null) }}
                  />
                ) : (
                  <div className="tree-empty">{tree.isLoading ? '加载中…' : '没有匹配的目录'}</div>
                )}
              </div>
            )}
          </div>
          <select className="bucket" value={bucket} onChange={(e) => setBucket(e.target.value)} title="按匹配结果筛选">
            <option value="">全部状态</option>
            <option value="auto">可自动（≥{fmtPct(scrape?.thresholds.auto ?? 0.86)}）</option>
            <option value="review">待确认</option>
            <option value="not_found">未找到</option>
          </select>
        </div>
      </div>

      <div className="facet-bar">
        <span className="facet-label">分类浏览</span>
        <div className="facet-modes">
          {([['', '不分组'], ['artist', '按歌手'], ['album', '按专辑']] as ['' | 'artist' | 'album', string][]).map(([k, label]) => (
            <button
              key={k || 'none'}
              className={facetBy === k ? 'on' : ''}
              onClick={() => { setFacetBy(k); setFacetValue(''); setFacetFilter(''); setFacetAll(false) }}
            >
              {label}
            </button>
          ))}
        </div>
        {facetBy && (
          <>
            <input
              className="facet-search"
              placeholder={`筛选${facetBy === 'artist' ? '歌手' : '专辑'}…`}
              value={facetFilter}
              onChange={(e) => { setFacetFilter(e.target.value); setFacetAll(false) }}
            />
            <span className="facet-count">{facets.data?.groups.length ?? 0} 组</span>
          </>
        )}
      </div>
      {facetBy && (
        <div className="facet-chips">
          {facetGroups.slice(0, facetAll ? undefined : 30).map((g) => (
            <button
              key={g.name}
              className={`facet-chip ${facetValue === g.name ? 'on' : ''}`}
              title={g.tagged ? `${g.tagged} 首来自文件标签，其余按目录推断` : '全部按目录推断'}
              onClick={() => setFacetValue((v) => (v === g.name ? '' : g.name))}
            >
              {g.name}<em>{g.count}</em>
              {g.tagged === 0 && <i className="guess" title="按目录结构推断">·</i>}
            </button>
          ))}
          {!facetGroups.length && <span className="facet-empty">{facets.isLoading ? '正在统计分组…' : '没有匹配的分组'}</span>}
          {facetGroups.length > 30 && !facetAll && (
            <button className="facet-more link" onClick={() => setFacetAll(true)}>显示全部 {facetGroups.length} 组</button>
          )}
          {facetValue && (
            <button className="facet-clear" onClick={() => setFacetValue('')}>
              ✕ 清除「{facetValue}」
            </button>
          )}
        </div>
      )}
      {facetBy && facetValue && (
        <div className="facet-active">
          正在按{facetBy === 'artist' ? '歌手' : '专辑'}浏览 <b>{facetValue}</b> · {tracks.data?.total ?? 0} 首
          <button className="link" onClick={() => setFacetValue('')}>查看全部</button>
        </div>
      )}

      {(!!memoryStats.data?.total || restoredHere > 0 || (stats.data?.scrape?.scraped ?? 0) > 0) && (
        <div className="memory-bar">
          <span className="memory-mark" title="刮削档案">♻</span>
          <div className="memory-text">
            <b>刮削档案</b>
            {restoredHere > 0 ? (
              <>本库已有 <b>{restoredHere}</b> 首复用历史刮削成果（标签与候选已回填），批量刮削会自动跳过它们</>
            ) : !memoryStats.data?.total && (stats.data?.scrape?.scraped ?? 0) > 0 ? (
              <>本库已有 <b>{stats.data?.scrape?.scraped}</b> 首刮削成果尚未存入档案，归档后重新添加网盘也不用重刮</>
            ) : archiveHint?.count ? (
              <>这个网盘之前刮削过 <b>{archiveHint.count}</b> 首，扫描后会自动复用，无需重新刮削</>
            ) : (
              <>已有 <b>{memoryStats.data?.total}</b> 首曲目留有历史刮削成果，重新添加网盘也不会丢</>
            )}
            <small>全站档案 {memoryStats.data?.total ?? 0} 首 · 已复用 {memoryStats.data?.restored ?? 0} 首</small>
            {(archiveHint?.count ?? 0) === 0 && (stats.data?.scrape?.scraped ?? 0) > 0 && (
              <button className="link" disabled={backfillMemory.isPending} onClick={() => backfillMemory.mutate()}>
                {backfillMemory.isPending ? '归档中…' : `归档现有 ${stats.data?.scrape?.scraped} 首刮削成果`}
              </button>
            )}
            {(archiveHint?.count ?? 0) > 0 && restoredHere === 0 && !!lib?.track_count && (
              <button className="link" disabled={restoreMemory.isPending} onClick={() => restoreMemory.mutate()}>
                {restoreMemory.isPending ? '回填中…' : '立即从档案回填'}
              </button>
            )}
          </div>
          <div className="memory-switch">
            <button className={memoryFilter === '' ? 'on' : ''} onClick={() => setMemoryFilter('')}>全部</button>
            <button className={memoryFilter === 'new' ? 'on' : ''} onClick={() => setMemoryFilter('new')}>仅待刮削</button>
            <button className={memoryFilter === 'hit' ? 'on' : ''} onClick={() => setMemoryFilter('hit')}>♻ 已刮削</button>
          </div>
        </div>
      )}

      {lib && !lib.writable && (
        <div className="readonly-tip">
          这个库是只读的：可以扫描、刮削和试听，但写回/回滚按钮不会开放。要真写标签，请添加本地目录库，或在网盘侧开通 WebDAV 写权限后重新探测。
        </div>
      )}
      {job && <JobBanner job={job} onChange={setJob} onClose={() => { dismissedJob.current = job.id; setJob(null) }} />}
      {liveRefresh && (
        <div className="live-tip"><span className="live-dot" />任务进行中，曲目、目录和统计会陆续出现，不用等扫描结束</div>
      )}

      {items.map((t, i) => {
        const meta = parseTrackTitle(t)
        const isCurrent = currentTrack?.id === t.id
        const statusLabel = STATUS[t.status]?.label ?? t.status
        return (
          <div
            key={t.id}
            className={`track ${isCurrent ? 'playing' : ''}`}
            onClick={() => setSelectedTrack(t.id)}
            title={t.rel_path}
          >
            <span className="no">{String((page - 1) * pageSize + i + 1).padStart(2, '0')}</span>
            <span className="th" aria-hidden="true">♪</span>
            <span className="t1">
              <b>{meta.title}</b>
              <small>{meta.subtitle || t.name}</small>
            </span>
            <span className="src">{lib ? LIB_KIND_LABEL[lib.kind as keyof typeof LIB_KIND_LABEL] ?? lib.kind : ''}</span>
            <span className={`fmt ${LOSSLESS.has((t.format ?? '').toUpperCase()) ? 'loss' : ''}`}>{t.format ?? '—'}</span>
            <span className={`conf ${t.confidence && t.confidence >= (scrape?.thresholds.auto ?? 0.86) ? 'hot' : ''}`}>
              {fmtPct(t.confidence)}
            </span>
            <span className={`st ${t.status === 'applied' ? 'ok' : t.status === 'matched' ? 'warn' : ''}`}>{statusLabel}</span>
            {t.memory_hit && (
              <span
                className="mem-badge"
                title={t.memory_same_library
                  ? `已在该网盘刮削过（${t.memory_from}），历史标签与候选已复用，无需重刮`
                  : `之前在「${t.memory_from}」刮削过，历史标签与候选已复用`}
              >♻ 已刮削</span>
            )}
            <span className="dur">{fmtDuration(t.duration)}</span>
            <button
              className="play-one"
              title="播放这首"
              onClick={(e) => { e.stopPropagation(); playFrom(items, i) }}
            >
              {isCurrent && queueIndex !== null ? '♪' : '▶'}
            </button>
            <button
              className="play-next-one"
              title="下一首播放"
              onClick={(e) => { e.stopPropagation(); playNextTrackById(t.id) }}
            >
              ＋
            </button>
          </div>
        )
      })}
      {!items.length && (
        <div className="empty">
          {tracks.isLoading ? '加载中…' : lib ? '这个目录下还没有曲目，点「扫描资料库」开始' : '请先添加一处音乐源'}
        </div>
      )}
      {!!tracks.data?.total && (
        <div className="pager">
          <span className="pager-info">
            第 {(page - 1) * pageSize + 1}–{Math.min(page * pageSize, tracks.data.total)} 首 / 共 {tracks.data.total} 首
          </span>
          <div className="pager-ctrls">
            <button disabled={page <= 1} onClick={() => setPage(1)}>« 首页</button>
            <button disabled={page <= 1} onClick={() => setPage((p) => Math.max(1, p - 1))}>‹ 上一页</button>
            {pageNumbers.map((n) => (
              <button key={n} className={`pg-no ${n === page ? 'on' : ''}`} onClick={() => setPage(n)}>{n}</button>
            ))}
            <button disabled={page >= totalPages} onClick={() => setPage((p) => Math.min(totalPages, p + 1))}>下一页 ›</button>
            <button disabled={page >= totalPages} onClick={() => setPage(totalPages)}>末页 »</button>
          </div>
          <label className="pager-size">
            每页
            <select value={pageSize} onChange={(e) => setPageSize(Number(e.target.value))}>
              {[50, 100, 200].map((n) => <option key={n} value={n}>{n}</option>)}
            </select>
            首
          </label>
        </div>
      )}
    </div>
  )

  // ---------- 音乐源台账 ----------
  const srcView = (
    <div className="view" id="v-src">
      <div className="ledger-head">
        <div>
          <h3>音乐源</h3>
          <div className="sub">{libs.length} 处来源，一本总账</div>
        </div>
        <button className="add-src" onClick={() => setShowAddLibrary(true)}>＋ 添加音乐源</button>
      </div>
      <div className="ledger-wrap">
        <table className="ledger">
          <thead>
            <tr><th>名称</th><th>类型</th><th>位置</th><th>文件数</th><th>上次扫描</th><th>状态</th><th></th></tr>
          </thead>
          <tbody>
            {libs.map((l) => (
              <tr key={l.id}>
                <td
                  className="name"
                  style={{ cursor: 'pointer', textDecoration: 'underline', textUnderlineOffset: 3 }}
                  onClick={() => { setLibraryId(l.id); setSelectedDir(''); setView('lib') }}
                >{l.name}</td>
                <td>{LIB_KIND_LABEL[l.kind as keyof typeof LIB_KIND_LABEL] ?? l.kind}</td>
                <td className="path" title={l.root}>{l.root}</td>
                <td className="cnt">{l.track_count.toLocaleString()}</td>
                <td className="date">{fmtDate(l.last_scan_at)}</td>
                <td className={l.writable ? 'st-ok' : 'st-warn'}>{l.writable ? '已连接 · 可写' : '已连接 · 只读'}</td>
                <td className="act">
                  <button disabled={!!running} onClick={() => scan.mutate(l.id)}>扫描</button>
                  <button disabled={testLib.isPending} onClick={() => testLib.mutate(l.id)}>测试</button>
                  <button onClick={() => setConfirmDeleteLib(l)}>删除</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="ledger-note">
        删除音乐源只清索引与日志，不会删除源文件；重新添加并扫描即可恢复。
        扫描和写入都走后台任务，可在顶栏「当前任务」随时查看进度。
      </p>
    </div>
  )

  // ---------- 刮削中心 ----------
  const qItems = scrapeQueue.data?.items ?? []
  const counts = [
    { key: 'review' as ScrBucket, n: scrape?.review ?? 0, label: '待匹配', hot: true },
    { key: 'auto' as ScrBucket, n: scrape?.auto ?? 0, label: '已匹配', hot: false },
    { key: 'not_found' as ScrBucket, n: scrape?.not_found ?? 0, label: '未找到', hot: false },
    { key: 'failed' as ScrBucket, n: stats.data?.by_status?.failed ?? 0, label: '失败', hot: false },
  ]
  const scrView = (
    <div className="view" id="v-scr">
      <h3>刮削中心</h3>
      <div className="sub">机器先认，拿不准的交给你</div>
      <div className="counts">
        {counts.map((c) => (
          <div key={c.key} className={`c ${c.hot ? 'hot' : ''} ${scrBucket === c.key ? 'on' : ''}`} onClick={() => setScrBucket(c.key)}>
            <div className="n">{c.n.toLocaleString()}</div>
            <div className="l">{c.label}</div>
          </div>
        ))}
      </div>
      {job && <JobBanner job={job} onChange={setJob} onClose={() => { dismissedJob.current = job.id; setJob(null) }} />}
      {liveRefresh && (
        <div className="live-tip"><span className="live-dot" />任务进行中，队列会陆续更新</div>
      )}
      {qItems.map((t) => {
        const label = STATUS[t.status]?.label ?? t.status
        const warn = scrBucket === 'review' || scrBucket === 'not_found' || scrBucket === 'failed'
        return (
          <div key={t.id} className="qrow" onClick={() => setSelectedTrack(t.id)} title={t.rel_path}>
            <span className="file">{t.rel_path}</span>
            <span className="match">→ {label}</span>
            <span className="conf">{fmtPct(t.confidence)}</span>
            <span className={`st ${warn ? 'warn' : 'ok'}`}>{label}</span>
            <button className="fix" onClick={(e) => { e.stopPropagation(); setSelectedTrack(t.id) }}>
              {warn ? '我来定' : '查看'}
            </button>
          </div>
        )
      })}
      {!qItems.length && <div className="empty">{scrapeQueue.isLoading ? '加载中…' : '这个队列里暂时没有曲目'}</div>}

      <dl className="rules">
        <div>
          <dt>匹配阈值</dt>
          <dd>≥{fmtPct(scrape?.thresholds.auto ?? 0.86)} 自动；{fmtPct(scrape?.thresholds.review ?? 0.6)}~{fmtPct(scrape?.thresholds.auto ?? 0.86)} 人工确认；以下进「未找到」</dd>
        </div>
        <div>
          <dt>音源</dt>
          <dd>{(sourceOptions.data?.items ?? []).filter((s: SourceInfo) => s.enabled).map((s) => s.label).join(' → ') || '暂无启用音源'}</dd>
        </div>
        <div>
          <dt>封面</dt>
          <dd>文件原封面 / 本地上传 / 刮削候选，三选一；写入前快照，出问题一键回滚</dd>
        </div>
        <div>
          <dt>本次范围</dt>
          <dd>{selectedDir || lib?.name || '全部'} · {scrapeSource ? `仅用 ${sourceOptions.data?.items.find((s) => s.name === scrapeSource)?.label ?? scrapeSource}` : '所有启用音源'}</dd>
        </div>
      </dl>
      <div className="rule-actions">
        <select className="bucket" value={scrapeSource} onChange={(e) => setScrapeSource(e.target.value)} title="指定本次刮削使用哪个音源">
          <option value="">音源：全部</option>
          {(sourceOptions.data?.items ?? []).map((s: SourceInfo) => (
            <option key={s.name} value={s.name}>音源：{s.label}{s.enabled ? '' : '（已停用）'}</option>
          ))}
        </select>
        <button className="ghost" disabled={!lib || !!running} onClick={() => batchScrape.mutate()}>批量刮削</button>
        <select className="bucket" value={writeScope} onChange={(e) => setWriteScope(e.target.value as 'all' | 'auto')}>
          <option value="all">写入：全部已刮削（≥{fmtPct(scrape?.thresholds.review ?? 0.6)}）</option>
          <option value="auto">写入：仅高分（≥{fmtPct(scrape?.thresholds.auto ?? 0.86)}）</option>
        </select>
        <label className="sidecar" title="勾选后批量写入会另外生成 歌名.lrc 歌词文件">
          <input type="checkbox" checked={batchSideLrc} onChange={(e) => setBatchSideLrc(e.target.checked)} />.lrc
        </label>
        <label className="sidecar" title="勾选后批量写入会在目录放一张 cover.jpg">
          <input type="checkbox" checked={batchSideCover} onChange={(e) => setBatchSideCover(e.target.checked)} />cover.jpg
        </label>
        <button
          className="primary"
          disabled={!lib || !lib.writable || !!running}
          onClick={() => {
            const scope = writeScope === 'all' ? '全部已刮削' : '仅高分'
            const extras = [batchSideLrc && '.lrc', batchSideCover && 'cover.jpg'].filter(Boolean).join('、')
            if (window.confirm(`一键写入${scope}的曲目？${extras ? `\n并生成附属文件：${extras}` : '\n只写进音频内嵌标签'}。写入前自动快照，写完可逐首回滚。`)) {
              batchApply.mutate()
            }
          }}
        >
          一键写入
        </button>
        <button className="ghost" onClick={() => setShowOverview(true)}>体积限制与规则</button>
      </div>
    </div>
  )

  return (
    <div className="app">
      {mast}
      <div
        className="view-wrap"
        ref={wrapRef}
        onScroll={(e) => { scrollPos.current[view] = e.currentTarget.scrollTop }}
      >
        {view === 'lib' ? libView : view === 'src' ? srcView : scrView}
      </div>

      {selectedTrack !== null && (
        <>
          <div className="detail-backdrop" onClick={() => setSelectedTrack(null)} />
          <TrackDetail
            trackId={selectedTrack}
            onClose={() => setSelectedTrack(null)}
            onJob={startJob}
            source={scrapeSource || undefined}
            onPlay={playTrackById}
            onPlayNext={playNextTrackById}
          />
        </>
      )}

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
      {showClassify && lib && (
        <ClassifyDialog
          library={lib}
          selectedDir={selectedDir}
          onClose={() => setShowClassify(false)}
          onJob={(jobId) => { setShowClassify(false); startJob(jobId) }}
        />
      )}
      {confirmDeleteLib && (
        <div className="modal" onClick={() => setConfirmDeleteLib(null)}>
          <div className="modal-card confirm-modal" onClick={(e) => e.stopPropagation()}>
            <h3>删除资料库？</h3>
            <div className="hint" style={{ margin: '8px 0 16px' }}>
              「{confirmDeleteLib.name}」的索引记录（{confirmDeleteLib.track_count} 首曲目、标签、日志）会被删除。
              <b>不会删除源文件</b>，下次添加同一个库重新扫描即可。
            </div>
            <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
              <button className="ghost" onClick={() => setConfirmDeleteLib(null)}>取消</button>
              <button className="primary danger" disabled={deleteLib.isPending} onClick={() => deleteLib.mutate(confirmDeleteLib.id)}>
                {deleteLib.isPending ? '删除中…' : '确认删除'}
              </button>
            </div>
          </div>
        </div>
      )}

      <Player
        track={currentTrack}
        queue={queue}
        queueIndex={queueIndex}
        onSelect={(i) => setQueueIndex(i)}
        onRemove={removeFromQueue}
        onClear={() => { setQueue([]); setQueueIndex(null) }}
        onPrev={() => setQueueIndex((i) => (i !== null && i > 0 ? i - 1 : i))}
        onNext={() => setQueueIndex((i) => (i !== null && i < queue.length - 1 ? i + 1 : i))}
      />
    </div>
  )
}

function HeroCover({ id }: { id: number | null }) {
  const [broken, setBroken] = useState(false)
  useEffect(() => setBroken(false), [id])
  return (
    <div className="cover">
      {id !== null && !broken ? (
        <img src={api.coverUrl(id)} alt="" onError={() => setBroken(true)} />
      ) : (
        <span>Side A</span>
      )}
    </div>
  )
}

