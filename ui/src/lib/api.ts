import type { RunEvent } from './types'

const tokenKey = 'arh_session_token'

export function captureToken() {
  const fragment = new URLSearchParams(location.hash.slice(1))
  if (!fragment.has('arh_token')) return
  const value = fragment.get('arh_token')
  if (value) sessionStorage.setItem(tokenKey, value)
  fragment.delete('arh_token')
  const remaining = fragment.toString()
  history.replaceState(history.state, '', location.pathname + location.search + (remaining ? '#' + remaining : ''))
}

export class ApiError extends Error {
  constructor(message: string, public status: number, public code?: string, public details?: Record<string, unknown>) {
    super(message)
  }
}

export function errorText(error: unknown) {
  return error instanceof Error ? error.message : '操作失败，请重试。'
}

async function request(path: string, method: string, body?: unknown, signal?: AbortSignal) {
  const token = sessionStorage.getItem(tokenKey)
  if (!token) throw new ApiError('请通过启动器打开 ARH。', 401)
  let response: Response
  try {
    response = await fetch('/dashboard/api' + path, {
      method, signal, cache: 'no-store', redirect: 'error',
      headers: { Authorization: 'Bearer ' + token, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
  } catch (error) {
    if (signal?.aborted) throw error
    throw new ApiError('无法连接本地后端。请检查 ARH 是否正在运行。', 0)
  }
  if (response.ok) return response
  const payload = await response.json().catch(() => null)
  if (response.status === 401) window.dispatchEvent(new Event('arh-auth-expired'))
  const message = response.status === 401 ? '本地令牌已失效，请通过启动器重新打开 ARH。'
    : response.status === 403 ? '本地服务拒绝访问，请使用启动器提供的地址。'
      : payload?.error?.message ?? '本地服务请求失败（HTTP ' + response.status + '）。'
  throw new ApiError(message, response.status, payload?.error?.code, payload?.error?.details)
}

export async function api<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await request(path, method, body, signal)
  return response.status === 204 ? undefined as T : response.json()
}

export type StreamFrame = RunEvent | { kind: 'stream_end'; run_id: string; cursor: number }

export async function stream(path: string, onFrame: (frame: StreamFrame) => boolean | void, options: {
  body?: unknown; signal?: AbortSignal
} = {}) {
  const response = await request(path, options.body === undefined ? 'GET' : 'POST', options.body, options.signal)
  if (!response.body || !response.headers.get('content-type')?.includes('text/event-stream')) {
    throw new ApiError('后端未返回事件流。', 0)
  }
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) return
      buffer += decoder.decode(value, { stream: true })
      let separator
      while ((separator = /\r?\n\r?\n/.exec(buffer))) {
        const block = buffer.slice(0, separator.index)
        buffer = buffer.slice(separator.index + separator[0].length)
        const lines = block.split(/\r?\n/)
        const event = lines.find((line) => line.startsWith('event:'))
        const data = lines.filter((line) => line.startsWith('data:')).map((line) => line.slice(5).trimStart()).join('\n')
        if (event && data && onFrame({ ...JSON.parse(data), kind: event.slice(6).trim() })) return
      }
    }
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}

export const projectPath = (id: string) => '/projects/' + encodeURIComponent(id)
export const threadPath = (id: string) => '/threads/' + encodeURIComponent(id)
export const runPath = (id: string) => '/runs/' + encodeURIComponent(id)
export const modelPath = (id: string) => '/model-profiles/' + encodeURIComponent(id)
