import type { ButtonHTMLAttributes, ReactNode } from 'react'
import { Link } from '@tanstack/react-router'
import { ChevronLeft, CircleAlert, CircleCheck, Info, TriangleAlert, X } from 'lucide-react'
import type { ThreadState } from '../api/types'

export function cx(...parts: (string | false | null | undefined)[]): string {
  return parts.filter(Boolean).join(' ')
}

// ---- layout -------------------------------------------------------------------------------------------------

export function Page({
  title,
  subtitle,
  back,
  badges,
  actions,
  children,
}: {
  title: ReactNode
  subtitle?: ReactNode
  back?: { to: string; label: string }
  badges?: ReactNode
  actions?: ReactNode
  children: ReactNode
}) {
  return (
    <div className="mx-auto w-full max-w-[1200px] px-4 py-5 md:px-6 md:py-6">
      <div className="mb-5 flex flex-wrap items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-2">
          {back && (
            <Link
              to={back.to}
              aria-label={back.label}
              className="mt-0.5 grid size-7 shrink-0 place-items-center rounded-lg text-subdued transition hover:bg-surface-pressed hover:text-text"
            >
              <ChevronLeft size={18} />
            </Link>
          )}
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="truncate text-xl font-semibold leading-7 tracking-[-0.01em]">{title}</h1>
              {badges}
            </div>
            {subtitle && <div className="mt-0.5 truncate text-[13px] text-subdued">{subtitle}</div>}
          </div>
        </div>
        {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
      </div>
      {children}
    </div>
  )
}

export function Card({
  title,
  actions,
  children,
  className,
  flush,
}: {
  title?: ReactNode
  actions?: ReactNode
  children: ReactNode
  className?: string
  flush?: boolean
}) {
  return (
    <section className={cx('min-w-0 rounded-xl bg-surface shadow-card', className)}>
      {(title || actions) && (
        <header className="flex min-h-12 flex-wrap items-center justify-between gap-2 px-4 pt-3">
          {title && <h2 className="text-sm font-semibold">{title}</h2>}
          {actions}
        </header>
      )}
      <div className={flush ? 'pb-1' : 'p-4'}>{children}</div>
    </section>
  )
}

// ---- controls -----------------------------------------------------------------------------------------------

type ButtonVariant = 'primary' | 'secondary' | 'plain' | 'tertiary'

export function Button({
  variant = 'secondary',
  size = 'md',
  className,
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: ButtonVariant; size?: 'sm' | 'md' }) {
  return (
    <button
      type="button"
      {...props}
      className={cx(
        'inline-flex select-none items-center justify-center gap-1.5 whitespace-nowrap rounded-lg font-[550] transition-colors disabled:cursor-not-allowed disabled:opacity-50',
        size === 'sm' ? 'h-7 px-2.5 text-xs' : 'h-8 px-3 text-[13px]',
        variant === 'primary' && 'bg-accent text-accent-text shadow-button hover:bg-accent-hover',
        variant === 'secondary' &&
          'bg-surface text-text shadow-[0_0_0_1px_var(--border-strong),inset_0_-1px_0_var(--border)] hover:bg-surface-hover active:bg-surface-pressed',
        variant === 'tertiary' && 'text-text hover:bg-surface-pressed',
        variant === 'plain' && 'px-1 text-accent-strong hover:underline',
        className,
      )}
    />
  )
}

export function SegmentedControl<T extends string | number>({
  value,
  options,
  onChange,
  label,
}: {
  value: T
  options: { value: T; label: ReactNode }[]
  onChange: (v: T) => void
  label: string
}) {
  return (
    <div role="radiogroup" aria-label={label} className="inline-flex rounded-lg bg-surface-pressed p-0.5">
      {options.map((o) => (
        <button
          key={String(o.value)}
          type="button"
          role="radio"
          aria-checked={o.value === value}
          onClick={() => onChange(o.value)}
          className={cx(
            'h-7 rounded-[7px] px-2.5 text-xs font-[550] transition',
            o.value === value ? 'bg-surface text-text shadow-card' : 'text-subdued hover:text-text',
          )}
        >
          {o.label}
        </button>
      ))}
    </div>
  )
}

export function Tabs<T extends string>({
  value,
  tabs,
  onChange,
}: {
  value: T
  tabs: { id: T; label: ReactNode }[]
  onChange: (id: T) => void
}) {
  return (
    <div role="tablist" className="flex gap-1 overflow-x-auto border-b border-border px-2">
      {tabs.map((t) => (
        <button
          key={t.id}
          role="tab"
          type="button"
          aria-selected={t.id === value}
          onClick={() => onChange(t.id)}
          className={cx(
            'relative h-10 shrink-0 rounded-t-lg px-3 text-[13px] font-[550] transition',
            t.id === value ? 'text-text' : 'text-subdued hover:text-text',
          )}
        >
          {t.label}
          {t.id === value && <span className="absolute inset-x-2 -bottom-px h-0.5 rounded-full bg-accent-strong" />}
        </button>
      ))}
    </div>
  )
}

export function TextField({
  value,
  onChange,
  placeholder,
  icon,
  label,
  className,
}: {
  value: string
  onChange: (v: string) => void
  placeholder?: string
  icon?: ReactNode
  label: string
  className?: string
}) {
  return (
    <label className={cx('relative flex items-center', className)}>
      <span className="sr-only">{label}</span>
      {icon && <span className="pointer-events-none absolute left-2.5 text-subdued">{icon}</span>}
      <input
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className={cx(
          'h-8 w-full rounded-lg border border-border-strong bg-surface text-[13px] text-text placeholder:text-subdued focus:border-accent-strong focus:outline-none',
          icon ? 'pl-8 pr-2.5' : 'px-2.5',
        )}
      />
    </label>
  )
}

export function Select({
  value,
  onChange,
  options,
  label,
}: {
  value: string
  onChange: (v: string) => void
  options: { value: string; label: string }[]
  label: string
}) {
  return (
    <label className="inline-flex items-center">
      <span className="sr-only">{label}</span>
      <select
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="h-8 rounded-lg border border-border-strong bg-surface px-2.5 pr-7 text-[13px] text-text focus:border-accent-strong focus:outline-none"
      >
        {options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
    </label>
  )
}

export function Switch({ checked, onChange, label }: { checked: boolean; onChange: (v: boolean) => void; label: string }) {
  return (
    <label className="inline-flex cursor-pointer select-none items-center gap-2 text-[13px]">
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        onClick={() => onChange(!checked)}
        className={cx(
          'relative h-5 w-8 shrink-0 rounded-full transition-colors',
          checked ? 'bg-accent-strong' : 'bg-border-strong',
        )}
      >
        <span
          className={cx(
            'absolute left-0 top-0.5 size-4 rounded-full bg-white shadow transition-transform',
            checked ? 'translate-x-3.5' : 'translate-x-0.5',
          )}
        />
      </button>
      {label}
    </label>
  )
}

// ---- status -------------------------------------------------------------------------------------------------

export type Tone = 'success' | 'warning' | 'critical' | 'info' | 'neutral' | 'accent'

const TONES: Record<Tone, string> = {
  success: 'bg-success-bg text-success-text',
  warning: 'bg-warning-bg text-warning-text',
  critical: 'bg-critical-bg text-critical-text',
  info: 'bg-info-bg text-info-text',
  neutral: 'bg-surface-pressed text-subdued',
  accent: 'bg-accent-subtle text-accent-strong',
}

export function Badge({ tone = 'neutral', children, dot }: { tone?: Tone; children: ReactNode; dot?: boolean }) {
  return (
    <span className={cx('inline-flex h-5 shrink-0 items-center gap-1.5 rounded-lg px-2 text-xs font-[550]', TONES[tone])}>
      {dot && <span className="pulse-dot size-1.5 rounded-full bg-current" />}
      {children}
    </span>
  )
}

// 'closed' is display-only: the dashboard shows it once a thread's sandbox is gone.
const STATE: Record<ThreadState | 'closed', { tone: Tone; label: string }> = {
  planning: { tone: 'info', label: 'Planning' },
  awaiting_approval: { tone: 'warning', label: 'Awaiting approval' },
  coding: { tone: 'accent', label: 'Coding' },
  done: { tone: 'success', label: 'Done' },
  failed: { tone: 'critical', label: 'Failed' },
  cancelled: { tone: 'neutral', label: 'Cancelled' },
  idle: { tone: 'neutral', label: 'Idle' },
  closed: { tone: 'neutral', label: 'Closed' },
}

export const stateLabel = (s: string) => STATE[s as keyof typeof STATE]?.label ?? s

export function StateBadge({ state }: { state: string }) {
  const s = STATE[state as keyof typeof STATE] ?? { tone: 'neutral' as Tone, label: state }
  return (
    <Badge tone={s.tone} dot={state === 'coding' || state === 'planning'}>
      {s.label}
    </Badge>
  )
}

export function Banner({
  tone = 'info',
  title,
  children,
  onDismiss,
}: {
  tone?: 'info' | 'warning' | 'critical' | 'success'
  title?: ReactNode
  children?: ReactNode
  onDismiss?: () => void
}) {
  const Icon = { info: Info, warning: TriangleAlert, critical: CircleAlert, success: CircleCheck }[tone]
  return (
    <div role={tone === 'critical' ? 'alert' : 'status'} className={cx('flex gap-2.5 rounded-xl p-3', TONES[tone])}>
      <Icon size={18} className="mt-px shrink-0" />
      <div className="min-w-0 flex-1 text-[13px]">
        {title && <div className="font-semibold">{title}</div>}
        {children && <div className="break-words">{children}</div>}
      </div>
      {onDismiss && (
        <button type="button" onClick={onDismiss} aria-label="Dismiss" className="shrink-0 opacity-70 hover:opacity-100">
          <X size={16} />
        </button>
      )}
    </div>
  )
}

export function EmptyState({ icon, title, children }: { icon?: ReactNode; title: ReactNode; children?: ReactNode }) {
  return (
    <div className="flex flex-col items-center px-6 py-12 text-center">
      {icon && <div className="mb-3 grid size-12 place-items-center rounded-full bg-accent-subtle text-accent-strong">{icon}</div>}
      <div className="text-sm font-semibold">{title}</div>
      {children && <div className="mt-1 max-w-sm text-[13px] text-subdued">{children}</div>}
    </div>
  )
}

export function Skeleton({ className }: { className?: string }) {
  return <div className={cx('animate-pulse rounded-lg bg-surface-pressed', className)} />
}

export function KpiCard({
  label,
  value,
  detail,
  emphasis,
  loading,
}: {
  label: string
  value: ReactNode
  detail?: ReactNode
  emphasis?: boolean
  loading?: boolean
}) {
  return (
    <div className="min-w-0 rounded-xl bg-surface p-4 shadow-card">
      <div className="truncate text-[13px] text-subdued">{label}</div>
      {loading ? (
        <Skeleton className="mt-2 h-7 w-24" />
      ) : (
        <div className={cx('tabular mt-1 truncate text-2xl font-semibold tracking-[-0.02em]', emphasis && 'text-accent-strong')}>
          {value}
        </div>
      )}
      {detail && !loading && <div className="tabular mt-0.5 truncate text-xs text-subdued">{detail}</div>}
    </div>
  )
}

export function Avatar({ name, size = 28 }: { name: string; size?: number }) {
  return (
    <span
      aria-hidden
      style={{ width: size, height: size, fontSize: size * 0.4 }}
      className="grid shrink-0 place-items-center rounded-full bg-accent-subtle font-semibold text-accent-strong"
    >
      {name.slice(0, 2).toUpperCase()}
    </span>
  )
}

export function ErrorBanner({ error }: { error: unknown }) {
  if (!error) return null
  return <Banner tone="critical" title="Couldn't load this">{error instanceof Error ? error.message : String(error)}</Banner>
}
