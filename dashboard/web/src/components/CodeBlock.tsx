import { Highlight, themes } from 'prism-react-renderer'
import { cx } from './ui'
import { useResolvedTheme } from '../lib/theme'

export function CodeBlock({
  code,
  language = 'text',
  lineNumbers,
  className,
  maxHeight = 400,
}: {
  code: string
  language?: string
  lineNumbers?: boolean
  className?: string
  maxHeight?: number | 'none'
}) {
  const mode = useResolvedTheme()
  const theme = mode === 'dark' ? themes.vsDark : themes.github
  return (
    <Highlight code={code.replace(/\n$/, '')} language={language} theme={theme}>
      {({ tokens, getLineProps, getTokenProps }) => (
        <pre
          className={cx('overflow-auto rounded-lg bg-code p-3 font-mono text-xs leading-5', className)}
          style={{ maxHeight: maxHeight === 'none' ? undefined : maxHeight }}
        >
          {tokens.map((line, i) => {
            const { key: _k, ...lineProps } = getLineProps({ line, key: i }) as Record<string, unknown>
            void _k
            return (
              <div key={i} {...lineProps} className="table-row">
                {lineNumbers && (
                  <span className="table-cell select-none pr-4 text-right text-disabled tabular">{i + 1}</span>
                )}
                <span className="table-cell whitespace-pre">
                  {line.map((token, j) => {
                    const { key: _tk, ...tokenProps } = getTokenProps({ token, key: j }) as Record<string, unknown>
                    void _tk
                    return <span key={j} {...tokenProps} />
                  })}
                </span>
              </div>
            )
          })}
        </pre>
      )}
    </Highlight>
  )
}

/** Plain monospace output (tool results, logs): no highlighting, keeps it fast for big outputs. */
export function Output({ text, className, maxHeight = 400 }: { text: string; className?: string; maxHeight?: number }) {
  return (
    <pre
      className={cx('overflow-auto whitespace-pre rounded-lg bg-code p-3 font-mono text-xs leading-5 text-text', className)}
      style={{ maxHeight }}
    >
      {text}
    </pre>
  )
}
