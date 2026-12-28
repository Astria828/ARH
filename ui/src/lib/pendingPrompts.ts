import { ApiError, api, runPath, stream } from './api'
import type { RunDetail, RunStatus } from './types'

export type Selection = { project: string | null; thread: string | null; settings: boolean }
export type Pending = {
  key: string; endpoint: string; content: string; id: string
  body: { content: string; client_request_id: string; project_id?: string; model_profile_id?: string | null; from_run_id?: string }
  state: 'sending' | 'unknown'; error?: string
}
export type Accepted = { run_id: string; thread_id: string; project_id: string; status: RunStatus }

export function lookup(id: string): Promise<RunDetail | null> {
  return api<RunDetail>(runPath('by-request') + '/' + encodeURIComponent(id)).catch((error) => {
    if (error instanceof ApiError && error.status === 404) return null
    throw error
  })
}

export async function submitPending(item: Pending): Promise<Accepted> {
  let accepted: Accepted | undefined
  await stream(item.endpoint, (frame) => {
    if (!('seq' in frame) || frame.kind !== 'run_accepted') return
    accepted = {
      run_id: frame.run_id, thread_id: frame.thread_id, project_id: frame.project_id, status: frame.status as RunStatus,
    }
    return true
  }, { body: item.body, signal: AbortSignal.timeout(15000) })
  if (!accepted) throw new ApiError('连接在收到提交确认前关闭。', 0)
  return accepted
}
