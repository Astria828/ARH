import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { Archive, ChevronDown, Folder, FolderPlus, PanelLeftClose, PanelLeftOpen, Plus, Settings, Terminal, Unplug } from 'lucide-react'
import { ApiError, api, errorText, threadPath } from './lib/api'
import { lookup, submitPending, type Accepted, type Pending, type Selection } from './lib/pendingPrompts'
import { active, statusLabels, type Defaults, type Profile, type Project, type Thread, type ThreadDetail } from './lib/types'
import { Models } from './components/Models'
import { ProjectDialog } from './components/Projects'
import { Workspace } from './components/Workspace'
import { Notice } from './components/ui'

function readSelection(): Selection {
  const search = new URLSearchParams(location.search)
  return { project: search.get('project'), thread: search.get('thread'), settings: search.get('view') === 'settings' }
}

function useSelection() {
  const [selection, setSelection] = useState(readSelection)
  const current = useRef(selection)
  useEffect(() => {
    const pop = () => { current.current = readSelection(); setSelection(current.current) }
    window.addEventListener('popstate', pop)
    return () => window.removeEventListener('popstate', pop)
  }, [])
  const navigate = useCallback((next: Selection, replace = false) => {
    const search = new URLSearchParams()
    if (next.project) search.set('project', next.project)
    if (next.thread) search.set('thread', next.thread)
    if (next.settings) search.set('view', 'settings')
    const url = '/' + (search.size ? '?' + search.toString() : '')
    if (location.pathname + location.search !== url) {
      if (replace) history.replaceState(null, '', url)
      else history.pushState(null, '', url)
    }
    current.current = next
    setSelection(next)
  }, [])
  return { selection, current, navigate }
}

const draftKey = (project: string | null, thread: string | null) => JSON.stringify([project, thread])
type ProjectMode = 'add' | 'settings' | 'relink' | 'archive' | 'restore'

export function App() {
  const session = useQuery({ queryKey: ['session'], queryFn: () => api('/session'), retry: false })
  const [expired, setExpired] = useState(false)
  useEffect(() => {
    const expire = () => setExpired(true)
    window.addEventListener('arh-auth-expired', expire)
    return () => window.removeEventListener('arh-auth-expired', expire)
  }, [])
  if (session.isPending) return <div className="center-screen gate"><Terminal size={25} /><h1>正在连接 ARH</h1></div>
  if (!session.data || expired) return <div className="center-screen gate">
    <Unplug size={30} /><h1>连接到本地 ARH</h1><p>{expired ? '本地令牌已失效，请通过启动器重新打开 ARH。' : errorText(session.error)}</p>
    <button className="button" onClick={() => { setExpired(false); void session.refetch() }}>重新连接</button>
  </div>
  return <Workbench connectionError={session.error ? errorText(session.error) : undefined} reconnect={() => void session.refetch()} />
}

function Workbench({ connectionError, reconnect }: { connectionError?: string; reconnect: () => void }) {
  const { selection, current, navigate } = useSelection()
  const client = useQueryClient()
  const projects = useQuery({ queryKey: ['projects'], queryFn: () => api<Project[]>('/projects?status=all'), refetchInterval: 6500 })
  const profiles = useQuery({ queryKey: ['profiles'], queryFn: () => api<Profile[]>('/model-profiles') })
  const defaults = useQuery({ queryKey: ['defaults'], queryFn: () => api<Defaults>('/settings') })
  const allProjects = projects.data ?? []
  const project = allProjects.find(p => p.project_id === selection.project)
  const activeProjects = allProjects.filter(p => p.status === 'active')
  const archivedProjects = allProjects.filter(p => p.status === 'archived')
  const [threadLimits, setThreadLimits] = useState<Record<string, number>>({})
  const queries = useQueries({ queries: allProjects.map(p => {
    const limit = threadLimits[p.project_id] ?? 50
    return {
      queryKey: ['threads', p.project_id, limit],
      queryFn: ({ signal }: { signal: AbortSignal }) => api<Thread[]>('/threads?project_id=' + encodeURIComponent(p.project_id) + '&limit=' + limit, 'GET', undefined, signal),
      refetchInterval: (query: { state: { data?: Thread[] } }) => query.state.data?.some(t => active(t.latest_run_status)) ? 2100 : 5200,
    }
  }) })
  const threads = queries.flatMap(query => query.data ?? [])
  const projectThreads = queries[allProjects.findIndex(p => p.project_id === selection.project)]
  const threadQuery = useQuery({
    queryKey: ['thread', selection.thread],
    queryFn: ({ signal }) => api<ThreadDetail>(threadPath(selection.thread!), 'GET', undefined, signal),
    enabled: Boolean(project && selection.thread), retry: false,
    refetchInterval: (query) => active(query.state.data?.latest_run_status) ? 2500 : 6000,
  })
  const thread = selection.project === threadQuery.data?.project_id ? threadQuery.data : undefined
  const [sidebarOpen, setSidebarOpen] = useState(() => window.innerWidth >= 900)
  const [showArchived, setArchived] = useState(false)
  const [menu, setMenu] = useState(false)
  const [projectDialog, setProjectDialog] = useState<{ mode: ProjectMode; project?: Project }>()
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [pending, setPending] = useState<Record<string, Pending>>({})
  const pendingRef = useRef<Record<string, Pending>>({})
  const currentKey = draftKey(selection.project, selection.thread)
  const refresh = useCallback(() => {
    for (const key of ['projects', 'threads', 'thread', 'profiles', 'defaults', 'run', 'profile-references']) {
      void client.invalidateQueries({ queryKey: [key] })
    }
  }, [client])
  useEffect(() => {
    const first = projects.data?.find(p => p.status === 'active')
    if (!current.current.project && !current.current.settings && first) {
      navigate({ project: first.project_id, thread: null, settings: false }, true)
    }
  }, [projects.data, current, navigate])

  function openProject(project: string, thread?: string) {
    setProjectDialog(undefined)
    setMenu(false)
    if (allProjects.find(p => p.project_id === project)?.status === 'archived') setArchived(true)
    navigate({ project, thread: thread ?? null, settings: false })
    if (window.innerWidth < 900) setSidebarOpen(false)
  }
  function showSettings() { navigate({ ...current.current, settings: true }) }
  function updatePending(key: string, item?: Pending) {
    const next = { ...pendingRef.current }
    if (item) next[key] = item
    else delete next[key]
    pendingRef.current = next
    setPending(next)
  }
  function feedback(key: string, message: string) {
    setErrors(previous => ({ ...previous, [key]: message }))
  }
  function accepted(item: Pending, result: Accepted) {
    updatePending(item.key)
    setDrafts(previous => previous[item.key]?.trim() === item.content ? { ...previous, [item.key]: '' } : previous)
    const key = draftKey(result.project_id, result.thread_id)
    feedback(item.key, '')
    feedback(key, '')
    client.setQueryData<ThreadDetail>(['thread', result.thread_id], previous => previous
      ? { ...previous, latest_run_status: result.status, latest_run_id: result.run_id } : previous)
    refresh()
    if (!current.current.settings && draftKey(current.current.project, current.current.thread) === item.key) {
      navigate({ project: result.project_id, thread: result.thread_id, settings: false }, !current.current.thread)
    }
  }
  async function deliver(item: Pending, checkFirst = false, resend = true) {
    updatePending(item.key, { ...item, state: 'sending', error: undefined })
    feedback(item.key, '')
    let posting = false
    try {
      if (checkFirst) {
        const found = await lookup(item.id)
        if (found) { accepted(item, found); return }
        if (!resend) {
          updatePending(item.key, { ...item, state: 'unknown', error: '暂未找到原提交。可以使用同一提交编号重试。' })
          return
        }
      }
      posting = true
      accepted(item, await submitPending(item))
    } catch (error) {
      if (error instanceof ApiError && error.status >= 400 && error.status < 500 && posting) {
        updatePending(item.key)
        feedback(item.key, errorText(error))
        refresh()
        return
      }
      try {
        const found = await lookup(item.id)
        if (found) { accepted(item, found); return }
      } catch { /* The original request remains available for another lookup. */ }
      updatePending(item.key, { ...item, state: 'unknown', error: '未能确认提交结果。' + errorText(error) })
    }
  }
  function submit(content: string, model?: string | null, parent?: string) {
    if (!project || pendingRef.current[currentKey] || active(thread?.latest_run_status)) return
    const id = crypto.randomUUID()
    const text = content.trim()
    const item: Pending = {
      key: currentKey, id, content: text, state: 'sending',
      endpoint: parent && thread ? threadPath(thread.thread_id) + '/continue'
        : thread ? threadPath(thread.thread_id) + '/stream-message' : '/threads/stream-message',
      body: {
        content: text, client_request_id: id, ...(!thread ? { project_id: project.project_id } : {}),
        ...(model !== undefined ? { model_profile_id: model } : {}), ...(parent ? { from_run_id: parent } : {}),
      },
    }
    void deliver(item)
  }
  const renderProject = (p: Project) => {
    const running = threads.filter(item => item.project_id === p.project_id && active(item.latest_run_status)).length
    return <button key={p.project_id} className={'nav-item ' + (selection.project === p.project_id && !selection.settings ? 'on' : '')}
      onClick={() => openProject(p.project_id)} title={p.root_path}>
      {p.status === 'archived' ? <Archive size={16} /> : <Folder size={16} />}<span className="ellipsize">{p.name}</span>
      {running > 0 && <small>{running} 轮运行中</small>}
    </button>
  }
  let page: ReactNode
  if (selection.settings) page = <div className="settings-scroll">
    {(profiles.error || defaults.error) && <Notice error>{errorText(profiles.error || defaults.error)} <button className="button" onClick={refresh}>重试</button></Notice>}
    {(profiles.isPending || defaults.isPending) ? <div className="center-screen"><p>正在读取模型设置…</p></div>
      : <Models profiles={profiles.data ?? []} defaults={defaults.data} projects={allProjects} threads={threads} refresh={refresh} open={openProject}/>}
  </div>
  else if (project) page = <Workspace key={currentKey} project={project} thread={thread}
    loading={Boolean(selection.thread && threadQuery.isPending)} loadError={threadQuery.error ?? (threadQuery.data && !thread ? new Error('会话不属于当前项目。') : null)}
    profiles={profiles.data ?? []} defaults={defaults.data} draft={drafts[currentKey] ?? ''} setDraft={text => setDrafts(prev => ({ ...prev, [currentKey]: text }))}
    pending={pending[currentKey]} submit={submit} check={resend => {
      const item = pendingRef.current[currentKey]
      if (item?.state === 'unknown') void deliver(item, true, resend)
    }} error={errors[currentKey]} feedback={message => feedback(currentKey, message)} onTerminal={refresh} showSettings={showSettings}
    closeThread={() => openProject(project.project_id)} rebind={() => setProjectDialog({ mode: 'relink', project })} />
  else page = <div className="center-screen">
    <div className="welcome-icon"><FolderPlus size={26} /></div>
    <h1>{projects.isPending ? '正在读取本地项目' : '打开一个项目'}</h1>
    {projects.error ? <Notice error>{errorText(projects.error)} <button className="button" onClick={refresh}>重试</button></Notice>
      : <p className="muted">添加已有文件夹，或新建空目录作为 ARH 的工作区。</p>}
    <button className="button primary" onClick={() => setProjectDialog({ mode: 'add' })}><Plus size={16} />添加项目</button>
  </div>

  return <div className={'app-shell ' + (sidebarOpen ? 'with-sidebar' : '')}>
    {sidebarOpen && <aside className="sidebar" aria-label="工作台导航">
      <div className="brand"><div className="brand-mark"><Terminal size={19} strokeWidth={2.4} /></div><strong>ARH</strong>
        <button className="icon" aria-label="收起侧栏" onClick={() => setSidebarOpen(false)}><PanelLeftClose size={17} /></button></div>
      <div className="sidebar-scroll">
        <div className="section-label"><h2>本地项目</h2><button className="icon" title="添加项目" aria-label="添加项目" onClick={() => setProjectDialog({ mode: 'add' })}><Plus size={17} /></button></div>
        {activeProjects.map(renderProject)}
        {!projects.isPending && activeProjects.length === 0 && <p className="sidebar-empty">还没有项目</p>}
        {archivedProjects.length > 0 && <><button className="nav-item archived-toggle" aria-expanded={showArchived}
          onClick={() => setArchived(!showArchived)}><Archive size={15} /><span>已归档</span><ChevronDown size={14} className={showArchived ? 'flipped' : ''} /></button>
          {showArchived && archivedProjects.map(renderProject)}</>}
        {project && <div className="threads-nav">
          <div className="section-label"><h2>项目会话</h2>{project.status === 'active' && <button className="icon" title="新建会话" aria-label="新建会话" onClick={() => openProject(project.project_id)}><Plus size={17} /></button>}</div>
          {projectThreads?.isPending && <p className="sidebar-empty">正在读取会话…</p>}
          {projectThreads?.error && <button className="text-button sidebar-empty" onClick={() => projectThreads.refetch()}>会话读取失败，重试</button>}
          {projectThreads?.data?.length === 0 && <p className="sidebar-empty">暂无会话</p>}
          {projectThreads?.data?.map(t => <button key={t.thread_id} className={'nav-item thread-item ' + (!selection.settings && selection.thread === t.thread_id ? 'on' : '')}
            onClick={() => openProject(project.project_id, t.thread_id)} title={t.title}>
            <span className="ellipsize">{t.title}</span>{(t.deletion_pending || t.latest_run_status) && <small>{t.deletion_pending ? '清理未完成' : statusLabels[t.latest_run_status!]}</small>}
          </button>)}
          {projectThreads?.data?.length === (threadLimits[project.project_id] ?? 50) && <button className="text-button sidebar-empty" onClick={() => {
            setThreadLimits(previous => ({ ...previous, [project.project_id]: (previous[project.project_id] ?? 50) + 50 }))
          }}>加载更早会话</button>}
        </div>}
      </div>
      <div className="sidebar-foot"><button className={'nav-item ' + (selection.settings ? 'on' : '')} onClick={showSettings}><Settings size={17} /><span>模型设置</span></button></div>
    </aside>}
    <main className="main-view">
      <header className="topbar">
        {!sidebarOpen && <button className="icon" aria-label="展开侧栏" onClick={() => setSidebarOpen(true)}><PanelLeftOpen size={19} /></button>}
        <div className="breadcrumbs">
          {project && <><Folder size={16} /><span className="ellipsize" title={project.root_path}>{project.name}</span><span className="slash">/</span></>}
          <span>{selection.settings ? '模型设置' : '工作台'}</span>
        </div>
        {selection.settings && <button className="button" onClick={() => navigate({ ...current.current, settings: false })}>返回工作台</button>}
        {!selection.settings && project && <div className="project-menu">
          <button className="button" aria-expanded={menu} onClick={() => setMenu(!menu)}><Settings size={15} />项目设置<ChevronDown size={13} /></button>
          {menu && <div className="menu-items">
            {(['settings', 'relink', project.status === 'active' ? 'archive' : 'restore'] as const).map(mode =>
              <button key={mode} onClick={() => { setMenu(false); setProjectDialog({ mode, project }) }} disabled={mode !== 'settings' && mode !== 'restore'
                && threads.some(t => t.project_id === project.project_id && active(t.latest_run_status))}>
                {{ settings: '名称与默认模型', relink: '重新绑定路径', archive: '归档项目', restore: '恢复项目' }[mode]}
              </button>)}
          </div>}
        </div>}
      </header>
      {connectionError && <Notice error>{connectionError} <button className="button" onClick={reconnect}>重新连接</button></Notice>}
      {page}
    </main>
    {projectDialog && <ProjectDialog key={projectDialog.mode} mode={projectDialog.mode} project={projectDialog.project} profiles={profiles.data ?? []}
      close={() => setProjectDialog(undefined)} openProject={openProject} saved={updated => {
        client.setQueryData<Project[]>(['projects'], previous => [
          ...(previous ?? []).filter(item => item.project_id !== updated.project_id), updated,
        ])
        refresh()
        setProjectDialog(undefined)
        if (updated.status === 'archived') setArchived(true)
        if (projectDialog.mode === 'add') openProject(updated.project_id)
      }} />}
  </div>
}
