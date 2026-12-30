/** 主题：light（纸白）/ dark（深褐纸面），存 localStorage；默认纸白。 */
import { useEffect, useState } from 'react'

export type Theme = 'dark' | 'light'

const KEY = 'tunetag.theme'

export function readTheme(): Theme {
  try {
    const saved = localStorage.getItem(KEY)
    if (saved === 'dark' || saved === 'light') return saved
  } catch {
    /* 隐私模式下 localStorage 可能抛错，忽略 */
  }
  return 'light'
}

export function applyTheme(theme: Theme) {
  document.documentElement.dataset.theme = theme
  try {
    localStorage.setItem(KEY, theme)
  } catch {
    /* 存不下就算了，本次会话仍然生效 */
  }
}

/** 首屏前调用一次，避免先闪一下深色再切浅色。 */
export function initTheme(): Theme {
  const theme = readTheme()
  document.documentElement.dataset.theme = theme
  return theme
}

export function useTheme(): [Theme, () => void] {
  const [theme, setTheme] = useState<Theme>(() => readTheme())
  useEffect(() => {
    applyTheme(theme)
  }, [theme])
  return [theme, () => setTheme((t) => (t === 'dark' ? 'light' : 'dark'))]
}
