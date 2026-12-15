import type { ListField, Usage } from '../api/types'

export function compactNumber(n: number): string {
  const abs = Math.abs(n)
  if (abs < 1000) return String(Math.round(n))
  const units: [number, string][] = [
    [1e12, 'T'],
    [1e9, 'B'],
    [1e6, 'M'],
    [1e3, 'k'],
  ]
  for (const [size, suffix] of units) {
    if (abs >= size) {
      const v = n / size
      const s = Math.abs(v) >= 100 ? Math.round(v).toString() : v.toFixed(1).replace(/\.0$/, '')
      return s + suffix
    }
  }
  return String(n)
}

export function integer(n: number): string {
  return Math.round(n).toLocaleString('en-US')
}

export function usd(n: number): string {
  if (n < 0) return `-${usd(-n)}`
  if (Math.abs(n) >= 1000) return `$${compactNumber(n)}`
  return `$${n.toFixed(2)}`
}

export function percent(part: number, whole: number): string {
  if (!whole) return '0%'
  const p = (part / whole) * 100
  return `${p >= 10 || p === 0 ? Math.round(p) : p.toFixed(1)}%`
}

export function relativeTime(ts: number, now: number = Date.now() / 1000): string {
  const s = Math.max(0, now - ts)
  if (s < 45) return 'just now'
  if (s < 3600) return `${Math.round(s / 60)} min ago`
  if (s < 86400) return `${Math.round(s / 3600)} h ago`
  return `${Math.round(s / 86400)} d ago`
}

export function duration(seconds: number): string {
  if (seconds < 1) return `${Math.round(seconds * 1000)} ms`
  if (seconds < 60) return `${seconds.toFixed(1)} s`
  const total = Math.round(seconds)
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  if (h) return `${h}h ${String(m).padStart(2, '0')}m`
  return `${m}m ${String(s).padStart(2, '0')}s`
}

export function clock(ts: number): string {
  return new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

export function dateTime(ts: number): string {
  return new Date(ts * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })
}

export function shortDay(day: string): string {
  return new Date(`${day}T00:00:00Z`).toLocaleDateString([], { month: 'short', day: 'numeric', timeZone: 'UTC' })
}

export function basename(label: string): string {
  const parts = label.replace(/\/+$/, '').split('/')
  return parts[parts.length - 1] || label
}

export function initials(name: string): string {
  return name.slice(0, 2).toUpperCase()
}

export function tokensPerSecond(u: Usage): number {
  return u.llm_seconds > 0 ? u.completion_tokens / u.llm_seconds : 0
}

/** The model sometimes sends a list field as one string; split it into items instead of characters. */
export function asList(v: ListField): string[] {
  if (!v) return []
  if (Array.isArray(v)) return v.map(String).filter((x) => x.trim())
  return v
    .split('\n')
    .map((line) => line.trim().replace(/^([-*•]|\d+[.)])\s+/, ''))
    .filter(Boolean)
}
