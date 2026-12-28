import { useEffect, useRef, useState } from 'react'
import { ArrowUp, Braces, ChevronDown, FolderCode, GitCompare, PanelRightClose, PanelRightOpen, RotateCcw, Square, Trash2 } from 'lucide-react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, errorText, runPath, threadPath } from '../lib/api'
import { active, statusLabels, usable, type Defaults, type DeleteResult, type Message, type Profile, type Project, type RunDetail, type ThreadDetail } from '../lib/types'
import { type Pending } from '../lib/pendingPrompts'
import { useThreadStream } from '../lib/useThreadStream'
import { DiffPanel, MessageMarkdown, RunBadge, ToolFlow } from './RunPanels'
import { Dialog, Notice } from './ui'

const reasons: Record<string, string> = {
  project_waiting: '同一项目已有排队任务。', project_busy: '正在等待同一项目的读写占用释放。', capacity: '正在等待后端运行容量。',
}
const taskNames: Record<string, string> = { qa: '问答', inspect: '查看', analysis: '分析', planning: '规划', coding: '编码', review: '审查', sync: '同步' }

function mergedMessages(thread: ThreadDetail | undefined, events: ReturnType<typeof useThreadStream>['events']) {
  const messages = new Map((thread?.messages ?? []).map(message => [message.run_id + '/' + message.message_id, message]))
  for (const event of events) {
    if (!event.message_id || !event.author || event.message_index == null) continue
    const key = event.run_id + '/' + event.message_id
    if ((messages.get(key)?.seq ?? 0) >= event.seq) continue
    messages.set(key, {
      run_id: event.run_id, step_id: event.step_id, seq: event.seq, message_id: event.message_id,
      message_index: event.message_index, author: event.author, content: event.content ?? '', complete: event.complete === true,
    })
  }
  const byRun = new Map<string, Message[]>()
  for (const message of messages.values()) {
    const group = byRun.get(message.run_id) ?? []
    group.push(message)
    byRun.set(message.run_id, group)
  }
  for (const group of byRun.values()) group.sort((a, b) => a.message_index - b.message_index)
  return byRun
}

export function Workspace({ project, thread, loading, loadError, profiles, defaults, draft, setDraft, pending, submit, check, error, feedback, onTerminal, showSettings, closeThread, rebind }: {
  project: Project; thread?: ThreadDetail; loading: boolean; loadError: unknown; profiles: Profile[]; defaults?: Defaults
  draft: string; setDraft: (draft: string) => void; pending?: Pending; submit: (content: string, model?: string | null, parent?: string) => void
  check: (resend: boolean) => void; error?: string; feedback: (message: string) => void; onTerminal: () => void
  showSettings: () => void; closeThread: () => void; rebind: () => void
}) {
  const [modelDraft, setModelDraft] = useState<string>()
  const client = useQueryClient()
  const selection = thread ? thread.model_profile_id ?? '' : modelDraft ?? ''
  const profileId = selection || project.default_model_profile_id || defaults?.default_model_profile_id
  const profile = profiles.find(item => item.profile_id === profileId)
  const source = selection ? (thread ? '会话选择' : '本次选择') : project.default_model_profile_id ? '项目默认' : '全局默认'
  const [modelBusy, setModelBusy] = useState(false)
  const [dialog, setDialog] = useState(false)
  const [deleteBusy, setDeleteBusy] = useState(false)
  const [diffOpen, setDiffOpen] = useState(() => window.innerWidth >= 1100)
  const [runSelection, setRunSelection] = useState<{ latest: string | null; value: string }>()
  const [stopping, setStopping] = useState<string | null>(null)
  const latestId = thread?.latest_run_id ?? null
  const selectedRun = runSelection?.latest === latestId ? runSelection.value : latestId
  const feed = useThreadStream(thread?.deletion_pending ? null : selectedRun, onTerminal)
  const latestStatus = selectedRun === latestId ? feed.status ?? thread?.latest_run_status : thread?.latest_run_status
  const runActive = active(latestStatus)
  const status = feed.status ?? thread?.runs.find(run => run.run_id === selectedRun)?.status
  const runInfo = useQuery({
    queryKey: ['run', selectedRun],
    queryFn: ({ signal }) => api<RunDetail>(runPath(selectedRun!) , 'GET', undefined, signal),
    enabled: Boolean(selectedRun && !thread?.deletion_pending), retry: false,
  })
  const messages = mergedMessages(thread, feed.events)
  const scroll = useRef<HTMLDivElement>(null)
  const stick = useRef(true)
  const latestTextLength = [...messages.values()].reduce((size, group) => size + group.reduce((length, msg) => length + msg.content.length, 0), 0)
  useEffect(() => {
    if (stick.current && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [latestTextLength, feed.events.length, thread?.thread_id])
  const terminal = feed.events.find(event => event.kind === 'run_terminal')
  const runState = feed.events.find(event => event.kind === 'run_status') ?? feed.events.find(event => event.kind === 'run_accepted')
  const reason = runState?.queued_reason ?? runInfo.data?.queued_reason
  const canUse = !loading && !loadError && !thread?.deletion_pending && project.status === 'active' && project.path_accessible && usable(profile)
  const canSend = canUse && !pending && !runActive && !modelBusy
  const canContinue = canSend && latestId && (latestStatus === 'interrupted' || latestStatus === 'cancelled' || latestStatus === 'failed')

  async function chooseModel(value: string) {
    if (!thread) { setModelDraft(value); return }
    setModelBusy(true)
    feedback('')
    try {
      const update = await api<Pick<ThreadDetail, 'model_profile_id' | 'resolved_model'>>(
        threadPath(thread.thread_id), 'PATCH', { model_profile_id: value || null },
      )
      await client.cancelQueries({ queryKey: ['thread', thread.thread_id] })
      client.setQueryData<ThreadDetail>(['thread', thread.thread_id], previous => previous && { ...previous, ...update })
      onTerminal()
    }
    catch (err) { feedback(errorText(err)) }
    finally { setModelBusy(false) }
  }
  async function stop() {
    if (!latestId || stopping) return
    setStopping(latestId)
    feedback('')
    try {
      const result = await api<RunDetail>(runPath(latestId) + '/cancel', 'POST')
      if (result.status !== 'cancelling') setStopping(null)
      onTerminal()
    } catch (err) { feedback('无法确认停止结果。' + errorText(err)); setStopping(null) }
  }
  async function remove() {
    if (!thread) return
    setDeleteBusy(true)
    feedback('')
    try {
      const result = await api<DeleteResult | undefined>(threadPath(thread.thread_id), 'DELETE')
      onTerminal()
      if (result?.deletion_pending) feedback(result.deletion_error || '会话清理未完成。')
      else closeThread()
      setDialog(false)
    } catch (err) { feedback(errorText(err)); setDialog(false) }
    finally { setDeleteBusy(false) }
  }
  useEffect(() => {
    if (stopping && (stopping !== latestId || !active(latestStatus))) setStopping(null)
  }, [latestId, latestStatus, stopping])

  if (thread?.deletion_pending) return <div className="center-screen">
    <Trash2 size={26} /><h1>会话清理未完成</h1><p>{thread.deletion_error || '部分历史可能已清理。'}</p>
    {error && <Notice error>{error}</Notice>}
    <button className="button" disabled={deleteBusy} onClick={() => void remove()}>重试删除</button>
  </div>

  return <div className={'workspace ' + (diffOpen ? 'has-diff' : '')}>
    <section className="conversation">
      <div className="thread-head"><div className="thread-title">
        {thread && <span className="ellipsize" title={thread.title}>{thread.title}</span>}
        {!thread && <span>{loading ? '会话' : '新会话'}</span>}
        {pending?.state === 'sending' ? <span className="status" role="status">正在发送</span>
          : <RunBadge status={stopping === latestId && stopping ? 'cancelling' : latestStatus} />}
      </div><div className="actions">
        {thread && <button className="icon" title="删除会话" aria-label="删除会话" disabled={Boolean(runActive || pending)} onClick={() => setDialog(true)}><Trash2 size={16} /></button>}
        <button className="icon" title={diffOpen ? '收起变更' : '显示变更'} aria-label={diffOpen ? '收起变更' : '显示变更'} onClick={() => setDiffOpen(!diffOpen)}>
          {diffOpen ? <PanelRightClose size={18} /> : <PanelRightOpen size={18} />}
        </button>
      </div></div>
      <div className="conversation-scroll" ref={scroll} onScroll={e => {
        const el = e.currentTarget
        stick.current = el.scrollHeight - el.clientHeight - el.scrollTop < 100
      }}>
        <div className="conversation-inner">
          {loading && <Notice>正在读取会话…</Notice>}
          {loadError != null && <Notice error>{errorText(loadError)} <button className="button" onClick={onTerminal}>重试</button></Notice>}
          {!loading && loadError == null && messages.size === 0 && <div className="welcome">
            <div className="welcome-icon"><Braces size={27} strokeWidth={1.6} /></div>
            <h1>在 {project.name} 中开始任务</h1>
            <p className="muted">分析项目、制定方案，或直接说明要修改的内容。</p>
            <span className="welcome-path" title={project.root_path}><FolderCode size={15} /><code>{project.root_path}</code></span>
          </div>}
          {(thread?.runs ?? []).map(run => <div key={run.run_id} className="run-group">
            <button className={'run-label ' + (selectedRun === run.run_id ? 'selected-run' : '')} onClick={() => setRunSelection({ latest: latestId, value: run.run_id })}>
              <span>{taskNames[run.task_kind] ?? run.task_kind} · {run.permission_mode === 'read' ? '只读' : '读写'}</span>
              <RunBadge status={selectedRun === run.run_id ? status : run.status} />
            </button>
            {(messages.get(run.run_id) ?? []).map(message => <div className={'message ' + message.author} key={message.message_id}>
              <div className="message-author">{message.author === 'user' ? '你' : 'ARH'}
                {!message.complete && !active(run.run_id === latestId ? latestStatus : run.status) && <span className="muted"> · 未完整输出</span>}</div>
              {message.author === 'agent' ? <MessageMarkdown>{message.content}</MessageMarkdown> : <p>{message.content}</p>}
            </div>)}
            {selectedRun === run.run_id && <>
              <ToolFlow events={feed.events} loading={feed.loading}/>
              {(terminal?.error || (status === 'failed' || status === 'interrupted' ? runInfo.data?.error : '')) && <Notice error>{terminal?.error || runInfo.data?.error}</Notice>}
              {status === 'queued' && reason && <Notice>{reasons[reason] ?? reason}</Notice>}
              {feed.error && <Notice error>{feed.error} <button className="button" onClick={feed.retry}>重连</button></Notice>}
            </>}
          </div>)}
          {thread?.latest_plan && <details className="tool-card plan">
            <summary>实施方案 <ChevronDown size={14} /></summary>
            <div className="tool-body"><MessageMarkdown>{thread.latest_plan.plan_text}</MessageMarkdown>
              {thread.latest_plan.can_implement && <button className="button" disabled={!canSend} onClick={() => submit('开始实施')}>开始实施</button>}
            </div>
          </details>}
          {pending?.state === 'sending' && <div className="message user pending-message"><div className="message-author">你 · 正在发送</div><p>{pending.content}</p></div>}
        </div>
      </div>
      <div className="composer-area"><div className="composer-inner">
        {project.status === 'archived' && <Notice>此项目已归档，可在项目菜单中恢复。</Notice>}
        {!project.path_accessible && <Notice error>项目路径不可用，历史仍可查看。 <button className="button" onClick={rebind}>重新绑定</button></Notice>}
        {!usable(profile) && <Notice>{profile ? '当前模型不可用，请选择通过测试的模型。' : '请配置并测试模型，然后设置默认模型。'}
          <button className="button" onClick={showSettings}>打开模型设置</button></Notice>}
        {error && <Notice error>{error}</Notice>}
        {pending?.state === 'unknown' && <Notice error>{pending.error || '尚未确认本轮是否被接受。'}
          <button className="button" onClick={() => check(false)}>查询提交</button>
          <button className="button" onClick={() => check(true)}>重试原提交</button>
        </Notice>}
        <form className="composer" onSubmit={e => {
          e.preventDefault()
          if (canSend && draft.trim()) submit(draft, thread ? undefined : modelDraft || undefined)
        }}>
          <textarea aria-label="任务内容" placeholder="输入任务，或说明要先做的分析…" rows={3} value={draft} onChange={e => setDraft(e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
                e.preventDefault()
                e.currentTarget.form?.requestSubmit()
              }
            }} />
          <div className="composer-actions">
            <div className="model-select"><select aria-label="会话模型" value={selection} disabled={Boolean(runActive || pending || loading || modelBusy)} onChange={e => void chooseModel(e.target.value)}>
              <option value="">跟随默认</option>
              {profiles.filter(item => usable(item) || item.profile_id === selection).map(item => <option key={item.profile_id} value={item.profile_id}>
                {item.name} · {item.model}{usable(item) ? '' : '（不可用）'}
              </option>)}
            </select>{profile && <span className="model-source" title={profile.name + ' · ' + profile.model}>{source} · {profile.name} · {profile.model}</span>}</div>
            <div className="actions">
              {canContinue && <button type="button" className="button" onClick={() => submit(draft.trim() || '继续上一次任务，先检查已执行的步骤。', undefined, latestId)}><RotateCcw size={14} />继续任务</button>}
              {runActive ? <button type="button" className="button stop" disabled={Boolean(stopping || latestStatus === 'cancelling')} onClick={() => void stop()}>
                <Square size={13} />{stopping || latestStatus === 'cancelling' ? '正在停止' : latestStatus === 'queued' ? '取消等待' : '停止'}
              </button> : <button className="button primary send" aria-label="发送任务" disabled={!canSend || !draft.trim()}><ArrowUp size={19} /></button>}
            </div>
          </div>
        </form>
      </div></div>
    </section>
    {diffOpen && <aside className="diff-panel">
      <div className="diff-head"><GitCompare size={17} /><h2>本轮变更</h2></div>
      {thread?.runs.length ? <div className="diff-body">
        <label className="field">查看运行<select value={selectedRun ?? ''} onChange={e => setRunSelection({ latest: latestId, value: e.target.value })}>
          {thread.runs.slice().reverse().map(run => <option value={run.run_id} key={run.run_id}>{run.run_id === latestId ? '最近一轮' : new Date(run.created_at).toLocaleString()} · {statusLabels[run.status]}</option>)}
        </select></label>
        {runInfo.data && <div className="muted historical-model" title={runInfo.data.model_snapshot.model}>{runInfo.data.model_snapshot.name} · {runInfo.data.model_snapshot.model}</div>}
        {selectedRun && <DiffPanel key={selectedRun} runId={selectedRun} status={status} />}
      </div> : <div className="diff-empty"><GitCompare size={24} /><p>任务产生的文件变化会显示在这里。</p></div>}
    </aside>}
    {dialog && <Dialog title="删除会话" close={() => setDialog(false)}><div className="form-stack">
      <p>删除此会话及关联历史。已经修改的项目文件会保留。</p>
      <footer className="dialog-actions"><button className="button" onClick={() => setDialog(false)} disabled={deleteBusy}>取消</button>
        <button className="button destructive" onClick={() => void remove()} disabled={deleteBusy}>{deleteBusy ? '正在删除…' : '确认删除'}</button></footer>
    </div></Dialog>}
  </div>
}
