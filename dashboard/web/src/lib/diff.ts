export type LineType = 'add' | 'del' | 'ctx'

export interface DiffLine {
  type: LineType
  oldNo: number | null
  newNo: number | null
  text: string
}

export interface Hunk {
  header: string
  lines: DiffLine[]
}

export interface FileDiff {
  oldPath: string
  newPath: string
  status: 'added' | 'deleted' | 'modified' | 'renamed'
  additions: number
  deletions: number
  hunks: Hunk[]
}

const strip = (p: string) => p.replace(/^[ab]\//, '').split('\t')[0]

export function displayPath(f: FileDiff): string {
  return f.status === 'deleted' ? f.oldPath : f.newPath
}

export function parseUnifiedDiff(text: string): FileDiff[] {
  const files: FileDiff[] = []
  let file: FileDiff | null = null
  let hunk: Hunk | null = null
  let oldNo = 0
  let newNo = 0

  const start = (oldPath = '', newPath = '') => {
    file = { oldPath, newPath, status: 'modified', additions: 0, deletions: 0, hunks: [] }
    files.push(file)
    hunk = null
  }

  for (const line of text.split('\n')) {
    if (line.startsWith('diff --git ')) {
      const m = /^diff --git a\/(.+) b\/(.+)$/.exec(line)
      start(m?.[1] ?? '', m?.[2] ?? '')
      continue
    }
    if (line.startsWith('--- ') && (!file || hunk)) start()
    const f = file as FileDiff | null
    if (!f) continue
    if (!hunk) {
      if (line.startsWith('new file mode')) f.status = 'added'
      else if (line.startsWith('deleted file mode')) f.status = 'deleted'
      else if (line.startsWith('rename from ')) {
        f.status = 'renamed'
        f.oldPath = line.slice(12)
      } else if (line.startsWith('rename to ')) f.newPath = line.slice(10)
      else if (line.startsWith('--- ')) {
        const p = line.slice(4)
        if (p === '/dev/null') f.status = 'added'
        else f.oldPath = strip(p)
      } else if (line.startsWith('+++ ')) {
        const p = line.slice(4)
        if (p === '/dev/null') f.status = 'deleted'
        else f.newPath = strip(p)
      }
    }
    const h = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line)
    if (h) {
      hunk = { header: line, lines: [] }
      f.hunks.push(hunk)
      oldNo = Number(h[1])
      newNo = Number(h[2])
      continue
    }
    const cur = hunk as Hunk | null
    if (!cur) continue
    if (line.startsWith('+')) {
      cur.lines.push({ type: 'add', oldNo: null, newNo: newNo++, text: line.slice(1) })
      f.additions++
    } else if (line.startsWith('-')) {
      cur.lines.push({ type: 'del', oldNo: oldNo++, newNo: null, text: line.slice(1) })
      f.deletions++
    } else if (line.startsWith(' ')) {
      cur.lines.push({ type: 'ctx', oldNo: oldNo++, newNo: newNo++, text: line.slice(1) })
    }
  }
  for (const f of files) {
    if (!f.oldPath) f.oldPath = f.newPath
    if (!f.newPath) f.newPath = f.oldPath
  }
  return files
}
