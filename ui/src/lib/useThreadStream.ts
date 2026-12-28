import { useEffect, useState } from 'react'
import { ApiError, api, errorText, runPath, stream } from './api'
import { active, type RunEvent, type RunStatus, type Snapshot } from './types'

export function mergeEvents(previous: Map<string, RunEvent>, incoming: RunEvent[], runId: string) {
  const next = new Map(previous)
  for (const event of incoming) {
    if (event.run_id !== runId) continue
    if ((next.get(event.step_id)?.seq ?? 0) < event.seq) next.set(event.step_id, event)
  }
  return next
}

type Feed = {
  runId: string
  events: Map<string, RunEvent>
  status?: RunStatus
  error: string
  loading: boolean
}

export function useThreadStream(runId: string | null, onTerminal: () => void) {
  const [feed, setFeed] = useState<Feed>()
  const [revision, restart] = useState(0)

  useEffect(() => {
    if (!runId) return
    const controller = new AbortController()
    const { signal } = controller
    let events = new Map<string, RunEvent>()
    let status: RunStatus | undefined
    let cursor = 0
    let delay = 600
    const publish = (error = '', loading = false) => {
      if (!signal.aborted) setFeed({ runId, events, status, error, loading })
    }
    publish('', true)
    async function connect() {
      while (!signal.aborted) {
        try {
          const snapshot = await api<Snapshot>(runPath(runId!) + '/events?after_seq=' + cursor, 'GET', undefined, signal)
          events = mergeEvents(events, snapshot.events, runId!)
          cursor = snapshot.cursor
          status = snapshot.status
          publish()
          if (!snapshot.live) {
            onTerminal()
            return
          }
          delay = 600
          await stream(runPath(runId!) + '/live?after_seq=' + cursor, (frame) => {
            if (signal.aborted || !('seq' in frame) || frame.run_id !== runId) return
            events = mergeEvents(events, [frame], runId)
            cursor = Math.max(cursor, frame.seq)
            if (frame.kind === 'run_status' || frame.kind === 'run_terminal') status = frame.status as RunStatus
            publish()
            if (frame.kind === 'run_terminal') {
              onTerminal()
              return true
            }
          }, { signal })
          if (!active(status)) return
          publish('连接已断开，正在重新连接。')
        } catch (error) {
          if (signal.aborted) return
          if (error instanceof ApiError && error.status === 400 && cursor > 0) {
            cursor = 0
            continue
          }
          const retry = !(error instanceof ApiError && [401, 403, 404, 409].includes(error.status))
          publish(errorText(error) + (retry ? ' 正在尝试重连。' : ''))
          if (!retry) return
        }
        await new Promise((resolve) => setTimeout(resolve, delay))
        delay = Math.min(delay * 2, 5000)
      }
    }
    void connect()
    return () => controller.abort()
  }, [runId, revision, onTerminal])

  const current = feed?.runId === runId ? feed : undefined
  return {
    events: current ? Array.from(current.events.values()).sort((a, b) => a.seq - b.seq) : [],
    status: current?.status,
    error: current?.error,
    loading: Boolean(runId && (!current || current.loading)),
    retry: () => restart((value) => value + 1),
  }
}
