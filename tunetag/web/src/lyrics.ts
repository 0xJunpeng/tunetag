export type LyricLine = { time: number; text: string }

export type ParsedLyrics = {
  lines: LyricLine[]
  /** LRC 带时间轴可同步滚动；纯文本只能整段显示。 */
  timed: boolean
  raw: string
}

const TIME_TAG = /\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]/g

/** 兼容 LRC（[mm:ss.xx] / [mm:ss:xx] / 多时间戳同行），没有时间轴时按纯文本处理。 */
export function parseLyrics(raw: string | null | undefined): ParsedLyrics {
  const text = (raw ?? '').replace(/\r\n?/g, '\n').trim()
  if (!text) return { lines: [], timed: false, raw: '' }

  const offsetMatch = text.match(/\[offset:([+-]?\d+)\]/i)
  const offset = offsetMatch ? Number(offsetMatch[1]) / 1000 : 0
  const lines: LyricLine[] = []
  for (const row of text.split('\n')) {
    const tags = [...row.matchAll(TIME_TAG)]
    if (!tags.length) continue
    const content = row.replace(TIME_TAG, '').trim()
    if (!content) continue
    for (const tag of tags) {
      const min = Number(tag[1])
      const sec = Number(tag[2])
      const fracRaw = tag[3]
      const frac = fracRaw
        ? Number(fracRaw.padEnd(3, '0')) / (fracRaw.length === 1 ? 10 : 100)
        : 0
      lines.push({ time: Math.max(0, min * 60 + sec + frac - offset), text: content })
    }
  }
  if (!lines.length) return { lines: [], timed: false, raw: text }

  lines.sort((a, b) => a.time - b.time)
  const dedup = lines.filter((l, i) => i === 0 || Math.abs(l.time - lines[i - 1].time) > 0.001)
  return { lines: dedup, timed: true, raw: text }
}

/** 二分找当前时间对应的歌词行，返回 -1 表示还没开始。 */
export function activeLyricIndex(lines: LyricLine[], time: number): number {
  if (!lines.length) return -1
  let lo = 0
  let hi = lines.length - 1
  let ans = -1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (lines[mid].time <= time + 0.08) {
      ans = mid
      lo = mid + 1
    } else {
      hi = mid - 1
    }
  }
  return ans
}

export function fmtLrcTime(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}
