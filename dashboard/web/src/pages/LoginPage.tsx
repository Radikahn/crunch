import { useState } from 'react'
import { useNavigate, useSearch } from '@tanstack/react-router'
import { useQueryClient } from '@tanstack/react-query'
import { KeyRound } from 'lucide-react'
import { ApiError, postJson } from '../api/client'
import type { Me } from '../api/types'
import { Banner, Button } from '../components/ui'
import { useTheme } from '../lib/theme'

export function LoginPage() {
  useTheme() // applies the stored or system theme on this page too
  const { redirect } = useSearch({ strict: false }) as { redirect?: string }
  const navigate = useNavigate()
  const qc = useQueryClient()
  const [key, setKey] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!key.trim()) return
    setBusy(true)
    setError(null)
    try {
      const me = await postJson<Me>('/api/login', { key: key.trim() })
      qc.setQueryData(['me'], me)
      const target = redirect && redirect.startsWith('/') && !redirect.startsWith('//') ? redirect : '/'
      navigate({ href: target, replace: true })
    } catch (err) {
      setError(
        err instanceof ApiError && err.status === 401
          ? "That key wasn't recognised. Check it against your crunch config (~/.config/crunch/config.toml)."
          : err instanceof Error
            ? err.message
            : 'Login failed',
      )
      setBusy(false)
    }
  }

  return (
    <div className="flex min-h-full items-center justify-center bg-bg px-4 py-10">
      <div className="w-full max-w-[400px]">
        <div className="mb-6 flex items-center justify-center gap-2 text-lg font-bold tracking-[-0.01em]">
          <span className="grid size-7 place-items-center rounded-md bg-accent">
            <span className="size-3 rounded-[3px] bg-accent-text/80" />
          </span>
          crunch
        </div>
        <form onSubmit={submit} className="rounded-xl bg-surface p-6 shadow-card">
          <h1 className="text-xl font-semibold tracking-[-0.01em]">Log in to crunch</h1>
          <p className="mt-1 text-[13px] text-subdued">Use the key from your crunch setup (crk-…).</p>
          <label className="mt-5 block">
            <span className="mb-1.5 block text-[13px] font-[550]">Key</span>
            <div className="relative">
              <KeyRound size={15} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-subdued" />
              <input
                type="password"
                autoComplete="current-password"
                autoFocus
                value={key}
                onChange={(e) => setKey(e.target.value)}
                placeholder="crk-…"
                className="h-9 w-full rounded-lg border border-border-strong bg-surface pl-8 pr-3 font-mono text-[13px] text-text placeholder:font-sans placeholder:text-subdued focus:border-accent-strong focus:outline-none"
              />
            </div>
          </label>
          {error && (
            <div className="mt-4">
              <Banner tone="critical">{error}</Banner>
            </div>
          )}
          <Button type="submit" variant="primary" disabled={busy || !key.trim()} className="mt-5 h-9 w-full">
            {busy ? 'Logging in…' : 'Log in'}
          </Button>
        </form>
        <p className="mt-4 text-center text-xs text-subdued">
          Admins see every engineer's threads. Engineers see their own.
        </p>
      </div>
    </div>
  )
}
