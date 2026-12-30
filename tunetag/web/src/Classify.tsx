import { useEffect, useState } from 'react'
import { api, type ClassifyPlan, type Library } from './api'

type Props = {
  library: Library
  selectedDir: string
  onClose: () => void
  onJob: (jobId: number) => void
}

function kindLabel(kind: string): string {
  if (kind === 'local') return '本地目录'
  if (kind === 'alist') return 'AList 网盘'
  return 'WebDAV 网盘'
}

const BASIS_LABEL: Record<string, string> = {
  '专辑艺人': '专辑艺人',
  '同专辑艺人': '同专辑艺人',
  '同专辑归属': '同专辑归属',
  '第一歌手': '第一歌手',
}

type NameRule = 'keep' | 'artist_title' | 'title' | 'title_artist' | 'track_title' | 'artist_album_title'

const NAME_RULES: { value: NameRule; label: string; example: string }[] = [
  { value: 'keep', label: '保持原文件名', example: 'a.mp3' },
  { value: 'artist_title', label: '歌手 - 曲名', example: '周杰伦 - 晴天.mp3' },
  { value: 'title', label: '仅曲名（直接音乐名）', example: '晴天.mp3' },
  { value: 'title_artist', label: '曲名 - 歌手', example: '晴天 - 周杰伦.mp3' },
  { value: 'track_title', label: '音轨号. 曲名', example: '03. 晴天.mp3' },
  { value: 'artist_album_title', label: '歌手 - 专辑 - 曲名', example: '周杰伦 - 依然范特西 - 晴天.mp3' },
]

const ruleLabel = (rule: NameRule) => NAME_RULES.find((r) => r.value === rule)?.label ?? '保持原文件名'

export function ClassifyDialog({ library, selectedDir, onClose, onJob }: Props) {
  const [scope, setScope] = useState<'all' | 'dir'>('all')
  const [missingAsUnknown, setMissingAsUnknown] = useState(false)
  const [moveLyrics, setMoveLyrics] = useState(true)
  const [nameRule, setNameRule] = useState<NameRule>('keep')
  const [separator, setSeparator] = useState(' - ')
  const [plan, setPlan] = useState<ClassifyPlan | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [dirty, setDirty] = useState(false)
  const [onlySkip, setOnlySkip] = useState(false)
  const [showAll, setShowAll] = useState(false)
  const [submitting, setSubmitting] = useState(false)

  const load = async (options?: { silent?: boolean }) => {
    if (!options?.silent) setLoading(true)
    setError('')
    try {
      const data = await api.classifyPreview({
        library_id: library.id,
        dir: scope === 'dir' ? selectedDir : undefined,
        missing_as_unknown: missingAsUnknown,
        move_lyrics: moveLyrics,
        filename_rule: nameRule,
        filename_separator: separator,
      })
      setPlan(data)
      setDirty(false)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const change = (fn: () => void) => { fn(); setDirty(true) }
  const start = async () => {
    if (!plan || !plan.to_move) return
    const scopeText = scope === 'dir' && selectedDir ? `当前目录 ${selectedDir}` : '整个资料库（根目录 /）'
    const nameText = nameRule === 'keep'
      ? '文件名保持原样'
      : `文件名按「${ruleLabel(nameRule)}」重命名（扩展名不变${moveLyrics ? '，同名 .lrc 一起改名' : ''}）`
    const ok = window.confirm(
      `即将在「${library.name}」（${kindLabel(library.kind)}）真实移动 ${plan.to_move} 个文件到 歌手/专辑 目录。\n` +
      `${nameText}；网盘通过 WebDAV MOVE 移动，本地目录直接移动文件；不覆盖已有文件，变空的旧目录不自动删除。\n` +
      `范围：${scopeText}。确认执行？`,
    )
    if (!ok) return
    setSubmitting(true)
    setError('')
    try {
      const res = await api.classify({
        library_id: library.id,
        move_lyrics: moveLyrics,
        filename_rule: nameRule,
        filename_separator: separator,
        plan: plan.items,
      })
      if (res.job_id) onJob(res.job_id)
      else { setError(res.message ?? '没有需要移动的文件'); setSubmitting(false) }
    } catch (e) {
      setError((e as Error).message)
      setSubmitting(false)
    }
  }

  const missingTags = (plan?.items ?? []).filter((i) => (i.reason ?? '').includes('缺少')).length
  const nameNotes = [...new Set((plan?.items ?? []).filter((i) => i.action === 'move' && i.name_note).map((i) => i.name_note!))]
  const visible = (plan?.items ?? []).filter((i) => !onlySkip || i.action === 'skip')
  const shown = showAll ? visible : visible.slice(0, 60)

  return (
    <div className="modal" onClick={onClose}>
      <div className="modal-card wide classify-modal" onClick={(e) => e.stopPropagation()}>
        <div className="classify-head">
          <div>
            <h3 style={{ margin: 0 }}>自动分类 · 歌手 / 专辑</h3>
            <div className="hint" style={{ marginTop: 4 }}>
              以资料库根目录 <code>/</code> 为基准，整理成 <b>歌手 / 专辑 / 文件名</b>；
              文件名可在「文件名规则」里选择 歌手 - 曲名、仅曲名等，扩展名始终不变。
              多歌手合作按「这首歌属于哪个歌手的专辑」归档，不按每位歌手各复制一份。
              <b style={{ color: 'var(--accent)' }}>当前库：{library.name}（{kindLabel(library.kind)}），确认后会真实移动/改名文件。</b>
            </div>
          </div>
          <button className="ghost" onClick={onClose}>✕</button>
        </div>

        <div className="classify-opts">
          <label className="sidecar" title="从资料库根目录开始整理，或只整理当前目录">
            范围
            <select value={scope} onChange={(e) => change(() => setScope(e.target.value as 'all' | 'dir'))}>
              <option value="all">整个资料库（根目录 /）</option>
              {selectedDir && <option value="dir">当前目录：{selectedDir}</option>}
            </select>
          </label>
          <label className="sidecar" title="缺歌手或专辑标签时，用「未知歌手」「未知专辑」建目录；默认跳过">
            <input
              type="checkbox"
              checked={missingAsUnknown}
              onChange={(e) => change(() => setMissingAsUnknown(e.target.checked))}
            />
            缺标签归入「未知歌手 / 未知专辑」
          </label>
          <label className="sidecar" title="按当前标签重命名文件，扩展名不变；默认保持原文件名">
            文件名规则
            <select value={nameRule} onChange={(e) => change(() => setNameRule(e.target.value as NameRule))}>
              {NAME_RULES.map((r) => (
                <option key={r.value} value={r.value}>{r.label}（{r.example}）</option>
              ))}
            </select>
          </label>
          {['artist_title', 'title_artist', 'artist_album_title'].includes(nameRule) && (
            <label className="sidecar" title="多片段命名时的连接符，留空则用默认「 - 」">
              连接符
              <input
                className="sep-input"
                value={separator}
                maxLength={8}
                onChange={(e) => change(() => setSeparator(e.target.value))}
              />
            </label>
          )}
          <label className="sidecar" title="同时移动同名 .lrc；改文件名时 .lrc 会跟着改成同名">
            <input type="checkbox" checked={moveLyrics} onChange={(e) => change(() => setMoveLyrics(e.target.checked))} />
            同时移动同名 .lrc
          </label>
          <button className="ghost" disabled={loading} onClick={() => void load()}>
            {loading ? '正在生成计划…' : dirty ? '重新预览 *' : '重新预览'}
          </button>
        </div>

        <div className="classify-note">
          分类与命名都依据<b>文件当前标签</b>（建议先在刮削中心写入标签再分类）。确认后<b>会真实移动并改名网盘和本地目录里的文件</b>：
          网盘走 MOVE、本地走文件移动，缺的歌手/专辑目录自动新建，同名目录复用；不改音频标签内容、不覆盖已有文件、变空的旧目录不自动删除。
          {nameRule !== 'keep' && <>当前命名：<b>{ruleLabel(nameRule)}</b>，同名 <code>.lrc</code> 会一起改成新名；</>}
          移动后索引同步更新，可在「当前任务」查看进度或随时取消。
        </div>

        {error && <div className="perr classify-err">{error}</div>}

        {plan && (
          <>
            <div className="classify-summary">
              <span>共 <b>{plan.total}</b> 首</span>
              <span className="ok">待移动 <b>{plan.to_move}</b></span>
              <span>跳过 <b>{plan.skipped}</b></span>
              <span className="warn">冲突 <b>{plan.conflicts}</b></span>
              <div className="spacer" />
              <label className="sidecar">
                <input type="checkbox" checked={onlySkip} onChange={(e) => setOnlySkip(e.target.checked)} />
                只看跳过
              </label>
            </div>
            {!!plan?.total && missingTags / plan.total >= 0.3 && (
              <div className="classify-hint">
                其中 <b>{missingTags}</b> 首缺少歌手或专辑标签而跳过。建议先到「刮削中心」一键写入标签，再回来分类；或勾选上方「缺标签归入未知歌手 / 未知专辑」。
              </div>
            )}
            {!!nameNotes.length && (
              <div className="classify-hint">
                命名兜底：{nameNotes.join('；')}。想让文件名按曲名/音轨号生成，请先在「刮削中心」写入对应标签再重新预览。
              </div>
            )}
            <div className="classify-list">
              {shown.map((item) => (
                <div key={item.track_id} className={`classify-row ${item.action === 'move' ? 'mv' : 'sk'}`}>
                  <div className="cf-from" title={item.from}>{item.from}</div>
                  <div className="cf-arrow">→</div>
                  <div className="cf-to" title={[item.to ?? item.reason ?? '', item.name_note].filter(Boolean).join(' · ')}>
                    {item.action === 'move' ? item.to : <em>{item.reason}</em>}
                  </div>
                  {item.action === 'move' && item.basis && (
                    <span className="cf-basis" title={`归属依据：${item.basis}`}>
                      {BASIS_LABEL[item.basis] ?? item.basis}
                    </span>
                  )}
                </div>
              ))}
              {!shown.length && <div className="empty">{onlySkip ? '没有跳过的曲目' : '没有符合条件的曲目'}</div>}
            </div>
            {visible.length > 60 && (
              <button className="link" onClick={() => setShowAll((v) => !v)}>
                {showAll ? '收起清单' : `显示全部 ${visible.length} 条`}
              </button>
            )}
          </>
        )}

        <div className="classify-foot">
          <span className="hint">
            {dirty ? '选项已改动，请先重新预览再执行' : '确认后按上面的清单移动文件'}
          </span>
          <div className="spacer" />
          <button className="ghost" onClick={onClose}>取消</button>
          <button
            className="primary"
            disabled={!plan?.to_move || dirty || loading || submitting}
            onClick={() => void start()}
          >
            {submitting ? '排队中…' : `确认移动 ${plan?.to_move ?? 0} 个文件`}
          </button>
        </div>
      </div>
    </div>
  )
}
