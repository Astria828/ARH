import { memo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { CheckCircle2, ChevronDown, Circle, FileCode2, ListChecks, Terminal, Wrench } from 'lucide-react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { api, errorText, runPath } from '../lib/api'
import { active, statusLabels, type DiffFile, type RunDiff, type RunEvent, type RunStatus, type Todo } from '../lib/types'
import { Notice } from './ui'

export const MessageMarkdown = memo(function MessageMarkdown({ children }: { children: string }) {
  return <div className="markdown"><Markdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={['img']} components={{
    a: ({ href, children }) => <a href={href && /^https?:\/\//i.test(href) ? href : undefined} target="_blank" rel="noopener noreferrer">{children}</a>,
  }}>{children}</Markdown></div>
})

export function RunBadge({ status }: { status?: RunStatus | null }) {
  if (!status) return null
  return <span className={'status ' + status}><i />{statusLabels[status]}</span>
}

function TodoList({ todos }: { todos: Todo[] }) {
  const finished = todos.filter(todo => todo.status === 'completed').length
  return <details className="tool-card" open><summary><ListChecks size={15} />任务清单 <span className="muted">{finished} / {todos.length} 已完成</span></summary>
    <ul>{todos.map((todo, index) => <li key={index}>{todo.status === 'completed' ? <CheckCircle2 size={14} className="good" /> : <Circle size={14} />}
      <span>{todo.content}</span><small>{todo.status === 'completed' ? '已完成' : todo.status === 'in_progress' ? '进行中' : '待处理'}</small>
    </li>)}</ul></details>
}

const stepStatus: Record<string, string> = {
  pending: '等待', running: '执行中', completed: '已完成', failed: '失败', cancelled: '已停止',
}

function ToolCard({ event }: { event: RunEvent }) {
  const command = event.command ?? (typeof event.input === 'object' && event.input && 'command' in event.input ? String(event.input.command) : '')
  const label = event.kind === 'subagent_status' ? '子 Agent · ' + (event.name ?? '') : event.title || event.name || '工具'
  const input = typeof event.input === 'string' ? event.input : event.input == null ? '' : JSON.stringify(event.input, null, 2)
  return <details className="tool-card">
    <summary>{command ? <Terminal size={15} /> : <Wrench size={14} />}<span className="ellipsize" title={command || label}>{command || label}</span>
      {event.status && <span className={event.status === 'failed' ? 'bad' : 'muted'}>{stepStatus[event.status] ?? event.status}</span>}
      <ChevronDown size={14} className="chevron" /></summary>
    <div className="tool-body">
      {command && <pre>{command}</pre>}
      {event.cwd && <p>工作目录 <code>{event.cwd}</code></p>}
      {event.executable && <p>执行程序 <code className="path-block">{event.executable}</code></p>}
      {event.entrypoint && <p>包管理器入口 <code className="path-block">{event.entrypoint}</code></p>}
      {event.environment_source && <p>选择依据 <code>{event.environment_source}</code></p>}
      {!command && input && <pre>{input}</pre>}
      {event.output && <pre>{event.output}</pre>}
      {event.exit_code != null && <p>退出码 <code>{event.exit_code}</code></p>}
      {event.truncated && <p className="muted">输出已截断。</p>}
      {event.result_unknown && <Notice error>远程结果尚未确认。继续前请先核查 GitHub 上的实际结果。</Notice>}
    </div>
  </details>
}

export function ToolFlow({ events, loading }: { events: RunEvent[]; loading: boolean }) {
  const relevant = events.filter(event => event.kind.startsWith('tool_') || event.kind === 'subagent_status' || event.kind === 'todo_delta')
  if (loading && relevant.length === 0) return <p className="muted">正在读取运行过程…</p>
  return <div className="tool-flow">{relevant.map(event => event.kind === 'todo_delta'
    ? <TodoList key={event.step_id} todos={event.todos ?? []} /> : <ToolCard key={event.step_id} event={event} />)}</div>
}

function FileDiff({ file }: { file: DiffFile }) {
  const [expanded, setExpanded] = useState(false)
  const label = { added: '新增', modified: '修改', deleted: '删除' }[file.change_type]
  return <div className="file-diff">
    <button className="diff-file" onClick={() => setExpanded(!expanded)} aria-expanded={expanded}>
      <FileCode2 size={16} /><span className="ellipsize mono" title={file.path}>{file.path}</span>
      <small>{label}</small><ChevronDown size={14} className={expanded ? 'flipped' : ''} />
    </button>
    {expanded && <div className="diff-expanded">
      <code className="path-block">{file.path}</code>
      {file.additions != null && <div className="change-count"><span className="good">+{file.additions}</span><span className="bad">−{file.deletions}</span></div>}
      {file.diff_text ? <div className="diff-code" tabIndex={0}>{file.diff_text.split('\n').map((line, index) =>
        <div key={index} className={line.startsWith('@@') ? 'hunk' : line.startsWith('+') && !line.startsWith('+++') ? 'added'
          : line.startsWith('-') && !line.startsWith('---') ? 'removed' : ''}>{line || ' '}</div>)}</div>
        : <p className="muted">{file.skip_reason || (file.content_kind === 'text' ? '空文本文件' : '无文本 Diff')}</p>}
    </div>}
  </div>
}

export function DiffPanel({ runId, status }: { runId: string; status?: RunStatus | null }) {
  const diff = useQuery({
    queryKey: ['diff', runId, status],
    queryFn: ({ signal }) => api<RunDiff>(runPath(runId) + '/diff', 'GET', undefined, signal),
    refetchInterval: query => active(status) && query.state.data?.status === 'pending' ? 2400 : false,
  })
  if (diff.isPending) return <p className="muted">正在读取本轮变更…</p>
  if (diff.error) return <Notice error>{errorText(diff.error)} <button className="button" onClick={() => diff.refetch()}>重试</button></Notice>
  const result = diff.data
  if (result.status === 'pending') return <p className="muted">正在等待采集本轮变更。</p>
  if (result.status === 'failed') return <Notice error>{result.coverage_note ?? '无法确认本轮变更。'}</Notice>
  if (result.status === 'empty') return <p className="muted">本轮没有文件变更。</p>
  return <>
    <p className="muted diff-summary">{result.files.length} 个文件 · {result.baseline_kind === 'git' ? 'Git 工作区基线' : '目录快照'}</p>
    {result.coverage_note && <Notice>{result.coverage_note}</Notice>}
    {result.files.map(file => <FileDiff key={file.path} file={file} />)}
  </>
}
