import { useEffect, useMemo, useState } from 'react'
import { Eye, FileCode, GitCompare } from 'lucide-react'
import { useDiff, useFile } from '../../api/queries'
import { CodeBlock } from '../../components/CodeBlock'
import { Sheet } from '../../components/Sheet'
import { Badge, Button, cx, EmptyState, ErrorBanner, Skeleton } from '../../components/ui'
import { displayPath, parseUnifiedDiff, type FileDiff } from '../../lib/diff'
import { languageFor } from '../../lib/timeline'

const STATUS_TONE = { added: 'success', deleted: 'critical', renamed: 'info', modified: 'neutral' } as const

function FileDiffView({ file }: { file: FileDiff }) {
  return (
    <div className="overflow-x-auto rounded-lg border border-border">
      <table className="w-full border-collapse font-mono text-xs leading-5">
        <tbody>
          {file.hunks.map((h, hi) => (
            <HunkRows key={hi} header={h.header} lines={h.lines} />
          ))}
        </tbody>
      </table>
    </div>
  )
}

function HunkRows({ header, lines }: { header: string; lines: FileDiff['hunks'][number]['lines'] }) {
  return (
    <>
      <tr className="bg-info-bg/60 text-info-text">
        <td colSpan={3} className="whitespace-pre px-3 py-1">{header}</td>
      </tr>
      {lines.map((l, i) => (
        <tr key={i} className={l.type === 'add' ? 'bg-diff-add' : l.type === 'del' ? 'bg-diff-del' : undefined}>
          <td className={cx('w-10 select-none px-2 text-right text-disabled tabular', l.type === 'del' && 'bg-diff-del-gutter')}>{l.oldNo ?? ''}</td>
          <td className={cx('w-10 select-none px-2 text-right text-disabled tabular', l.type === 'add' && 'bg-diff-add-gutter')}>{l.newNo ?? ''}</td>
          <td className="whitespace-pre px-3">
            <span className="mr-2 select-none text-subdued">{l.type === 'add' ? '+' : l.type === 'del' ? '-' : ' '}</span>
            {l.text}
          </td>
        </tr>
      ))}
    </>
  )
}

export function Changes({ sessionId, closed = false }: { sessionId: string; closed?: boolean }) {
  // Once the thread is closed its sandbox is gone: show the last diff we fetched, if any.
  const diff = useDiff(sessionId, !closed)
  const files = useMemo(() => parseUnifiedDiff(diff.data ?? ''), [diff.data])
  const [selected, setSelected] = useState<string | null>(null)
  const [viewing, setViewing] = useState<string | null>(null)
  const file = useFile(sessionId, viewing)
  const current = files.find((f) => displayPath(f) === selected) ?? files[0]

  useEffect(() => {
    if (selected && !files.some((f) => displayPath(f) === selected)) setSelected(null)
  }, [files, selected])

  if (closed && diff.data === undefined)
    return (
      <EmptyState icon={<GitCompare size={22} />} title="Changes are no longer available">
        The thread closed before its changes were loaded here.
      </EmptyState>
    )
  if (diff.isPending) return <Skeleton className="m-4 h-64" />
  if (diff.error && diff.data === undefined) return <div className="p-4"><ErrorBanner error={diff.error} /></div>
  if (!files.length)
    return (
      <EmptyState icon={<GitCompare size={22} />} title="No changes yet">
        The model's edits in its sandbox show up here as a diff against the worktree Claude synced.
      </EmptyState>
    )

  const adds = files.reduce((n, f) => n + f.additions, 0)
  const dels = files.reduce((n, f) => n + f.deletions, 0)
  return (
    <div className="grid gap-4 p-4 lg:grid-cols-[240px_minmax(0,1fr)]">
      <div className="min-w-0">
        <div className="mb-2 text-xs text-subdued tabular">
          {files.length} files · <span className="text-success-text">+{adds}</span> <span className="text-critical-text">−{dels}</span>
        </div>
        <ul className="space-y-0.5">
          {files.map((f) => {
            const path = displayPath(f)
            const active = current && displayPath(current) === path
            return (
              <li key={path}>
                <button
                  type="button"
                  onClick={() => setSelected(path)}
                  className={cx(
                    'flex w-full min-w-0 items-center gap-2 rounded-lg px-2 py-1.5 text-left',
                    active ? 'bg-surface-pressed font-[550]' : 'hover:bg-surface-hover',
                  )}
                >
                  <FileCode size={14} className="shrink-0 text-subdued" />
                  <span className="min-w-0 flex-1 truncate font-mono text-xs" title={path}>{path}</span>
                  <span className="tabular shrink-0 text-[11px]">
                    <span className="text-success-text">+{f.additions}</span>{' '}
                    <span className="text-critical-text">−{f.deletions}</span>
                  </span>
                </button>
              </li>
            )
          })}
        </ul>
      </div>
      {current && (
        <div className="min-w-0">
          <div className="mb-2 flex flex-wrap items-center gap-2">
            <span className="min-w-0 truncate font-mono text-[13px] font-semibold">{displayPath(current)}</span>
            <Badge tone={STATUS_TONE[current.status]}>{current.status[0].toUpperCase() + current.status.slice(1)}</Badge>
            {closed && <span className="ml-auto text-xs text-subdued">Last diff before the thread closed</span>}
            {current.status !== 'deleted' && !closed && (
              <Button size="sm" className="ml-auto" onClick={() => setViewing(displayPath(current))}>
                <Eye size={14} /> View file
              </Button>
            )}
          </div>
          <FileDiffView file={current} />
        </div>
      )}
      <Sheet open={!!viewing} onClose={() => setViewing(null)} title={<span className="font-mono">{viewing}</span>}>
        {file.isPending ? (
          <Skeleton className="h-96" />
        ) : file.error ? (
          <ErrorBanner error={file.error} />
        ) : file.data ? (
          <CodeBlock code={file.data.content} language={languageFor(file.data.path)} lineNumbers maxHeight="none" />
        ) : null}
      </Sheet>
    </div>
  )
}
