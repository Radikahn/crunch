import { useEffect, useRef, useState } from 'react'
import type { JobSummary, TraceEntry } from './types'

export interface JobStream {
  entries: TraceEntry[]
  job: JobSummary | null
  live: boolean
  /** The server said the job is gone (its thread was closed or reaped). No reconnects follow. */
  ended: boolean
}

const RETRY_MIN_MS = 2_000
const RETRY_MAX_MS = 30_000

/**
 * Live trace of one job over SSE. Replays from the start, then follows; reconnects from the last seq with backoff.
 * Passing `enabled = false` drops the connection but keeps what was already received, so a dead thread's
 * history stays on screen.
 */
export function useJobStream(jobId: string | null | undefined, enabled = true): JobStream {
  const [entries, setEntries] = useState<TraceEntry[]>([])
  const [job, setJob] = useState<JobSummary | null>(null)
  const [live, setLive] = useState(false)
  const [ended, setEnded] = useState(false)
  const nextSeq = useRef(0)

  // A different job starts from scratch.
  useEffect(() => {
    setEntries([])
    setJob(null)
    setEnded(false)
    nextSeq.current = 0
  }, [jobId])

  useEffect(() => {
    setLive(false)
    if (!jobId || !enabled) return

    let source: EventSource | null = null
    let retry: ReturnType<typeof setTimeout> | undefined
    let delay = RETRY_MIN_MS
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

    const stop = () => {
      closed = true
      source?.close()
      source = null
      clearTimeout(retry)
      setLive(false)
    }

    const connect = () => {
      if (closed) return
      source = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/stream?since=${nextSeq.current}`)
      source.onopen = () => {
        delay = RETRY_MIN_MS
        setLive(true)
      }
      source.addEventListener('entry', (ev) => {
        const entry = JSON.parse((ev as MessageEvent).data) as TraceEntry
        if (entry.seq < nextSeq.current) return
        nextSeq.current = entry.seq + 1
        pending.push(entry)
        if (!frame) frame = requestAnimationFrame(flush)
      })
      source.addEventListener('job', (ev) => setJob(JSON.parse((ev as MessageEvent).data) as JobSummary))
      source.addEventListener('end', () => {
        stop()
        setEnded(true)
      })
      source.onerror = () => {
        // EventSource would retry on its own, forever and without backoff; we take over instead.
        source?.close()
        source = null
        setLive(false)
        if (closed) return
        retry = setTimeout(connect, delay)
        delay = Math.min(delay * 2, RETRY_MAX_MS)
      }
    }
    connect()

    return () => {
      stop()
      if (frame) {
        cancelAnimationFrame(frame)
        flush()
      }
    }
  }, [jobId, enabled])

  return { entries, job, live, ended }
}
