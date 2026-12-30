import { useEffect, useRef, useState } from 'react'
import { api, fmtDuration, type Track } from './api'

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
  hasPrev: boolean
  hasNext: boolean
  onPrev: () => void
  onNext: () => void
}

export function Player({ track, hasPrev, hasNext, onPrev, onNext }: Props) {
  const audioRef = useRef<HTMLAudioElement | null>(null)
  const [playing, setPlaying] = useState(false)
  const [time, setTime] = useState(0)
  const [duration, setDuration] = useState(0)
  const [volume, setVolume] = useState(0.85)
  const [error, setError] = useState('')
  const [coverBroken, setCoverBroken] = useState(false)

  // 切歌：重置状态并自动开播（浏览器允许由点击引发的同位播放）
  useEffect(() => {
    const audio = audioRef.current
    if (!audio) return
    setTime(0)
    setDuration(track?.duration ?? 0)
    setError('')
    setCoverBroken(false)
    if (!track) {
      audio.pause()
      setPlaying(false)
      return
    }
    audio.load()
    audio.play().catch(() => setPlaying(false))
  }, [track?.id])

  useEffect(() => {
    if (audioRef.current) audioRef.current.volume = volume
  }, [volume])

  const toggle = () => {
    const audio = audioRef.current
    if (!audio || !track) return
    if (audio.paused) {
      audio.play().catch((e: Error) => setError(`播放失败：${e.message}`))
    } else {
      audio.pause()
    }
  }

  const seek = (ev: React.MouseEvent<HTMLDivElement>) => {
    const audio = audioRef.current
    if (!audio || !duration || !Number.isFinite(duration)) return
    const rect = ev.currentTarget.getBoundingClientRect()
    const ratio = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width))
    audio.currentTime = ratio * duration
    setTime(audio.currentTime)
  }

  const meta = track ? parseTrackTitle(track) : null
  const pct = duration > 0 ? Math.min(100, (time / duration) * 100) : 0

  return (
    <div className="player" role="region" aria-label="音乐播放器">
      <audio
        ref={audioRef}
        src={track ? api.streamUrl(track.id) : undefined}
        preload="metadata"
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onTimeUpdate={(e) => setTime(e.currentTarget.currentTime)}
        onLoadedMetadata={(e) => {
          const d = e.currentTarget.duration
          if (Number.isFinite(d) && d > 0) setDuration(d)
        }}
        onEnded={() => { if (hasNext) onNext(); else setPlaying(false) }}
        onError={() => {
          setPlaying(false)
          setError('读不到音频：网盘可能未授权或不支持 Range')
        }}
      />
      <span className="pc">
        {track && !coverBroken ? (
          <img src={api.coverUrl(track.id)} alt="" onError={() => setCoverBroken(true)} />
        ) : '♪'}
      </span>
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
      <button className="pbtn" disabled={!hasPrev} onClick={onPrev} title="上一首">◀◀</button>
      <button className="pbtn main" disabled={!track} onClick={toggle} title={playing ? '暂停' : '播放'}>
        {playing ? 'Ⅱ' : '▶'}
      </button>
      <button className="pbtn" disabled={!hasNext} onClick={onNext} title="下一首">▶▶</button>
      <div className="bar" onClick={seek} title="点击跳转播放位置">
        <div className="bar-track">
          <i style={{ width: `${pct}%` }} />
          <b style={{ left: `${pct}%` }} />
        </div>
      </div>
      <span className="tm">{fmtDuration(time)} / {fmtDuration(duration || track?.duration)}</span>
      <span className="vol" title="音量">
        <button className="pbtn" onClick={() => setVolume((v) => (v ? 0 : 0.85))} style={{ padding: '0 5px', border: 'none' }}>
          {volume ? '♪' : '×'}
        </button>
        <input type="range" min={0} max={1} step={0.01} value={volume} onChange={(e) => setVolume(Number(e.target.value))} />
      </span>
      {error && <span className="perr" title={error}>{error}</span>}
    </div>
  )
}
