import { useEffect, useRef, useState } from 'react'
import type { JobSummary, TraceEntry } from './types'

export interface JobStream {
  entries: TraceEntry[]
  job: JobSummary | null
  live: boolean
}

/** Live trace of one job over SSE. Replays from the start, then follows; reconnects from the last seq. */
export function useJobStream(jobId: string | null | undefined): JobStream {
  const [entries, setEntries] = useState<TraceEntry[]>([])
  const [job, setJob] = useState<JobSummary | null>(null)
  const [live, setLive] = useState(false)
  const nextSeq = useRef(0)

  useEffect(() => {
    setEntries([])
    setJob(null)
    setLive(false)
    nextSeq.current = 0
    if (!jobId) return

    let source: EventSource | null = null
    let retry: ReturnType<typeof setTimeout> | undefined
    let closed = false
    let pending: TraceEntry[] = []
    let frame = 0

    const flush = () => {
      frame = 0
      const batch = pending
      pending = []
      setEntries((prev) => {
        const last = prev.length ? prev[prev.length - 1].seq : -1
        const fresh = batch.filter((e) => e.seq > last)
        return fresh.length ? prev.concat(fresh) : prev
      })
    }

    const connect = () => {
      source = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/stream?since=${nextSeq.current}`)
      source.onopen = () => setLive(true)
      source.addEventListener('entry', (ev) => {
        const entry = JSON.parse((ev as MessageEvent).data) as TraceEntry
        if (entry.seq < nextSeq.current) return
        nextSeq.current = entry.seq + 1
        pending.push(entry)
        if (!frame) frame = requestAnimationFrame(flush)
      })
      source.addEventListener('job', (ev) => setJob(JSON.parse((ev as MessageEvent).data) as JobSummary))
      source.addEventListener('end', () => {
        closed = true
        source?.close()
        setLive(false)
      })
      source.onerror = () => {
        source?.close()
        setLive(false)
        if (!closed) retry = setTimeout(connect, 2000)
      }
    }
    connect()

    return () => {
      closed = true
      source?.close()
      clearTimeout(retry)
      if (frame) cancelAnimationFrame(frame)
    }
  }, [jobId])

  return { entries, job, live }
}
