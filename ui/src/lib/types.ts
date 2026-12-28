export type RunStatus = 'queued' | 'running' | 'cancelling' | 'completed' | 'failed' | 'cancelled' | 'interrupted'
export const active = (status?: RunStatus | null) => status === 'queued' || status === 'running' || status === 'cancelling'
export const statusLabels: Record<RunStatus, string> = {
  queued: '等待执行', running: '执行中', cancelling: '正在停止',
  completed: '已完成', failed: '失败', cancelled: '已停止', interrupted: '已中断',
}

export type Project = {
  project_id: string; name: string; root_path: string; status: 'active' | 'archived'
  default_model_profile_id: string | null; path_accessible: boolean
}
export type ResolvedModel = { profile_id: string; name: string; model: string; source: 'thread' | 'project' | 'global' }
export type Thread = {
  thread_id: string; project_id: string; title: string; latest_run_id: string | null
  latest_run_status: RunStatus | null; resolved_model: ResolvedModel | null; updated_at: string
  deletion_pending: boolean; deletion_error: string | null
}
export type Run = {
  run_id: string; status: RunStatus; task_kind: string; permission_mode: 'read' | 'write'
  created_at: string; finished_at: string | null
}
export type RunDetail = Run & {
  thread_id: string; project_id: string; queued_reason: string | null; error: string | null
  model_snapshot: Pick<ResolvedModel, 'profile_id' | 'name' | 'model'>
}
export type Message = {
  run_id: string; step_id: string; seq: number; message_id: string; message_index: number
  author: 'user' | 'agent'; content: string; complete: boolean
}
export type ThreadDetail = Thread & {
  model_profile_id: string | null; messages: Message[]; runs: Run[]
  latest_plan: { plan_id: string; run_id: string; status: string; plan_text: string; can_implement: boolean } | null
}
export type Capability = 'text' | 'streaming' | 'tools'
export type RequestOptions = { timeout_s?: number; max_tokens?: number; temperature?: number }
export type Profile = {
  profile_id: string; name: string; provider: 'openai' | 'custom'; base_url: string; model: string
  test_status: 'passed' | 'failed' | 'untested'; capabilities: Partial<Record<Capability, boolean>>
  test_detail: Partial<Record<Capability, { ok: boolean; message?: string }>>; request_options: RequestOptions
  deletion_pending: boolean; deletion_error: string | null; has_api_key: boolean; api_key_hint: string | null
}
export const usable = (profile?: Profile) => Boolean(profile && !profile.deletion_pending
  && profile.test_status === 'passed' && profile.capabilities.text && profile.capabilities.streaming && profile.capabilities.tools)
export type Defaults = { default_model_profile_id: string | null }
export type Todo = { content: string; status: 'pending' | 'in_progress' | 'completed' }
export type RunEvent = Partial<Message> & {
  run_id: string; step_id: string; seq: number; kind: string; project_id: string; thread_id: string
  status?: string | null; error?: string | null; queued_reason?: string | null
  name?: string; title?: string | null; command?: string; cwd?: string; input?: unknown; output?: string
  executable?: string; environment_source?: string; entrypoint?: string
  exit_code?: number | null; truncated?: boolean; output_limit_reached?: boolean; result_unknown?: boolean
  todos?: Todo[]
}
export type Snapshot = { run_id: string; status: RunStatus; cursor: number; live: boolean; events: RunEvent[] }
export type DiffFile = {
  path: string; change_type: 'added' | 'modified' | 'deleted'; content_kind: string
  additions: number | null; deletions: number | null; diff_text: string | null; skip_reason: string | null
}
export type RunDiff = {
  run_id: string; status: 'pending' | 'ready' | 'empty' | 'failed'; baseline_kind: 'git' | 'files' | null
  coverage_note: string | null; files: DiffFile[]
}
export type References = { global_default: boolean; project_ids: string[]; thread_ids: string[]; active_run_ids: string[] }
export type DeleteResult = { deletion_pending: boolean; deletion_error: string | null }
