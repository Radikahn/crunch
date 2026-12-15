import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Link, useNavigate, useRouterState } from '@tanstack/react-router'
import { useQueryClient } from '@tanstack/react-query'
import { ChartColumn, House, ListTree, LogOut, Menu, Monitor, Moon, Search, Sun, Users, X } from 'lucide-react'
import { postJson } from '../api/client'
import { useMe } from '../api/queries'
import { useTheme, type ThemeChoice } from '../lib/theme'
import { Avatar, Badge, cx } from './ui'

function Logo() {
  return (
    <Link to="/" className="flex items-center gap-2 text-[15px] font-bold tracking-[-0.01em] text-white">
      <span className="grid size-6 place-items-center rounded-md bg-accent">
        <span className="size-2.5 rounded-[3px] bg-accent-text/80" />
      </span>
      crunch
    </Link>
  )
}

function ThemeToggle() {
  const [choice, setChoice] = useTheme()
  const options: { value: ThemeChoice; icon: ReactNode; label: string }[] = [
    { value: 'light', icon: <Sun size={15} />, label: 'Light' },
    { value: 'dark', icon: <Moon size={15} />, label: 'Dark' },
    { value: 'system', icon: <Monitor size={15} />, label: 'System' },
  ]
  return (
    <div role="radiogroup" aria-label="Theme" className="flex rounded-lg bg-topbar-field p-0.5">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="radio"
          aria-checked={choice === o.value}
          aria-label={o.label}
          title={o.label}
          onClick={() => setChoice(o.value)}
          className={cx(
            'grid size-7 place-items-center rounded-md transition',
            choice === o.value ? 'bg-white/15 text-white' : 'text-white/55 hover:text-white',
          )}
        >
          {o.icon}
        </button>
      ))}
    </div>
  )
}

function UserMenu() {
  const { data: me } = useMe()
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  const qc = useQueryClient()
  const navigate = useNavigate()
  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent) => !ref.current?.contains(e.target as Node) && setOpen(false)
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [open])
  if (!me) return null
  const logout = async () => {
    try {
      await postJson('/api/logout', {})
    } finally {
      qc.clear()
      navigate({ to: '/login', search: { redirect: undefined } })
    }
  }
  return (
    <div className="relative" ref={ref}>
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-haspopup="menu"
        aria-expanded={open}
        className="flex items-center gap-2 rounded-lg p-1 pr-2 text-topbar-text hover:bg-white/10"
      >
        <Avatar name={me.user} size={26} />
        <span className="hidden text-[13px] font-[550] sm:inline">{me.user}</span>
      </button>
      {open && (
        <div role="menu" className="absolute right-0 top-11 z-40 w-56 rounded-xl bg-surface p-1.5 text-text shadow-pop">
          <div className="flex items-center gap-2.5 px-2 py-2">
            <Avatar name={me.user} size={32} />
            <div className="min-w-0">
              <div className="truncate font-semibold">{me.user}</div>
              <div className="mt-0.5">
                {me.admin ? <Badge tone="accent">Admin</Badge> : <span className="text-xs text-subdued">Engineer</span>}
              </div>
            </div>
          </div>
          <div className="my-1 h-px bg-border" />
          <button
            type="button"
            role="menuitem"
            onClick={logout}
            className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-surface-hover"
          >
            <LogOut size={15} className="text-subdued" /> Log out
          </button>
        </div>
      )}
    </div>
  )
}

function TopSearch() {
  const navigate = useNavigate()
  const [q, setQ] = useState('')
  return (
    <form
      role="search"
      onSubmit={(e) => {
        e.preventDefault()
        navigate({ to: '/threads', search: { q: q.trim() || undefined, tab: 'all' } })
      }}
      className="relative mx-auto hidden w-full max-w-[480px] md:block"
    >
      <Search size={15} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-white/50" />
      <input
        value={q}
        onChange={(e) => setQ(e.target.value)}
        placeholder="Search threads"
        aria-label="Search threads"
        className="h-8 w-full rounded-lg border border-white/10 bg-topbar-field pl-8 pr-3 text-[13px] text-white placeholder:text-white/45 focus:border-accent-strong focus:outline-none"
      />
    </form>
  )
}

const NAV = [
  { to: '/', label: 'Home', icon: House, exact: true },
  { to: '/threads', label: 'Threads', icon: ListTree },
  { to: '/usage', label: 'Usage', icon: ChartColumn },
  { to: '/users', label: 'Users', icon: Users, admin: true },
] as const

function Nav({ onNavigate }: { onNavigate?: () => void }) {
  const { data: me } = useMe()
  const path = useRouterState({ select: (s) => s.location.pathname })
  return (
    <nav aria-label="Main" className="flex flex-col gap-0.5 p-3">
      {NAV.filter((n) => !('admin' in n) || me?.admin).map((n) => {
        const active = 'exact' in n ? path === n.to : path.startsWith(n.to)
        const Icon = n.icon
        return (
          <Link
            key={n.to}
            to={n.to}
            onClick={onNavigate}
            aria-current={active ? 'page' : undefined}
            className={cx(
              'flex h-8 items-center gap-2.5 rounded-lg px-2.5 text-[13px] transition',
              active ? 'bg-nav-active font-semibold text-text shadow-card' : 'font-[550] text-subdued hover:bg-surface-pressed hover:text-text',
            )}
          >
            <Icon size={16} className={active ? 'text-accent-strong' : undefined} />
            {n.label}
          </Link>
        )
      })}
    </nav>
  )
}

export function AppShell({ children }: { children: ReactNode }) {
  const [drawer, setDrawer] = useState(false)
  const path = useRouterState({ select: (s) => s.location.pathname })
  useEffect(() => setDrawer(false), [path])
  return (
    <div className="flex h-full flex-col">
      <header className="sticky top-0 z-30 flex h-14 shrink-0 items-center gap-3 bg-topbar px-3 md:px-4">
        <button
          type="button"
          onClick={() => setDrawer(true)}
          aria-label="Open navigation"
          className="grid size-8 place-items-center rounded-lg text-white/80 hover:bg-white/10 md:hidden"
        >
          <Menu size={18} />
        </button>
        <div className="shrink-0 md:w-[216px]">
          <Logo />
        </div>
        <TopSearch />
        <div className="ml-auto flex shrink-0 items-center gap-1.5 sm:gap-2">
          <ThemeToggle />
          <UserMenu />
        </div>
      </header>
      <div className="flex min-h-0 flex-1">
        <aside className="hidden w-60 shrink-0 overflow-y-auto bg-nav md:block">
          <Nav />
        </aside>
        {drawer && (
          <div className="fixed inset-0 z-40 md:hidden" role="dialog" aria-modal="true" aria-label="Navigation">
            <div className="absolute inset-0 bg-black/40" onClick={() => setDrawer(false)} />
            <aside className="absolute inset-y-0 left-0 w-64 bg-nav shadow-pop">
              <div className="flex h-14 items-center justify-between bg-topbar px-3">
                <Logo />
                <button
                  type="button"
                  onClick={() => setDrawer(false)}
                  aria-label="Close navigation"
                  className="grid size-8 place-items-center rounded-lg text-white/80 hover:bg-white/10"
                >
                  <X size={18} />
                </button>
              </div>
              <Nav onNavigate={() => setDrawer(false)} />
            </aside>
          </div>
        )}
        <main className="min-w-0 flex-1 overflow-y-auto">{children}</main>
      </div>
    </div>
  )
}
