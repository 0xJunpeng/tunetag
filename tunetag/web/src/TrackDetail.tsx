import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  api,
  fmtDuration,
  fmtPct,
  fmtSize,
  type ApplyResult,
  type CandidateRow,
  type TrackDetail as Detail,
} from './api'

export const FIELDS: { name: string; label: string; multiline?: boolean }[] = [
  { name: 'title', label: '标题' },
  { name: 'artists', label: '艺人' },
  { name: 'album', label: '专辑' },
  { name: 'album_artist', label: '专辑艺人' },
  { name: 'track_no', label: '音轨号' },
  { name: 'disc_no', label: '碟号' },
  { name: 'year', label: '年份' },
  { name: 'genre', label: '风格' },
  { name: 'composer', label: '作曲' },
  { name: 'isrc', label: 'ISRC' },
  { name: 'lyrics', label: '歌词', multiline: true },
]

/** 左栏常规字段；歌词独立放在面板末尾，默认折叠、点「展开」编辑 */
const EDIT_FIELDS = FIELDS.filter((f) => f.name !== 'lyrics')

type Choice = { value: string | null; origin: string }

/** 候选的某字段值。artists 是数组，统一成 "A / B"。 */
function valueOf(cand: CandidateRow, field: string): string | null {
  if (field === 'artists') {
    const list = (cand.artists || []).filter(Boolean)
    return list.length ? list.join(' / ') : null
  }
  const raw = (cand as unknown as Record<string, unknown>)[field]
  if (raw === null || raw === undefined) return null
  const text = String(raw).trim()
  return text || null
}

const SOURCE_LABEL: Record<string, string> = {
  netease: '网易云',
  qq: 'QQ 音乐',
  spotify: 'Spotify',
  qishui: '汽水音乐',
}

function originLabel(origin: string | undefined): string {
  if (!origin) return ''
  if (origin === 'manual') return '手输'
  if (origin === 'suggest') return '推荐'
  if (origin.startsWith('source:')) return SOURCE_LABEL[origin.slice(7)] ?? origin.slice(7)
  return origin
}

function scoreColor(score: number, thresholds: { auto: number; review: number }) {
  if (score >= thresholds.auto) return 'var(--ok)'
  if (score >= thresholds.review) return 'var(--warn)'
  return 'var(--err)'
}

export function TrackDetail({
  trackId,
  onClose,
  onJob,
  source,
  onPlay,
  onPlayNext,
}: {
  trackId: number
  onClose: () => void
  onJob?: (jobId: number) => void
  source?: string
  onPlay?: (trackId: number) => void
  onPlayNext?: (trackId: number) => void
}) {
  const qc = useQueryClient()
  // 打开曲目即补齐信息：扫描只落技术元数据，文本标签与刮削候选都要再跑一次才有。
  // 旧行为要手动点「重新刮削」，这里按曲目自动触发一次，结果出来自动刷新本面板。
  const [autoWaiting, setAutoWaiting] = useState(false)
  const autoTried = useRef<number | null>(null)
  const detail = useQuery({
    queryKey: ['track', trackId],
    queryFn: () => api.track(trackId),
    // 自动刮削期间跟着任务的落库节奏刷新，结果一出来就显示，不用手动点「重新刮削」
    refetchInterval: autoWaiting ? 1500 : false,
  })
  // 左栏（音乐信息）的当前编辑值。空 choice = 展示文件现有标签，未做任何改动。
  const [choice, setChoice] = useState<Record<string, Choice>>({})
  // 封面按「具体候选」记，不按源记：同一源可能有多条候选，按源高亮会把它们全部点亮。
  // null = 保留文件原有内嵌封面，不替换。
  const [coverKey, setCoverKey] = useState<string | null>(null)
  // 用户自己上传的封面（优先于候选）。有值时写入走 cover_upload 令牌，不依赖外链。
  const [coverUpload, setCoverUpload] = useState<{ token: string; url: string } | null>(null)
  // 写入后文件内嵌封面变了，加个时间戳绕过浏览器缓存
  const [coverBust, setCoverBust] = useState(0)
  const [origBroken, setOrigBroken] = useState(false)
  const [uploading, setUploading] = useState(false)
  const fileRef = useRef<HTMLInputElement | null>(null)
  const [coverPreview, setCoverPreview] = useState<{ url: string; title: string; sub: string } | null>(null)
  const [sideLrc, setSideLrc] = useState(false)
  const [sideCover, setSideCover] = useState(false)
  const [preview, setPreview] = useState<ApplyResult | null>(null)
  const [message, setMessage] = useState('')
  const [lyricsExpanded, setLyricsExpanded] = useState(false)
  // 文件名（音乐信息里可直接改），输入可带或不带扩展名，后端统一保留原扩展名
  const [filenameDraft, setFilenameDraft] = useState('')
  const [inited, setInited] = useState<number | null>(null)

  const d = detail.data
  const coverKeyOf = (c?: CandidateRow | null) => (c ? `${c.source}:${c.source_id}` : null)

  const autoScrape = useMutation({
    mutationFn: () => api.scrape(trackId, false, source ? [source] : undefined),
    onSuccess: (res) => {
      if (res.job_id) { setAutoWaiting(true); onJob?.(res.job_id) }
      else setMessage(res.message ?? '这首已刮削过，已复用历史结果')
    },
    onError: (e: Error) => setMessage(`自动刮削没排上：${e.message}`),
  })
  // 不需要刮削、但左栏连文件自带标签都没有时，轻量补一次（不查音源）
  const autoRefresh = useMutation({
    mutationFn: () => api.refreshTags(trackId),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['track', trackId] }),
  })

  const autoCandidateCount = d?.candidates.length ?? 0
  const autoTagCount = Object.keys(d?.tags ?? {}).length

  // 每首曲目每次打开面板最多自动补一次，避免失败时反复打音源 / 反复排队任务
  useEffect(() => {
    if (!d || autoTried.current === d.id) return
    autoTried.current = d.id
    if (!autoCandidateCount && !d.scrape_job_id) autoScrape.mutate()
    else if (!autoTagCount) autoRefresh.mutate()
  }, [d?.id, autoCandidateCount, autoTagCount, d?.scrape_job_id])

  useEffect(() => {
    if (autoWaiting && autoCandidateCount) setAutoWaiting(false)
  }, [autoWaiting, autoCandidateCount])

  // 任务失败 / 被取消 / 排队太久也要停掉轮询，不能一直空转
  useEffect(() => {
    if (!autoWaiting) return
    const timer = setTimeout(() => setAutoWaiting(false), 120000)
    return () => clearTimeout(timer)
  }, [autoWaiting])

  // 切到新曲目时重置整栏编辑状态。左栏初始 = 文件现有标签，推荐值放在右栏显式填入。
  useEffect(() => {
    if (!d || inited === d.id) return
    setChoice({})
    setCoverKey(null)
    setCoverUpload(null)
    setOrigBroken(false)
    setPreview(null)
    setMessage('')
    setLyricsExpanded(false)
    setFilenameDraft(d.name)
    setInited(d.id)
  }, [d, inited])

  const sources = useMemo(() => {
    const names: string[] = []
    for (const c of d?.candidates ?? []) if (!names.includes(c.source)) names.push(c.source)
    return names
  }, [d])

  const currentValue = (field: string): string | null => d?.tags[field]?.value ?? null
  const displayValue = (field: string): string | null => choice[field]?.value ?? currentValue(field)

  // 改动 = 左栏值与文件现有值不同（含手输清空）。
  const changed = useMemo(() => {
    if (!d) return [] as string[]
    return FIELDS.filter((f) => {
      const c = choice[f.name]
      if (!c) return false
      return (c.value ?? null) !== (currentValue(f.name) ?? null)
    }).map((f) => f.name)
  }, [choice, d])

  // 文件名改动（与「保存」联动：先真实改名，再写标签）
  const filenameChanged = !!d && filenameDraft.trim() !== d.name
  const canRename = !!d?.library.can_move

  // 右栏 → 左栏：填单个字段
  const fillField = (field: string, value: string | null, origin: string) => {
    setChoice((prev) => ({ ...prev, [field]: { value, origin } }))
    if (field === 'lyrics') setLyricsExpanded(true)
    setPreview(null)
  }

  // 右栏 → 左栏：把某条候选的所有非空字段整体填入（与当前相同的跳过，不造假 diff）
  const fillCandidate = (cand: CandidateRow) => {
    const origin = `source:${cand.source}`
    const next: Record<string, Choice> = { ...choice }
    let applied = 0
    for (const f of FIELDS) {
      const v = valueOf(cand, f.name)
      if (!v) continue
      if ((v ?? null) === (currentValue(f.name) ?? null)) continue
      next[f.name] = { value: v, origin }
      applied++
    }
    setChoice(next)
    if (next.lyrics) setLyricsExpanded(true)
    if (cand.cover_url) {
      setCoverKey(coverKeyOf(cand))
      setCoverUpload(null)
    }
    setPreview(null)
    setMessage(applied ? `已填入 ${SOURCE_LABEL[cand.source] ?? cand.source} 的 ${applied} 个字段` : '该候选与当前标签一致')
  }

  // 列头：套用该音源分数最高的一条候选
  const applySource = (src: string) => {
    const cand = d?.candidates.find((c) => c.source === src)
    if (cand) fillCandidate(cand)
  }

  // 填入系统的推荐组合（字段级混选结果），一键还原旧的"开箱即写"体验。
  const fillSuggest = () => {
    if (!d) return
    const next: Record<string, Choice> = { ...choice }
    let applied = 0
    for (const f of FIELDS) {
      const s = d.suggest.fields[f.name]
      if (!s?.value) continue
      if ((s.value ?? null) === (currentValue(f.name) ?? null)) continue
      next[f.name] = { value: s.value, origin: 'suggest' }
      applied++
    }
    setChoice(next)
    if (next.lyrics) setLyricsExpanded(true)
    setPreview(null)
    setMessage(applied ? `已填入推荐组合：${applied} 个字段将变更` : '推荐组合与当前标签一致')
  }

  const resetField = (field: string) => {
    setChoice((prev) => {
      const next = { ...prev }
      delete next[field]
      return next
    })
    setPreview(null)
  }

  const resetAll = () => {
    setChoice({})
    setCoverKey(null)
    setCoverUpload(null)
    setPreview(null)
    setFilenameDraft(d?.name ?? '')
    setMessage('已恢复为文件现有标签与文件名')
  }

  const buildFields = (): Record<string, string | null> => {
    const out: Record<string, string | null> = {}
    if (!d) return out
    for (const f of FIELDS) {
      const c = choice[f.name]
      if (!c) continue
      if ((c.value ?? null) === (currentValue(f.name) ?? null)) continue
      out[f.name] = c.value
    }
    return out
  }

  // 选中的候选封面（用于写入 cover_url）
  const chosenCand = coverKey ? d?.candidates.find((c) => coverKeyOf(c) === coverKey && c.cover_url) : undefined
  const coverUrl = (): string | null => chosenCand?.cover_url ?? null
  // 左栏大图当前显示什么：上传 > 候选 > 文件原封面
  const displayCover = (): string =>
    coverUpload?.url ?? chosenCand?.cover_url ?? api.coverUrl(trackId, coverBust)
  const coverSource = (): string =>
    coverUpload ? '我的封面' : chosenCand ? `刮削 · ${SOURCE_LABEL[chosenCand.source] ?? chosenCand.source}` : '文件原封面'
  const coverDirty = !!coverUpload || !!chosenCand

  const pickCandidateCover = (key: string | null) => {
    setCoverKey((prev) => (prev === key ? null : key))
    setCoverUpload(null)
    setPreview(null)
  }

  const doUpload = async (file: File | undefined) => {
    if (!file) return
    setUploading(true)
    try {
      const res = await api.uploadCover(trackId, file)
      setCoverUpload({ token: res.token, url: res.url })
      setCoverKey(null)
      setOrigBroken(false)
      setPreview(null)
      setMessage(`已上传封面：${file.name}`)
    } catch (e) {
      setMessage((e as Error).message)
    } finally {
      setUploading(false)
      if (fileRef.current) fileRef.current.value = ''
    }
  }

  const doPreview = useMutation({
    mutationFn: () =>
      api.preview(trackId, {
        fields: buildFields(),
        cover_url: coverUrl(),
        cover_upload: coverUpload?.token ?? null,
        write_lrc: sideLrc,
        write_folder_cover: sideCover,
      }),
    onSuccess: (res) => { setPreview(res); setMessage('') },
    onError: (e: Error) => setMessage(e.message),
  })

  const doRename = useMutation({
    // 已有的同名 .lrc 始终跟着改名，与「生成 .lrc」开关无关
    mutationFn: () => api.renameTrack(trackId, filenameDraft.trim()),
    onSuccess: (res) => {
      setFilenameDraft(res.name)
      setMessage(res.message)
      qc.invalidateQueries({ queryKey: ['track', trackId] })
      qc.invalidateQueries({ queryKey: ['tracks'] })
    },
    onError: (e: Error) => setMessage(e.message),
  })

  const doWrite = useMutation({
    mutationFn: async () => {
      // 改名是一次 MOVE，同步完成；失败就中断，不把标签写到旧路径上
      let renamed = ''
      if (filenameChanged) {
        const r = await api.renameTrack(trackId, filenameDraft.trim())
        setFilenameDraft(r.name)
        renamed = r.name
        qc.invalidateQueries({ queryKey: ['tracks'] })
      }
      const res = await api.apply(trackId, {
        fields: buildFields(),
        cover_url: coverUrl(),
        cover_upload: coverUpload?.token ?? null,
        write_lrc: sideLrc,
        write_folder_cover: sideCover,
      })
      return { res, renamed }
    },
    onSuccess: ({ res, renamed }) => {
      setPreview(null)
      setMessage(`${renamed ? `已改名为 ${renamed}；` : ''}已保存，正在写入文件（任务 #${res.job_id}）`)
      onJob?.(res.job_id)
      qc.invalidateQueries({ queryKey: ['track', trackId] })
      // 文件内嵌封面可能已变，用新时间戳重新拉原封面
      setTimeout(() => { setCoverBust(Date.now()); setOrigBroken(false) }, 1200)
    },
    onError: (e: Error) => setMessage(e.message),
  })

  const doScrape = useMutation({
    // 手动「重新刮削」是明确意图，force 才能越过档案跳过规则
    mutationFn: (refresh: boolean) => api.scrape(trackId, refresh, source ? [source] : undefined, true),
    onSuccess: (res) => {
      if (res.job_id) { setMessage(`刮削任务 #${res.job_id} 已排队`); onJob?.(res.job_id) }
      else setMessage(res.message ?? '这首已刮削过，已复用历史结果')
    },
    onError: (e: Error) => setMessage(e.message),
  })

  const doRefreshTags = useMutation({
    mutationFn: () => api.refreshTags(trackId),
    onSuccess: (res) => {
      setMessage(res.ok ? '已从文件重新读取标签' : res.message ?? '读不到标签')
      qc.invalidateQueries({ queryKey: ['track', trackId] })
    },
    onError: (e: Error) => setMessage(e.message),
  })

  const doRollback = useMutation({
    mutationFn: (logId: number) => api.rollback(trackId, logId),
    onSuccess: (res) => { setMessage(`回滚任务 #${res.job_id} 已排队`); onJob?.(res.job_id) },
    onError: (e: Error) => setMessage(e.message),
  })

  const closingHead = (text: string) => (
    <div className="detail-head">
      <div className="detail-title">{text}</div>
      <div className="detail-actions"><button className="ghost" onClick={onClose}>关闭</button></div>
    </div>
  )
  if (detail.isLoading) return <aside className="detail detail-split">{closingHead('加载中…')}</aside>
  if (!d) return <aside className="detail detail-split">{closingHead('加载失败')}</aside>

  const top = d.candidates[0]
  const coverCands = d.candidates.filter((c) => c.cover_url)
  const saveDisabled =
    (!changed.length && !coverDirty && !filenameChanged) ||
    ((changed.length > 0 || coverDirty) && !d.library.writable) ||
    (filenameChanged && !canRename) ||
    doWrite.isPending

  return (
    <aside className="detail detail-split">
      <div className="detail-head">
        <div style={{ minWidth: 0 }}>
          <div className="detail-title" title={d.rel_path}>{d.name}</div>
          <div className="path">{d.rel_path}</div>
          <div className="detail-meta">
            <span className="mono">{d.format ?? '—'}</span>
            <span>{fmtDuration(d.duration)}</span>
            <span>{fmtSize(d.size)}</span>
            {d.bitrate ? <span>{Math.round(d.bitrate / 1000)}k</span> : null}
            <span className="mono">{d.audio_hash ? d.audio_hash.slice(0, 8) : '无指纹'}</span>
          </div>
        </div>
        <div className="detail-actions">
          {onPlay && <button className="ghost" onClick={() => onPlay(trackId)}>▶ 试听</button>}
          {onPlayNext && <button className="ghost" onClick={() => onPlayNext(trackId)}>＋ 下一首播放</button>}
          <button
            className="primary"
            title="保存当前音乐信息：先改文件名（如有改动），再写入音频文件标签与封面"
            disabled={saveDisabled}
            onClick={() => doWrite.mutate()}
          >
            {doWrite.isPending ? '保存中…' : '保存'}
          </button>
          <button className="ghost" onClick={() => doRefreshTags.mutate()} disabled={doRefreshTags.isPending}>重读标签</button>
          <button onClick={() => doScrape.mutate(false)} disabled={doScrape.isPending || autoWaiting}>
            {doScrape.isPending || autoWaiting ? '刮削中…' : '重新刮削'}
          </button>
          <button className="ghost" onClick={onClose}>关闭</button>
        </div>
      </div>

      {d.memory && (
        <div className="memory-tip">
          <span className="memory-mark">♻</span>
          <div>
            <b>该音乐已{d.memory.same_library ? '在该网盘' : `在「${d.memory.library_name}」`}刮削过</b>
            <small>
              历史标签与 {d.memory.candidate_count} 条候选已复用，无需重新刮削
              {d.memory.scraped_at ? ` · 上次刮削 ${String(d.memory.scraped_at).slice(0, 10)}` : ''}
              {' · 需要更新可点「重新刮削」'}
            </small>
          </div>
        </div>
      )}
      {message && <div className="detail-msg">{message}</div>}

      <div className="split-grid">
        {/* ==================== 左栏：音乐信息编辑 ==================== */}
        <section className="dpane dpane-edit">
          <div className="dpane-head">
            <span className="dpane-title"><span className="dpane-ico">♪</span>音乐信息</span>
            <button className="ghost small" disabled={!changed.length && !coverDirty && !filenameChanged} onClick={resetAll}>恢复原值</button>
          </div>
          <div className="dpane-body">
            {/* 封面编辑：文件原封面 / 上传本地图片 / 刮削候选，三选一 */}
            <div className="section-title">
              封面<span className="cover-src">{coverSource()}</span>
            </div>
            <div className="cover-edit">
              <div className="cover-edit-main">
                {origBroken && !coverDirty ? (
                  <div className="cover-none">文件没有内嵌封面</div>
                ) : (
                  <img src={displayCover()} alt="封面" onError={() => setOrigBroken(true)} />
                )}
                {!origBroken || coverDirty ? (
                  <button
                    className="cover-zoom"
                    title="查看大图"
                    onClick={() => setCoverPreview({ url: displayCover(), title: d.name, sub: coverSource() })}
                  >⛶</button>
                ) : null}
              </div>
              <div className="cover-edit-side">
                <div className="cover-opts">
                  <button
                    className={`cover-opt cover-opt-orig ${!coverDirty ? 'on' : ''}`}
                    title="文件里原有的内嵌封面（点此保留）"
                    onClick={() => { setCoverKey(null); setCoverUpload(null); setPreview(null) }}
                    style={{ position: 'relative' }}
                  >
                    {origBroken
                      ? <span className="cover-opt-txt">原封面</span>
                      : <img src={api.coverUrl(trackId, coverBust)} alt="原封面" onError={() => setOrigBroken(true)} />}
                    <span className="cover-opt-badge">原</span>
                  </button>
                  <button
                    className={`cover-opt cover-opt-add ${coverUpload ? 'on' : ''}`}
                    title={coverUpload ? '重新上传一张封面' : '上传一张本地图片作为封面'}
                    disabled={uploading}
                    onClick={() => fileRef.current?.click()}
                  >
                    {coverUpload && !uploading
                      ? <img src={coverUpload.url} alt="我的封面" />
                      : <span className="cover-opt-plus">{uploading ? '…' : '+'}</span>}
                  </button>
                  {coverCands.map((c) => {
                    const key = coverKeyOf(c)
                    const active = !!chosenCand && coverKey === key
                    return (
                      <button
                        key={key}
                        className={`cover-opt ${active ? 'on' : ''}`}
                        title={`${SOURCE_LABEL[c.source] ?? c.source} · ${c.title}`}
                        onClick={() => pickCandidateCover(key)}
                      >
                        <img src={c.cover_url!} alt="" />
                      </button>
                    )
                  })}
                </div>
                <div className="hint">
                  {coverDirty ? '写入时会替换文件内嵌封面' : '写入时保留文件原有封面'}
                  {' · '}可上传本地图片，或点右侧候选封面
                </div>
                {coverDirty && (
                  <button className="link small" onClick={() => { setCoverKey(null); setCoverUpload(null); setPreview(null) }}>
                    取消替换，保留原封面
                  </button>
                )}
                <input
                  ref={fileRef}
                  type="file"
                  accept="image/png,image/jpeg,image/webp,image/gif"
                  hidden
                  onChange={(e) => doUpload(e.target.files?.[0])}
                />
              </div>
            </div>

            {/* 文件名：真实 MOVE，扩展名自动保留 */}
            <div className="section-title">文件名<span className="cover-src">扩展名自动保留</span></div>
            <div className="filename-edit">
              <input
                className={`edit-input ${filenameChanged ? 'changed' : ''}`}
                value={filenameDraft}
                placeholder="输入新文件名"
                disabled={!canRename}
                onChange={(e) => { setFilenameDraft(e.target.value); setPreview(null) }}
              />
              {filenameChanged && (
                <button className="ghost small" title="恢复原文件名" onClick={() => setFilenameDraft(d.name)}>↺</button>
              )}
              <button
                className="primary small"
                title="真实移动网盘 / 本地文件并同步索引，同名 .lrc 一起改名"
                disabled={!filenameChanged || !canRename || doRename.isPending || doWrite.isPending}
                onClick={() => doRename.mutate()}
              >
                {doRename.isPending ? '改名中…' : '改文件名'}
              </button>
            </div>
            <div className="hint" style={{ margin: '4px 0 14px' }}>
              可只填曲名（自动补原扩展名）。改名会真实移动文件，不覆盖已有文件；点「保存」会先改名再写标签。
              {!canRename && <b style={{ color: 'var(--warn)' }}> 当前资料库不支持移动文件，改名不可用。</b>}
            </div>

            {/* 字段编辑 */}
            <div className="section-title">字段 · 直接编辑，或从右栏点选填入</div>
            <div className="edit-fields">
              {EDIT_FIELDS.map((f) => {
                const val = displayValue(f.name)
                const origin = choice[f.name]?.origin
                const isChanged = changed.includes(f.name)
                return (
                  <div key={f.name} className={`edit-field ${isChanged ? 'changed' : ''}`}>
                    <div className="edit-field-head">
                      <span className="edit-field-label">{f.label}</span>
                      {origin && <span className="edit-origin">{originLabel(origin)}</span>}
                      {origin && <button className="mini" title="恢复为文件原值" onClick={() => resetField(f.name)}>↺</button>}
                    </div>
                    {f.multiline ? (
                      <textarea
                        className="edit-input"
                        rows={2}
                        value={val ?? ''}
                        placeholder="（空）"
                        onChange={(e) => fillField(f.name, e.target.value, 'manual')}
                      />
                    ) : (
                      <input
                        className="edit-input"
                        value={val ?? ''}
                        placeholder="（空）"
                        onChange={(e) => fillField(f.name, e.target.value, 'manual')}
                      />
                    )}
                  </div>
                )
              })}
            </div>

            {preview && (
              <div className="preview-box">
                <div className="section-title" style={{ padding: 0 }}>预览 · 将写入 {Object.keys(preview.changed).length} 个字段</div>
                {Object.entries(preview.changed).map(([name, v]) => (
                  <div key={name} className="diff-row">
                    <span className="diff-field">{FIELDS.find((f) => f.name === name)?.label ?? name}</span>
                    <span className="diff-old">{short(v.before)}</span>
                    <span className="arrow">→</span>
                    <span className="diff-new">{short(v.after)}</span>
                  </div>
                ))}
                {preview.cover_changed && <div className="diff-row"><span className="diff-field">封面</span><span className="diff-new">将替换内嵌封面</span></div>}
                {!Object.keys(preview.changed).length && !preview.cover_changed && <div className="hint">没有实际变更</div>}
              </div>
            )}

            <div className="section-title">写入历史</div>
            <div className="logs">
              {d.logs.length === 0 && <div className="hint">还没有写入记录</div>}
              {d.logs.map((log) => (
                <div key={log.id} className="log-row">
                  <span className={`badge ${log.ok ? 'rw' : 'ro'}`}>#{log.id}</span>
                  <span>{log.mode}</span>
                  <span className="mono">{log.created_at ? new Date(log.created_at).toLocaleString('zh-CN') : ''}</span>
                  {log.before?.error ? <span className="err">{String(log.before.error).slice(0, 80)}</span> : null}
                  <button
                    className="ghost"
                    style={{ marginLeft: 'auto' }}
                    disabled={!log.ok || doRollback.isPending}
                    onClick={() => doRollback.mutate(log.id)}
                  >回滚</button>
                </div>
              ))}
            </div>

            {/* 歌词：独立放在音乐信息末尾，默认折叠，点「展开」就地查看与编辑 */}
            <div className={`lyrics-fold ${lyricsExpanded ? 'open' : ''}`}>
              <div className="edit-field-head">
                <span className="edit-field-label">歌词</span>
                {choice.lyrics?.origin && <span className="edit-origin">{originLabel(choice.lyrics.origin)}</span>}
                {choice.lyrics?.origin && (
                  <button className="mini" title="恢复为文件原值" onClick={() => resetField('lyrics')}>↺</button>
                )}
                <button
                  className="link small lyrics-toggle"
                  onClick={() => setLyricsExpanded((v) => !v)}
                >{lyricsExpanded ? '收起' : '展开'}</button>
              </div>
              {lyricsExpanded ? (
                <textarea
                  className="edit-input lyrics-edit"
                  rows={8}
                  value={displayValue('lyrics') ?? ''}
                  placeholder="（空）"
                  onChange={(e) => fillField('lyrics', e.target.value, 'manual')}
                />
              ) : (
                <div className="lyrics-summary" onClick={() => setLyricsExpanded(true)}>
                  {short(displayValue('lyrics'), 100)}
                </div>
              )}
            </div>
          </div>
          <div className="dpane-foot">
            <label className="sidecar" title="勾选后写入时会另外生成 歌名.lrc 歌词文件">
              <input type="checkbox" checked={sideLrc} onChange={(e) => setSideLrc(e.target.checked)} />生成 .lrc
            </label>
            <label className="sidecar" title="勾选后写入时会另外在目录放一张 cover.jpg">
              <input type="checkbox" checked={sideCover} onChange={(e) => setSideCover(e.target.checked)} />生成 cover.jpg
            </label>
            <div className="spacer" />
            <button className="ghost" disabled={(!changed.length && !coverDirty) || doPreview.isPending} onClick={() => doPreview.mutate()}>
              {doPreview.isPending ? '计算中…' : '预览'}
            </button>
            <button
              className="primary"
              title="保存当前音乐信息：先改文件名（如有改动），再写入音频文件标签与封面"
              disabled={saveDisabled}
              onClick={() => doWrite.mutate()}
            >
              {doWrite.isPending ? '保存中…' : '保存'}
            </button>
          </div>
        </section>

        {/* ==================== 右栏：刮削信息 ==================== */}
        <section className="dpane dpane-scrape">
          <div className="dpane-head">
            <span className="dpane-title"><span className="dpane-ico">⌕</span>刮削信息</span>
            <button className="ghost small" disabled={!d.suggest.fields || !Object.keys(d.suggest.fields).length} onClick={fillSuggest}>填入推荐组合 →</button>
          </div>
          <div className="dpane-body">
            {top ? (
              <div className="score-bar" style={{ borderColor: scoreColor(top.score, d.thresholds) }}>
                <span className="score-num" style={{ color: scoreColor(top.score, d.thresholds) }}>{fmtPct(top.score)}</span>
                <span>最高分：{SOURCE_LABEL[top.source] ?? top.source} · {top.title}</span>
                <span className="badge" style={{ marginLeft: 'auto' }}>
                  {top.score >= d.thresholds.auto ? '可自动' : top.score >= d.thresholds.review ? '待确认' : '未找到'}
                </span>
              </div>
            ) : (
              <div className="score-bar">
                <span>{autoWaiting ? '正在自动刮削，结果会自己出现…' : '还没有候选。'}</span>
                <button className="ghost" onClick={() => doScrape.mutate(true)} disabled={doScrape.isPending || autoWaiting}>按文件名刮削</button>
              </div>
            )}

            <div className="scrape-tip">点任意字段值或封面 → 填入左侧「音乐信息」；点「整条填入」一次套用整条候选。</div>

            {sources.map((s) => {
              const cands = (d?.candidates ?? []).filter((c) => c.source === s)
              return (
                <div key={s} className="scrape-source">
                  <div className="scrape-source-head">
                    <b>{SOURCE_LABEL[s] ?? s}</b>
                    <span className="hint">{cands.length} 条候选</span>
                    <button className="ghost small" onClick={() => applySource(s)}>套用最高分 →</button>
                  </div>
                  {cands.map((cand) => {
                    const key = coverKeyOf(cand)
                    const candFields = FIELDS.map((f) => ({ f, v: valueOf(cand, f.name) })).filter((x) => x.v)
                    return (
                      <div key={key} className="scrape-card">
                        <div className="scrape-card-head">
                          {cand.cover_url ? (
                            <button
                              className={`scrape-cover ${coverKey === key ? 'on' : ''}`}
                              title="点此封面填入左侧"
                              onClick={() => pickCandidateCover(key)}
                            >
                              <img src={cand.cover_url!} alt="" />
                            </button>
                          ) : <div className="scrape-cover-ph">♪</div>}
                          <div className="scrape-card-title" style={{ minWidth: 0 }}>
                            <b>{cand.title}</b>
                            <div className="hint">{(cand.artists ?? []).join(' / ')}{cand.album ? ` · ${cand.album}` : ''}{cand.year ? ` · ${cand.year}` : ''}</div>
                          </div>
                          <span className="scrape-score" style={{ color: scoreColor(cand.score, d.thresholds) }}>{fmtPct(cand.score)}</span>
                        </div>
                        <div className="scrape-fields">
                          {candFields.map(({ f, v }) => (
                            <button
                              key={f.name}
                              className="scrape-field"
                              title="填入左侧字段"
                              onClick={() => fillField(f.name, v, `source:${cand.source}`)}
                            >
                              <span className="sf-label">{f.label}</span>
                              <span className="sf-value">{f.name === 'lyrics' ? `有歌词（${v!.length} 字）` : short(v, 42)}</span>
                            </button>
                          ))}
                        </div>
                        <div className="scrape-card-actions">
                          <button className="ghost small" onClick={() => fillCandidate(cand)}>整条填入 →</button>
                          <span className="hint">{cand.source_id}</span>
                        </div>
                      </div>
                    )
                  })}
                </div>
              )
            })}
            {!sources.length && (
              <div className="hint" style={{ padding: 16 }}>
                {autoWaiting
                  ? '正在自动刮削：会从文件读取现有标签并匹配各音源，稍候自动显示，不用点「重新刮削」。'
                  : '没有刮削候选，点上方「重新刮削」或「按文件名刮削」。'}
              </div>
            )}
          </div>
        </section>
      </div>

      {coverPreview && (
        <div className="modal" onClick={() => setCoverPreview(null)}>
          <div className="modal-card cover-modal" onClick={(e) => e.stopPropagation()}>
            <div className="source-head">
              <h3 style={{ margin: 0 }}>{coverPreview.sub}</h3>
              <div className="spacer" />
              <button className="ghost" onClick={() => setCoverPreview(null)}>关闭</button>
            </div>
            <img className="cover-large" src={coverPreview.url} alt="" />
            <div className="kv-grid" style={{ marginTop: 10 }}>
              <span><b>{coverPreview.title}</b></span>
            </div>
          </div>
        </div>
      )}
    </aside>
  )
}

function short(value: string | null | undefined, max = 60): string {
  if (!value) return '（空）'
  const text = String(value).replace(/\n/g, ' ')
  return text.length > max ? `${text.slice(0, max)}…` : text
}

export function DetailSkeleton({ onClose }: { onClose: () => void }) {
  return (
    <aside className="detail">
      <div className="detail-head">
        <div className="detail-title">加载中…</div>
        <button className="ghost" onClick={onClose}>关闭</button>
      </div>
    </aside>
  )
}

export type { Detail }
