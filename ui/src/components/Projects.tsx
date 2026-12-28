import { useState, type FormEvent } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { FolderOpen } from 'lucide-react'
import { ApiError, api, errorText, projectPath } from '../lib/api'
import { usable, type Profile, type Project } from '../lib/types'
import { Dialog, Notice } from './ui'

type Mode = 'add' | 'settings' | 'relink' | 'archive' | 'restore'

type RuleStatus = 'loaded' | 'unreadable' | 'too_large' | 'outside_scope'
type RuleSource = { path: string; scope: string; status: RuleStatus }
const ruleStatus: Record<RuleStatus, string> = {
  loaded: '可用', unreadable: '无法读取 UTF-8 文件', too_large: '超过大小上限', outside_scope: '指向未授权位置',
}

function ProjectRuleSources({ projectId }: { projectId: string }) {
  const [path, setPath] = useState('')
  const [target, setTarget] = useState('')
  const sources = useQuery({
    queryKey: ['project-rules', projectId, target],
    queryFn: ({ signal }) => api<{ rules: RuleSource[] }>(
      projectPath(projectId) + '/rules?' + new URLSearchParams({ path: target }), 'GET', undefined, signal,
    ),
    retry: false,
  })
  function lookup() {
    const next = path.trim()
    if (next === target) void sources.refetch()
    else setTarget(next)
  }
  return <section className="field" aria-label="项目规则">
    <label htmlFor="project-rule-path">项目规则（AGENTS.md）</label>
    <div className="input-row">
      <input id="project-rule-path" value={path} maxLength={1024} placeholder="留空查看根目录，或输入 ui/src/"
        onChange={event => setPath(event.target.value)} onKeyDown={event => {
          if (event.key !== 'Enter' || event.nativeEvent.isComposing) return
          event.preventDefault()
          lookup()
        }} />
      <button type="button" className="button" onClick={lookup}>查看来源</button>
    </div>
    {sources.isPending && <div role="status">正在读取项目规则…</div>}
    {sources.isError && <Notice error>{errorText(sources.error)}</Notice>}
    {sources.isSuccess && <div aria-live="polite">
      {sources.data.rules.length === 0 && <div>这个路径没有适用的 AGENTS.md。</div>}
      {sources.data.rules.map(rule => <div key={rule.path}>
        <code className="path-block">{rule.path}</code>
        <div>适用目录 {rule.scope} · {ruleStatus[rule.status]}</div>
      </div>)}
    </div>}
  </section>
}

type EnvironmentDetails = {
  executable: string | null
  issues: string[]
  missing_dependencies: string[] | null
}
type ProjectEnvironment = {
  python: EnvironmentDetails & { source: string | null }
  node: (EnvironmentDetails & {
    path: string; status: string; manager: string | null; declared: string | null; entrypoint: string | null
    sources: Record<string, string>; scripts: string[]
  })[]
  tests: { path: string; name: string; source: string; command: string | null }[]
}

function EnvironmentStatus({ details }: { details: EnvironmentDetails }) {
  return <>
    {details.executable && <code className="path-block">{details.executable}</code>}
    {details.issues.map(issue => <div key={issue}>{issue}</div>)}
    {!!details.missing_dependencies?.length &&
      <div>本地环境缺少 <code>{details.missing_dependencies.join('、')}</code></div>}
  </>
}

function ProjectEnvironmentDetails({ projectId }: { projectId: string }) {
  const environment = useQuery({
    queryKey: ['project-environment', projectId],
    queryFn: ({ signal }) => api<ProjectEnvironment>(
      projectPath(projectId) + '/environment', 'GET', undefined, signal,
    ),
    retry: false,
  })
  const data = environment.data
  return <details className="field" open>
    <summary>项目环境</summary>
    {environment.isPending && <div role="status">正在识别项目环境…</div>}
    {environment.isError && <Notice error>{errorText(environment.error)}</Notice>}
    {data && <div className="project-environment">
      <div>
        <strong>Python</strong>{data.python.source && <> · <code>{data.python.source}</code></>}
        <EnvironmentStatus details={data.python} />
      </div>
      {data.node.map(project => <div key={project.path}>
        <strong>Node</strong> · <code>{project.path}</code>
        {project.manager && <> · <code>{project.declared ?? project.manager}</code></>}
        {project.status === 'absent' && <div>未找到 package.json 或锁文件。</div>}
        {Object.entries(project.sources).map(([source, manager]) =>
          <div key={source}><code>{source}</code> → {manager}</div>)}
        <EnvironmentStatus details={project} />
        {project.entrypoint && <code className="path-block">{project.entrypoint}</code>}
        {project.scripts.length > 0 && <div>脚本 <code>{project.scripts.join('、')}</code></div>}
      </div>)}
      {data.tests.length > 0 && <div><strong>测试入口</strong>
        {data.tests.map(test => <div key={test.path + '/' + test.name}>
          <code>{test.command ?? test.name}</code> · <code>{test.path}</code> · {test.source}
          {!test.command && ' · 待确认包管理器'}
        </div>)}
      </div>}
    </div>}
  </details>
}

type ProjectMemory = { enabled: boolean; revision: number; content: string; updated_at: string | null }
type MemoryChange = { revision: number; enabled?: boolean; content?: string }

function ProjectMemorySettings({ projectId }: { projectId: string }) {
  const queryClient = useQueryClient()
  const queryKey = ['project-memory', projectId]
  const url = projectPath(projectId) + '/memory'
  const memory = useQuery({
    queryKey,
    queryFn: ({ signal }) => api<ProjectMemory>(url, 'GET', undefined, signal),
    retry: false,
  })
  const [draft, setDraft] = useState<{ content: string; revision: number }>()
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState<unknown>()
  const data = memory.data
  const stale = draft && data && draft.revision !== data.revision

  async function update(change: MemoryChange) {
    setBusy(true)
    setProblem(undefined)
    try {
      const updated = await api<ProjectMemory>(url, 'PATCH', change)
      await queryClient.cancelQueries({ queryKey })
      queryClient.setQueryData(queryKey, updated)
      if (change.content !== undefined) setDraft(undefined)
      else setDraft(previous => previous?.revision === change.revision
        ? { ...previous, revision: updated.revision } : previous)
    } catch (error) {
      setProblem(error)
      if (error instanceof ApiError && error.code === 'memory_revision_conflict') await memory.refetch()
    } finally { setBusy(false) }
  }

  return <details className="field">
    <summary>项目长期记忆 {data && (data.enabled ? '· 已启用' : '· 已关闭')}</summary>
    {memory.isPending && <div role="status">正在读取项目记忆…</div>}
    {memory.isError && <Notice error>{errorText(memory.error)}
      <button type="button" className="button" onClick={() => void memory.refetch()}>重试</button>
    </Notice>}
    {data && <>
      <label htmlFor="project-memory-content">记忆内容（Markdown）</label>
      <textarea id="project-memory-content" rows={7} maxLength={24000} placeholder="这里可以保存项目的长期约定。"
        value={draft?.content ?? data.content} disabled={busy}
        onChange={event => {
          setProblem(undefined)
          setDraft({ content: event.target.value, revision: draft?.revision ?? data.revision })
        }} />
      {problem != null && <Notice error>{errorText(problem)}</Notice>}
      {stale && <Notice>这个草稿基于旧版本。可复制草稿，再放弃草稿查看最新记忆。</Notice>}
      <div className="input-row memory-actions">
        <button type="button" className="button" disabled={busy || !draft || !!stale}
          onClick={() => draft && void update(draft)}>保存记忆</button>
        {draft && <button type="button" className="button" disabled={busy}
          onClick={() => { setDraft(undefined); setProblem(undefined) }}>放弃草稿</button>}
        <button type="button" className="button" disabled={busy}
          onClick={() => void update({ revision: data.revision, enabled: !data.enabled })}>
          {data.enabled ? '关闭记忆' : '启用记忆'}
        </button>
        <button type="button" className="button destructive" disabled={busy || !data.content}
          onClick={() => {
            if (window.confirm('确定清空项目长期记忆？此操作无法撤销。')) {
              void update({ revision: data.revision, content: '' })
            }
          }}>清空</button>
      </div>
    </>}
  </details>
}

export function ProjectDialog({ mode, project, profiles, close, saved, openProject }: {
  mode: Mode; project?: Project; profiles: Profile[]; close: () => void
  saved: (project: Project) => void; openProject: (projectId: string) => void
}) {
  const [create, setCreate] = useState(false)
  const [path, setPath] = useState('')
  const [folder, setFolder] = useState('')
  const [name, setName] = useState(project?.name ?? '')
  const [profile, setProfile] = useState(project?.default_model_profile_id ?? '')
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState<unknown>()
  const error = problem instanceof ApiError ? problem : undefined
  const conflict = error?.details?.project_id ?? error?.details?.existing_project_id
  const existingPath = error?.details?.path
  const defaultName = create ? folder.trim() : path.trim().replace(/[\\/]+$/, '').split(/[\\/]/).pop()
  const names: Record<Mode, string> = {
    add: '添加项目', settings: '项目设置', relink: '重新绑定项目路径', archive: '归档项目', restore: '恢复项目',
  }
  async function browse() {
    setProblem(undefined)
    setBusy(true)
    try {
      const result = await api<{ cancelled: boolean; path?: string }>('/projects/browse', 'POST', { purpose: create ? 'parent' : 'existing' })
      if (!result.cancelled && result.path) setPath(result.path)
    } catch (error) { setProblem(error) }
    finally { setBusy(false) }
  }
  async function submit(event: FormEvent) {
    event.preventDefault()
    setProblem(undefined)
    setBusy(true)
    try {
      let updated: Project
      if (mode === 'add') {
        const target = create ? { action: 'create', parent_path: path.trim(), folder_name: folder.trim() }
          : { action: 'register', path: path.trim() }
        updated = await api('/projects', 'POST', { ...target, ...(name.trim() ? { name: name.trim() } : {}) })
      } else if (mode === 'settings') {
        updated = await api(projectPath(project!.project_id), 'PATCH', { name: name.trim(), default_model_profile_id: profile || null })
      } else {
        updated = await api(projectPath(project!.project_id) + '/' + mode, 'POST', mode === 'relink' ? { path: path.trim() } : undefined)
      }
      saved(updated)
    } catch (error) { setProblem(error) }
    finally { setBusy(false) }
  }
  const requiresPath = mode === 'add' || mode === 'relink'
  return <Dialog title={names[mode]} close={busy ? () => {} : close}>
    <form onSubmit={submit} className="form-stack">
      {mode === 'add' && <div className="segments" aria-label="项目来源">
        <button type="button" aria-pressed={!create} onClick={() => { setCreate(false); setProblem(undefined) }}>已有文件夹</button>
        <button type="button" aria-pressed={create} onClick={() => { setCreate(true); setProblem(undefined) }}>新建文件夹</button>
      </div>}
      {mode === 'relink' && <><div className="field">当前路径<code className="path-block">{project?.root_path}</code></div>
        <p className="muted">确认新路径是同一个项目移动后的位置。会话和运行历史会保留。</p></>}
      {requiresPath && <div className="field"><label htmlFor="project-path">{create ? '父目录' : '文件夹路径'}</label>
        <div className="input-row"><input id="project-path" value={path} required placeholder="D:\\Projects\\example" onChange={e => setPath(e.target.value)} />
          <button type="button" className="button" disabled={busy} onClick={browse}><FolderOpen size={15} />浏览</button></div></div>}
      {mode === 'add' && create && <label className="field">文件夹名称<input required value={folder} onChange={e => setFolder(e.target.value)} />
        {path.trim() && folder.trim() && <code className="path-block">{path.trim().replace(/[\\/]+$/, '') + '\\' + folder.trim()}</code>}</label>}
      {(mode === 'add' || mode === 'settings') && <label className="field">项目名称
        <input required={mode === 'settings'} value={name} onChange={e => setName(e.target.value)} placeholder={defaultName || '默认使用文件夹名称'} />
      </label>}
      {mode === 'settings' && <label className="field">项目默认模型
        <select value={profile} onChange={e => setProfile(e.target.value)}>
          <option value="">跟随全局默认</option>
          {profiles.filter(p => usable(p) || p.profile_id === profile).map(p => <option key={p.profile_id} value={p.profile_id}>{p.name} · {p.model}{usable(p) ? '' : '（不可用）'}</option>)}
        </select>
      </label>}
      {mode === 'settings' && project && <>
        <ProjectMemorySettings key={project.project_id} projectId={project.project_id} />
        <ProjectEnvironmentDetails projectId={project.project_id} />
        <ProjectRuleSources projectId={project.project_id} />
      </>}
      {mode === 'archive' && <p>将「{project?.name}」从常用项目列表移除，保留历史和磁盘文件。可在已归档列表中恢复项目。</p>}
      {mode === 'restore' && <p>恢复「{project?.name}」。后端会重新检查文件夹路径。</p>}
      {problem != null && <Notice error>{errorText(problem)} {typeof existingPath === 'string' && <code>{existingPath}</code>}
        {typeof conflict === 'string' && <button type="button" className="button" onClick={() => openProject(conflict)}>打开已有项目</button>}
      </Notice>}
      <footer className="dialog-actions"><button type="button" className="button" onClick={close} disabled={busy}>取消</button>
        <button className={mode === 'archive' ? 'button destructive' : 'button primary'} disabled={busy || (requiresPath && !path.trim())}>
          {busy ? '处理中…' : mode === 'add' ? (create ? '创建项目' : '登记项目') : mode === 'settings' ? '保存设置' : names[mode]}
        </button></footer>
    </form>
  </Dialog>
}
