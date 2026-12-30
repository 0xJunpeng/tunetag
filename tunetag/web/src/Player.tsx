import { useCallback, useEffect, useRef, useState } from 'react'
import { api, type Track } from './api'

/** 播放条时间显示：0 秒也显示 0:00，不显示「—」。 */
function fmtClock(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return '0:00'
  const total = Math.max(0, Math.floor(seconds))
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`
}
import { activeLyricIndex, fmtLrcTime, parseLyrics, type LyricLine } from './lyrics'

/** 从文件名拆出「艺人 / 标题」，拆不出时用所在目录作副标题。 */
export function parseTrackTitle(track: Track): { title: string; subtitle: string } {
  const file = track.name || track.rel_path.split('/').pop() || track.rel_path
  const base = file.replace(/\.[^.]+$/, '')
  const parts = base.split(/\s+-\s+/)
  if (parts.length >= 2) {
    return { title: parts.slice(1).join(' - '), subtitle: parts[0] }
  }
  const dir = track.rel_path.includes('/') ? track.rel_path.split('/').slice(0, -1).join(' / ') : ''
  return { title: base, subtitle: dir }
}

type Props = {
  track: Track | null
  queue: Track[]
  queueIndex: number | null
  onSelect: (index: number) => void
  onRemove: (index: number) => void
  onClear: () => void
  onPrev: () => void
  onNext: () => void
}

const SOURCE_LABEL: Record<string, string> = {
  file: '内嵌歌词',
  sidecar: '.lrc 歌词',
  candidate: '刮削歌词',
  none: '暂无歌词',
}

export function Player({
  track,
  queue,
  queueIndex,
  onSelect,
  onRemove,
  onClear,
  onPrev,
  onNext,
}: Props) {
  const audioRef = useRef<HTMLAudioElement | null>(null)
  const lyricScrollRef = useRef<HTMLDivElement | null>(null)
  const seekLockUntil = useRef(0)
  const lastSeekSent = useRef(0)
  const pendingSeek = useRef<number | null>(null)

  const [playing, setPlaying] = useState(false)
  const [time, setTime] = useState(0)
  const [duration, setDuration] = useState(0)
  const [volume, setVolume] = useState(0.85)
  const [error, setError] = useState('')
  const [coverBroken, setCoverBroken] = useState(false)

  const [lyricsRaw, setLyricsRaw] = useState('')
  const [lyricsSource, setLyricsSource] = useState('none')
  const [expanded, setExpanded] = useState(false)
  const [showQueue, setShowQueue] = useState(false)

  const [dragging, setDragging] = useState(false)
  const [dragTime, setDragTime] = useState(0)
  const [hoverRatio, setHoverRatio] = useState<number | null>(null)
  const [buffering, setBuffering] = useState(false)

  const parsed = parseLyrics(lyricsRaw)
  const activeIndex = parsed.timed ? activeLyricIndex(parsed.lines, dragging ? dragTime : time) : -1
  const currentLyric: LyricLine | null = activeIndex >= 0 ? parsed.lines[activeIndex] : null
  const hoverTime = hoverRatio !== null && duration > 0 ? hoverRatio * duration : 0
  const hoverLyric = parsed.timed && hoverRatio !== null
    ? parsed.lines[activeLyricIndex(parsed.lines, hoverTime)]
    : null

  // 切歌：重置进度与歌词，自动开播（浏览器允许由点击引发的同位播放）
  useEffect(() => {
    const audio = audioRef.current
    if (!audio) return
    seekLockUntil.current = 0
    pendingSeek.current = null
    setBuffering(false)
    setTime(0)
    setDragTime(0)
    setHoverRatio(null)
    setDuration(track?.duration ?? 0)
    setError('')
    setCoverBroken(false)
    setLyricsRaw('')
    setLyricsSource('none')
    if (!track) {
      audio.pause()
      setPlaying(false)
      return
    }
    audio.load()
    audio.play().catch(() => setPlaying(false))
  }, [track?.id])

  // 歌词随当前曲目变化，优先文件内嵌 → .lrc → 刮削候选
  useEffect(() => {
    if (!track) return
    let cancelled = false
    api.lyrics(track.id)
      .then((res) => {
        if (cancelled) return
        setLyricsRaw(res.lyrics ?? '')
        setLyricsSource(res.source)
      })
      .catch(() => {
        if (!cancelled) setLyricsSource('none')
      })
    return () => { cancelled = true }
  }, [track?.id])

  useEffect(() => {
    if (audioRef.current) audioRef.current.volume = volume
  }, [volume])

  const toggle = useCallback(() => {
    const audio = audioRef.current
    if (!audio || !track) return
    if (audio.paused) {
      audio.play().catch((e: Error) => setError(`播放失败：${e.message}`))
    } else {
      audio.pause()
    }
  }, [track?.id])

  // 空格键播放/暂停（不干扰输入框与按钮）
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.code !== 'Space') return
      const tag = (e.target as HTMLElement | null)?.tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON') return
      e.preventDefault()
      toggle()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [toggle])

  const ratioAt = (clientX: number, el: HTMLElement): number => {
    const rect = el.getBoundingClientRect()
    return Math.max(0, Math.min(1, (clientX - rect.left) / rect.width))
  }

  /** 立即更新界面与音频位置；拖动时按 ~120ms 节流下发 Range，避免网盘请求风暴。 */
  const commitSeek = useCallback((target: number, force = false) => {
    const audio = audioRef.current
    if (!audio || !duration || !Number.isFinite(duration)) return
    const clamped = Math.max(0, Math.min(duration, target))
    setTime(clamped)
    // 慢网盘 Range 可能几秒才回，锁住 timeupdate 防止进度条被旧缓冲位置拽回去
    seekLockUntil.current = performance.now() + 6000
    const now = performance.now()
    if (!force && now - lastSeekSent.current < 120) return
    lastSeekSent.current = now
    if (audio.readyState < 1) pendingSeek.current = clamped
    try {
      audio.currentTime = clamped
    } catch {
      /* metadata 尚未就绪时等 onLoadedMetadata 再补一次跳转 */
    }
  }, [duration])

  const onBarDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!track || !duration) return
    e.currentTarget.setPointerCapture(e.pointerId)
    setDragging(true)
    const t = ratioAt(e.clientX, e.currentTarget) * duration
    setDragTime(t)
    commitSeek(t, true)
  }

  const onBarMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!track || !duration) return
    const ratio = ratioAt(e.clientX, e.currentTarget)
    setHoverRatio(ratio)
    if (dragging) {
      const t = ratio * duration
      setDragTime(t)
      commitSeek(t)
    }
  }

  const onBarUp = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!dragging) return
    const t = ratioAt(e.clientX, e.currentTarget) * duration
    setDragging(false)
    setDragTime(t)
    commitSeek(t, true)
    try { e.currentTarget.releasePointerCapture(e.pointerId) } catch { /* 忽略 */ }
  }

  const onBarLeave = () => {
    if (!dragging) setHoverRatio(null)
  }

  // ESC 收起封面 / 播放列表
  useEffect(() => {
    if (!expanded && !showQueue) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { setExpanded(false); setShowQueue(false) }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [expanded, showQueue])

  // 展开态歌词自动滚到当前行
  useEffect(() => {
    if (!expanded || !parsed.timed || activeIndex < 0) return
    const box = lyricScrollRef.current
    const el = box?.querySelector<HTMLElement>(`[data-idx="${activeIndex}"]`)
    if (!box || !el) return
    box.scrollTo({
      top: Math.max(0, el.offsetTop - box.clientHeight / 2 + el.clientHeight / 2),
      behavior: 'smooth',
    })
  }, [expanded, activeIndex, parsed.timed])

  const displayTime = dragging ? dragTime : time
  const pct = duration > 0 ? Math.min(100, (displayTime / duration) * 100) : 0
  const meta = track ? parseTrackTitle(track) : null
  const tipLeft = hoverRatio !== null ? `clamp(70px, ${hoverRatio * 100}%, calc(100% - 70px))` : '0%'

  return (
    <>
      {expanded && track && meta && (
        <div className="player-expand" role="dialog" aria-label="封面与滚动歌词">
          <div className="expand-backdrop" onClick={() => setExpanded(false)} />
          <div className="expand-card">
            <div className="expand-top">
              <span className="expand-kicker">现在播放 · {SOURCE_LABEL[lyricsSource] ?? '歌词'}</span>
              <button className="expand-close" onClick={() => setExpanded(false)} title="收起封面与歌词（ESC）">✕ 收起</button>
            </div>
            <div className="expand-body">
              <div className="expand-cover">
                {!coverBroken ? (
                  <img src={api.coverUrl(track.id)} alt={`${meta.title} 封面`} onError={() => setCoverBroken(true)} />
                ) : (
                  <span>♪</span>
                )}
              </div>
              <div className="expand-right">
                <h3 className="expand-title">{meta.title}</h3>
                <div className="expand-sub">{meta.subtitle || track.rel_path}</div>
                <div className="expand-controls">
                  <button className="pbtn" disabled={queueIndex === null || queueIndex <= 0} onClick={onPrev}>◀◀ 上一首</button>
                  <button className="pbtn play-toggle" onClick={toggle}>{playing ? '⏸ 暂停' : '▶ 播放'}</button>
                  <button className="pbtn" disabled={queueIndex === null || queueIndex >= queue.length - 1} onClick={onNext}>下一首 ▶▶</button>
                </div>
                <div className="lyric-scroll" ref={lyricScrollRef}>
                  {parsed.timed ? (
                    parsed.lines.map((line, i) => (
                      <button
                        key={`${line.time}-${i}`}
                        data-idx={i}
                        className={`lyric-line ${i === activeIndex ? 'on' : ''} ${i < activeIndex ? 'past' : ''}`}
                        onClick={() => commitSeek(line.time, true)}
                        title={`跳到 ${fmtLrcTime(line.time)}`}
                      >
                        <span className="lyric-ts">{fmtLrcTime(line.time)}</span>
                        <span className="lyric-text">{line.text}</span>
                      </button>
                    ))
                  ) : lyricsRaw ? (
                    <pre className="lyrics-plain">{lyricsRaw.slice(0, 8000)}</pre>
                  ) : (
                    <div className="lyric-empty">这首歌还没有歌词。刮削或写入 .lrc 后，这里会自动滚动显示。</div>
                  )}
                </div>
              </div>
            </div>
          </div>
        </div>
      )}

      {showQueue && (
        <div className="queue-drawer" role="dialog" aria-label="播放列表">
          <div className="queue-head">
            <b>播放列表 · {queue.length} 首</b>
            <div>
              <button className="link" disabled={!queue.length} onClick={onClear}>清空</button>
              <button className="link" onClick={() => setShowQueue(false)}>✕</button>
            </div>
          </div>
          <div className="queue-list">
            {queue.length ? queue.map((t, i) => {
              const m = parseTrackTitle(t)
              return (
                <div key={`${t.id}-${i}`} className={`queue-row ${i === queueIndex ? 'on' : ''}`}>
                  <span className="q-no">{String(i + 1).padStart(2, '0')}</span>
                  <span className="q-name" onClick={() => onSelect(i)} title={t.rel_path}>
                    <b>{m.title}</b>
                    <small>{m.subtitle || t.name}</small>
                  </span>
                  <button className="q-del" onClick={() => onRemove(i)} title="移出播放列表">✕</button>
                </div>
              )
            }) : <div className="queue-empty">列表空着，点曲目「▶」或「下一首播放」加进来</div>}
          </div>
        </div>
      )}

      <div className="player" role="region" aria-label="音乐播放器">
        <audio
          ref={audioRef}
          src={track ? api.streamUrl(track.id) : undefined}
          preload="metadata"
          onPlay={() => setPlaying(true)}
          onPause={() => setPlaying(false)}
          onTimeUpdate={(e) => {
            if (dragging || performance.now() < seekLockUntil.current) return
            setTime(e.currentTarget.currentTime)
          }}
          onWaiting={() => setBuffering(true)}
          onPlaying={() => setBuffering(false)}
          onCanPlay={() => setBuffering(false)}
          onSeeked={(e) => {
            seekLockUntil.current = 0
            pendingSeek.current = null
            if (!dragging) setTime(e.currentTarget.currentTime)
          }}
          onLoadedMetadata={(e) => {
            const d = e.currentTarget.duration
            if (Number.isFinite(d) && d > 0) setDuration(d)
            if (pendingSeek.current !== null) {
              try { e.currentTarget.currentTime = pendingSeek.current } catch { /* 忽略 */ }
            }
          }}
          onEnded={() => { if (queueIndex !== null && queueIndex < queue.length - 1) onNext(); else setPlaying(false) }}
          onError={() => {
            setPlaying(false)
            setError('读不到音频：网盘可能未授权或不支持 Range')
          }}
        />
        <button
          className={`pc ${expanded ? 'on' : ''}`}
          disabled={!track}
          onClick={() => setExpanded((v) => !v)}
          title="点击展开封面与滚动歌词"
          aria-label="展开封面与歌词"
        >
          {track && !coverBroken ? (
            <img src={api.coverUrl(track.id)} alt="" onError={() => setCoverBroken(true)} />
          ) : '♪'}
          {track && <span className="pc-expand" aria-hidden="true">↗</span>}
        </button>
        <span className="pt">
          {meta ? (
            <>
              <b title={track!.rel_path}>{meta.title}</b>
              <small>{meta.subtitle || track!.format || '本地曲库'}</small>
            </>
          ) : (
            <>
              <b>尚未播放</b>
              <small>点任意曲目或「从头播放」开始试听</small>
            </>
          )}
        </span>
        <button className="pbtn" disabled={queueIndex === null || queueIndex <= 0} onClick={onPrev} title="上一首">◀◀</button>
        <button className="pbtn play-toggle" disabled={!track} onClick={toggle} title={playing ? '暂停' : '播放'}>
          {playing ? '⏸ 暂停' : '▶ 播放'}
        </button>
        <button className="pbtn" disabled={queueIndex === null || queueIndex >= queue.length - 1} onClick={onNext} title="下一首">▶▶</button>
        <div className="bar-wrap">
          <div className={`bar-lyric ${currentLyric ? 'on' : ''}`} title={currentLyric?.text ?? ''}>
            {buffering ? '♪ 缓冲中…' : currentLyric ? currentLyric.text : parsed.timed ? '♪ 前奏…' : (lyricsRaw ? '纯文本歌词 · 点封面展开' : '♪ 暂无歌词 · 点封面展开')}
          </div>
          <div
            className={`bar ${dragging ? 'dragging' : ''}`}
            onPointerDown={onBarDown}
            onPointerMove={onBarMove}
            onPointerUp={onBarUp}
            onPointerCancel={onBarUp}
            onPointerLeave={onBarLeave}
            title="点击或拖动跳转，悬停查看该位置歌词"
          >
            <div className="bar-track">
              <i style={{ width: `${pct}%` }} />
              {parsed.timed && duration > 0 && parsed.lines.map((l, i) => (
                <s
                  key={`${l.time}-${i}`}
                  className={l.time <= displayTime ? 'past' : ''}
                  style={{ left: `${Math.min(100, (l.time / duration) * 100)}%` }}
                />
              ))}
              <b style={{ left: `${pct}%` }} />
            </div>
            {hoverRatio !== null && duration > 0 && (
              <div className="bar-tip" style={{ left: tipLeft }}>
                <span className="tip-time">{fmtLrcTime(hoverTime)}</span>
                {hoverLyric && <span className="tip-lyric">{hoverLyric.text}</span>}
              </div>
            )}
          </div>
        </div>
        <span className="tm">{fmtClock(displayTime)} / {duration || track?.duration ? fmtClock(duration || track?.duration) : '—:—'}</span>
        <button
          className={`pbtn queue-btn ${showQueue ? 'on' : ''}`}
          onClick={() => setShowQueue((v) => !v)}
          title="播放列表"
        >
          ☰ {queue.length}
        </button>
        <span className="vol" title="音量">
          <button className="pbtn" onClick={() => setVolume((v) => (v ? 0 : 0.85))} style={{ padding: '0 5px', border: 'none' }}>
            {volume ? '♪' : '×'}
          </button>
          <input type="range" min={0} max={1} step={0.01} value={volume} onChange={(e) => setVolume(Number(e.target.value))} />
        </span>
        {error && <span className="perr" title={error}>{error}</span>}
      </div>
    </>
  )
}
