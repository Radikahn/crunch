import type { ReactNode } from 'react'
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import type { DayUsage } from '../api/types'
import { compactNumber, duration, shortDay, usd } from '../lib/format'
import { useCssVars } from '../lib/theme'

const VARS = ['chart-1', 'chart-2', 'chart-grid', 'text-subdued', 'surface', 'border'] as const

function useChartColors() {
  return useCssVars(VARS)
}

export interface Series {
  key: string
  label: string
  color: 'chart-1' | 'chart-2'
}

function Legend({ series }: { series: Series[] }) {
  const c = useChartColors()
  if (series.length < 2) return null
  return (
    <div className="mb-2 flex flex-wrap gap-4 text-xs text-subdued">
      {series.map((s) => (
        <span key={s.key} className="inline-flex items-center gap-1.5">
          <span className="size-2.5 rounded-[3px]" style={{ background: c[s.color] }} />
          {s.label}
        </span>
      ))}
    </div>
  )
}

interface TipProps {
  active?: boolean
  payload?: readonly { dataKey?: unknown; name?: unknown; value?: unknown; color?: string }[]
  label?: unknown
  format: (v: number) => string
}

function TooltipCard({ active, payload, label, format }: TipProps) {
  if (!active || !payload?.length) return null
  return (
    <div className="rounded-lg bg-surface px-3 py-2 text-xs shadow-pop">
      <div className="mb-1 font-semibold">{typeof label === 'string' && /^\d{4}-/.test(label) ? shortDay(label) : String(label ?? '')}</div>
      {payload.map((p) => (
        <div key={String(p.dataKey)} className="flex items-center justify-between gap-4">
          <span className="inline-flex items-center gap-1.5 text-subdued">
            <span className="size-2 rounded-[2px]" style={{ background: p.color }} />
            {String(p.name)}
          </span>
          <span className="tabular font-[550]">{format(Number(p.value))}</span>
        </div>
      ))}
    </div>
  )
}

export const usdAxis = (v: number) => (v >= 1000 ? `$${compactNumber(v)}` : `$${Math.round(v)}`)
const hoursAxis = (v: number) => (v >= 3600 ? `${(v / 3600).toFixed(v >= 36000 ? 0 : 1)}h` : `${Math.round(v / 60)}m`)

function axes(c: Record<string, string>, format: (v: number) => string, days: number) {
  const tick = { fill: c['text-subdued'], fontSize: 12 }
  return [
    <CartesianGrid key="g" vertical={false} stroke={c['chart-grid']} />,
    <XAxis
      key="x"
      dataKey="day"
      tickFormatter={shortDay}
      tick={tick}
      tickLine={false}
      axisLine={{ stroke: c.border }}
      minTickGap={24}
      interval={days > 14 ? 'preserveStartEnd' : 0}
    />,
    <YAxis key="y" tickFormatter={format} tick={tick} tickLine={false} axisLine={false} width={48} />,
  ]
}

function Frame({ series, children, height = 240 }: { series: Series[]; children: ReactNode; height?: number }) {
  return (
    <div>
      <Legend series={series} />
      <div style={{ height }} className="w-full">
        <ResponsiveContainer>{children as React.ReactElement}</ResponsiveContainer>
      </div>
    </div>
  )
}

function TokensTip({ active, payload }: { active?: boolean; payload?: readonly { payload?: unknown }[] }) {
  const d = payload?.[0]?.payload as DayUsage | undefined
  if (!active || !d) return null
  const rows: [string, number][] = [
    ['Input', d.prompt_tokens],
    ['Cached input', d.cached_tokens],
    ['Output', d.completion_tokens],
  ]
  return (
    <div className="rounded-lg bg-surface px-3 py-2 text-xs shadow-pop">
      <div className="mb-1 font-semibold">{shortDay(d.day)}</div>
      <div className="mb-1 flex justify-between gap-6">
        <span className="text-subdued">Total</span>
        <span className="tabular font-semibold">{compactNumber(d.total_tokens)}</span>
      </div>
      {rows.map(([k, v]) => (
        <div key={k} className="flex justify-between gap-6">
          <span className="text-subdued">{k}</span>
          <span className="tabular font-[550]">{compactNumber(v)}</span>
        </div>
      ))}
    </div>
  )
}

/** Total tokens per day. Input is ~30x output, so stacking them hides output; the tooltip carries the split. */
export function TokensAreaChart({ data, height }: { data: DayUsage[]; height?: number }) {
  const c = useChartColors()
  return (
    <Frame series={[{ key: 'total_tokens', label: 'Tokens', color: 'chart-1' }]} height={height}>
      <AreaChart data={data} margin={{ top: 4, right: 4, left: 0, bottom: 0 }}>
        {axes(c, compactNumber, data.length)}
        <Tooltip content={(p) => <TokensTip active={p.active} payload={p.payload} />} cursor={{ stroke: c.border }} />
        <Area
          type="monotone"
          dataKey="total_tokens"
          name="Tokens"
          stroke={c['chart-1']}
          strokeWidth={2}
          fill={c['chart-1']}
          fillOpacity={0.14}
          activeDot={{ r: 4, stroke: c.surface, strokeWidth: 2 }}
          isAnimationActive={false}
        />
      </AreaChart>
    </Frame>
  )
}

export function DayBarChart({
  data,
  dataKey,
  label,
  format,
  axisFormat,
  height,
}: {
  data: DayUsage[]
  dataKey: keyof DayUsage
  label: string
  format: (v: number) => string
  axisFormat?: (v: number) => string
  height?: number
}) {
  const c = useChartColors()
  return (
    <Frame series={[{ key: String(dataKey), label, color: 'chart-1' }]} height={height}>
      <BarChart data={data} margin={{ top: 4, right: 4, left: 0, bottom: 0 }} barCategoryGap="20%">
        {axes(c, axisFormat ?? format, data.length)}
        <Tooltip content={(p) => <TooltipCard active={p.active} payload={p.payload} label={p.label} format={format} />} cursor={{ fill: c['chart-grid'], opacity: 0.6 }} />
        <Bar dataKey={String(dataKey)} name={label} fill={c['chart-1']} radius={[4, 4, 0, 0]} isAnimationActive={false} />
      </BarChart>
    </Frame>
  )
}

export function StackedBarChart({ data, height }: { data: DayUsage[]; height?: number }) {
  const c = useChartColors()
  const rows = data.map((d) => ({ ...d, uncached: Math.max(0, d.prompt_tokens - d.cached_tokens) }))
  const series: Series[] = [
    { key: 'cached_tokens', label: 'Cached input', color: 'chart-1' },
    { key: 'uncached', label: 'Uncached input', color: 'chart-2' },
  ]
  return (
    <Frame series={series} height={height}>
      <BarChart data={rows} margin={{ top: 4, right: 4, left: 0, bottom: 0 }} barCategoryGap="20%">
        {axes(c, compactNumber, data.length)}
        <Tooltip content={(p) => <TooltipCard active={p.active} payload={p.payload} label={p.label} format={compactNumber} />} cursor={{ fill: c['chart-grid'], opacity: 0.6 }} />
        <Bar dataKey="cached_tokens" name="Cached input" stackId="s" fill={c['chart-1']} stroke={c.surface} strokeWidth={1} isAnimationActive={false} />
        <Bar dataKey="uncached" name="Uncached input" stackId="s" fill={c['chart-2']} stroke={c.surface} strokeWidth={1} radius={[4, 4, 0, 0]} isAnimationActive={false} />
      </BarChart>
    </Frame>
  )
}

export function CumulativeSavingsChart({ data, height }: { data: DayUsage[]; height?: number }) {
  const c = useChartColors()
  let run = 0
  const rows = data.map((d) => ({ day: d.day, cumulative: (run += d.net_usd) }))
  return (
    <Frame series={[{ key: 'cumulative', label: 'Cumulative net savings', color: 'chart-1' }]} height={height}>
      <LineChart data={rows} margin={{ top: 4, right: 4, left: 0, bottom: 0 }}>
        {axes(c, usdAxis, data.length)}
        <Tooltip content={(p) => <TooltipCard active={p.active} payload={p.payload} label={p.label} format={usd} />} cursor={{ stroke: c.border }} />
        <Line
          type="monotone"
          dataKey="cumulative"
          name="Cumulative net savings"
          stroke={c['chart-1']}
          strokeWidth={2}
          dot={false}
          activeDot={{ r: 4, stroke: c.surface, strokeWidth: 2 }}
          isAnimationActive={false}
        />
      </LineChart>
    </Frame>
  )
}

export function TimeSplitChart({ data, height }: { data: DayUsage[]; height?: number }) {
  const c = useChartColors()
  const series: Series[] = [
    { key: 'llm_seconds', label: 'Model time', color: 'chart-1' },
    { key: 'tool_seconds', label: 'Tool time', color: 'chart-2' },
  ]
  return (
    <Frame series={series} height={height}>
      <BarChart data={data} margin={{ top: 4, right: 4, left: 0, bottom: 0 }} barCategoryGap="20%">
        {axes(c, hoursAxis, data.length)}
        <Tooltip content={(p) => <TooltipCard active={p.active} payload={p.payload} label={p.label} format={duration} />} cursor={{ fill: c['chart-grid'], opacity: 0.6 }} />
        <Bar dataKey="llm_seconds" name="Model time" stackId="t" fill={c['chart-1']} stroke={c.surface} strokeWidth={1} isAnimationActive={false} />
        <Bar dataKey="tool_seconds" name="Tool time" stackId="t" fill={c['chart-2']} stroke={c.surface} strokeWidth={1} radius={[4, 4, 0, 0]} isAnimationActive={false} />
      </BarChart>
    </Frame>
  )
}

export function Sparkline({ values, height = 36 }: { values: number[]; height?: number }) {
  const c = useChartColors()
  const rows = values.map((v, i) => ({ i, v }))
  if (values.length < 2) return <div style={{ height }} />
  return (
    <div style={{ height }} className="w-full">
      <ResponsiveContainer>
        <AreaChart data={rows} margin={{ top: 2, right: 0, left: 0, bottom: 2 }}>
          <Area type="monotone" dataKey="v" stroke={c['chart-1']} strokeWidth={2} fill={c['chart-1']} fillOpacity={0.14} isAnimationActive={false} />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  )
}
