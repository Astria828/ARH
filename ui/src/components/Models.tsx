import { useState, type FormEvent } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Copy, FlaskConical, Plus, Trash2 } from 'lucide-react'
import { api, errorText, modelPath } from '../lib/api'
import { usable, type Capability, type Defaults, type DeleteResult, type Profile, type Project, type References, type RequestOptions, type Thread } from '../lib/types'
import { Dialog, Notice } from './ui'

const checks: Record<Capability, string> = { text: '文本', streaming: '流式文本', tools: '流式工具调用' }
const official = 'https://api.openai.com/v1'
const labels = { passed: '可用', untested: '待测试', failed: '测试失败' }

function ProfileEditor({ profile, close, save }: { profile: Profile | null; close: () => void; save: (profile: Profile, test: boolean) => Promise<void> }) {
  const [name, setName] = useState(profile?.name ?? '')
  const [provider, setProvider] = useState<Profile['provider']>(profile?.provider ?? 'openai')
  const [url, setUrl] = useState(profile?.base_url ?? '')
  const [model, setModel] = useState(profile?.model ?? '')
  const [secret, setSecret] = useState('')
  const [clear, setClear] = useState(false)
  const [options, setOptions] = useState<RequestOptions>(profile?.request_options ?? {})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const usesOfficial = provider === 'openai' && !(profile?.provider === 'openai' && profile.base_url !== official)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const test = (event.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'test'
    setBusy(true)
    setError('')
    try {
      const updated = await api<Profile>(profile ? modelPath(profile.profile_id) : '/model-profiles', profile ? 'PATCH' : 'POST', {
        name: name.trim(), provider, base_url: usesOfficial ? official : url.trim(), model: model.trim(),
        ...(secret.trim() ? { api_key: secret.trim() } : {}), ...(clear ? { clear_api_key: true } : {}),
        request_options: options,
      })
      setSecret('')
      await save(updated, test)
    } catch (err) { setError(errorText(err)) }
    finally { setBusy(false) }
  }
  return <Dialog title={profile ? '编辑模型' : '添加模型'} close={busy ? () => {} : close}>
    <form className="form-stack" onSubmit={submit}>
      <label className="field">配置名称<input required value={name} onChange={e => setName(e.target.value)} /></label>
      <label className="field">服务类型<select value={provider} onChange={e => setProvider(e.target.value as Profile['provider'])}>
        <option value="openai">OpenAI 官方</option><option value="custom">自定义兼容服务</option></select></label>
      <label className="field">Base URL<input type="url" required value={usesOfficial ? official : url} readOnly={usesOfficial} onChange={e => setUrl(e.target.value)} /></label>
      <label className="field">模型 ID<input required value={model} onChange={e => setModel(e.target.value)} /></label>
      <label className="field">API Key<input type="password" autoComplete="new-password" disabled={clear}
        placeholder={profile?.has_api_key ? '留空保留当前密钥 ' + (profile.api_key_hint ?? '') : '无鉴权服务可留空'} value={secret} onChange={e => setSecret(e.target.value)} /></label>
      {profile?.has_api_key && <label className="check-field"><input type="checkbox" checked={clear} onChange={e => { setClear(e.target.checked); setSecret('') }} />清除已保存的 API Key</label>}
      <details><summary>请求参数</summary><div className="option-grid">
        {([['timeout_s', '超时（秒）'], ['max_tokens', '最大输出 Token'], ['temperature', 'Temperature']] as const).map(([field, label]) =>
          <label className="field" key={field}>{label}<input type="number" value={options[field] ?? ''} step={field === 'max_tokens' ? 1 : 'any'}
            min={field === 'max_tokens' ? 1 : field === 'timeout_s' ? 0.1 : undefined} onChange={e => {
              const value = e.target.value
              setOptions(previous => ({ ...previous, [field]: value === '' ? undefined : Number(value) }))
            }} /></label>)}
      </div></details>
      {error && <Notice error>{error}</Notice>}
      <footer className="dialog-actions"><button type="button" className="button" disabled={busy} onClick={close}>取消</button>
        <button className="button" disabled={busy}>保存</button><button className="button primary" value="test" disabled={busy}>保存并测试</button></footer>
    </form>
  </Dialog>
}

function ProfileAction({ profile, mode, projects, threads, close, changed, open }: {
  profile: Profile; mode: 'delete' | 'copy'; projects: Project[]; threads: Thread[]
  close: () => void; changed: (updated?: Profile) => void; open: (project: string, thread?: string) => void
}) {
  const [name, setName] = useState(profile.name + ' 副本')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const refs = useQuery({
    queryKey: ['profile-references', profile.profile_id],
    queryFn: () => api<References>(modelPath(profile.profile_id) + '/references'), enabled: mode === 'delete' && !profile.deletion_pending,
    staleTime: 0,
  })
  const data = refs.data
  const blocked = data && Boolean(data.global_default || data.project_ids.length || data.thread_ids.length || data.active_run_ids.length)
  async function submit(e: FormEvent) {
    e.preventDefault()
    setError('')
    setBusy(true)
    try {
      if (mode === 'copy') {
        changed(await api<Profile>(modelPath(profile.profile_id) + '/copy', 'POST', { name: name.trim() }))
      } else {
        const result = await api<DeleteResult | undefined>(modelPath(profile.profile_id), 'DELETE')
        if (result?.deletion_pending) setError(result.deletion_error || '模型清理未完成，请重试。')
        changed()
      }
    } catch (err) {
      setError(errorText(err))
      if (mode === 'delete' && !profile.deletion_pending) void refs.refetch()
    }
    finally { setBusy(false) }
  }
  return <Dialog title={mode === 'copy' ? '复制模型配置' : '删除模型配置'} close={busy ? () => {} : close}>
    <form className="form-stack" onSubmit={submit}>
      {mode === 'copy' ? <><label className="field">配置名称<input required value={name} onChange={e => setName(e.target.value)} /></label>
        <p className="muted">副本需要单独保存凭据并完成连接测试。</p></> : <>
        <p>删除「{profile.name}」及保存的 API Key。历史运行仍保留当时的模型信息。</p>
        {!profile.deletion_pending && refs.isFetching && <Notice>正在检查引用…</Notice>}
        {!profile.deletion_pending && refs.error && <Notice error>{errorText(refs.error)} <button type="button" className="button" onClick={() => refs.refetch()}>重试</button></Notice>}
        {blocked && data && <div className="references">
          <strong>请先清除以下引用</strong>
          {data.global_default && <span>全局默认模型</span>}
          {data.project_ids.map(id => <button type="button" key={id} className="text-button" onClick={() => open(id)}>项目 · {projects.find(p => p.project_id === id)?.name ?? id}</button>)}
          {data.thread_ids.map(id => {
            const thread = threads.find(t => t.thread_id === id)
            return <button type="button" key={id} className="text-button" onClick={async () => {
              try {
                const target = thread ?? await api<Thread>('/threads/' + encodeURIComponent(id))
                open(target.project_id, id)
              } catch (err) { setError(errorText(err)) }
            }}>会话 · {thread?.title ?? id}</button>
          })}
          {data.active_run_ids.length > 0 && <span>{data.active_run_ids.length} 轮任务仍在等待、运行或停止中</span>}
        </div>}
      </>}
      {error && <Notice error>{error}</Notice>}
      <footer className="dialog-actions"><button type="button" className="button" disabled={busy} onClick={close}>取消</button>
        <button className={mode === 'delete' ? 'button destructive' : 'button primary'} disabled={busy || (mode === 'delete' && !profile.deletion_pending && (refs.isFetching || Boolean(refs.error) || !data || blocked))}>
          {mode === 'copy' ? '创建副本' : profile.deletion_pending ? '重试清理' : '确认删除'}
        </button></footer>
    </form>
  </Dialog>
}

function GitHubSettings() {
  const query = useQuery({ queryKey: ['github-credential'], queryFn: () => api<{ has_token: boolean; token_hint: string | null }>('/github/credential'), retry: false })
  const [secret, setSecret] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  async function update(remove: boolean) {
    setBusy(true)
    setError('')
    try {
      await api('/github/credential', remove ? 'DELETE' : 'PUT', remove ? undefined : { token: secret.trim() })
      setSecret('')
      await query.refetch()
    } catch (err) { setError(errorText(err)) }
    finally { setBusy(false) }
  }
  return <section className="settings-section">
    <h2>GitHub 凭据</h2><p className="muted">访问私有 Pull Request 或发布内容时使用。仅操作本地项目时可以留空。</p>
    {query.error && <Notice error>{errorText(query.error)} <button className="button" onClick={() => query.refetch()}>重试</button></Notice>}
    {query.data && <span className="muted">{query.data.has_token ? '已保存 ' + (query.data.token_hint ?? '') : '未保存 Token'}</span>}
    <form className="input-row" onSubmit={e => { e.preventDefault(); void update(false) }}>
      <input type="password" aria-label="GitHub Token" autoComplete="new-password" placeholder="GitHub Token" value={secret} onChange={e => setSecret(e.target.value)} />
      <button className="button primary" disabled={busy || !secret.trim()}>保存 Token</button>
      {query.data?.has_token && <button type="button" className="button" disabled={busy} onClick={() => {
        if (window.confirm('清除已保存的 GitHub Token？')) void update(true)
      }}>清除</button>}
    </form>
    {error && <Notice error>{error}</Notice>}
  </section>
}

export function Models({ profiles, defaults, projects, threads, refresh, open }: {
  profiles: Profile[]; defaults?: Defaults; projects: Project[]; threads: Thread[]
  refresh: () => void; open: (project: string, thread?: string) => void
}) {
  const [editor, edit] = useState<Profile | null | undefined>()
  const [action, setAction] = useState<{ profile: Profile; mode: 'delete' | 'copy' }>()
  const [busy, setBusy] = useState('')
  const [notice, setNotice] = useState<{ id: string; message: string }>()
  async function test(profile: Profile) {
    setBusy(profile.profile_id)
    setNotice(undefined)
    try { await api(modelPath(profile.profile_id) + '/test', 'POST') }
    catch (err) { setNotice({ id: profile.profile_id, message: errorText(err) }) }
    finally { setBusy(''); refresh() }
  }
  async function updateDefault(profile: string) {
    setBusy('global')
    setNotice(undefined)
    try { await api('/settings', 'PATCH', { default_model_profile_id: profile || null }) }
    catch (err) { setNotice({ id: 'global', message: errorText(err) }) }
    finally { setBusy(''); refresh() }
  }
  return <div className="settings-content">
    <div className="settings-intro"><div><h1>模型设置</h1><p className="muted">管理 OpenAI Chat Completions 兼容模型和本地凭据。</p></div>
      <button className="button primary" onClick={() => edit(null)}><Plus size={16} />添加模型</button></div>
    <section className="settings-section">
      <label className="field">全局默认模型<select value={defaults?.default_model_profile_id ?? ''} disabled={!defaults || busy === 'global'} onChange={e => void updateDefault(e.target.value)}>
        <option value="">未设置</option>{profiles.filter(p => usable(p) || p.profile_id === defaults?.default_model_profile_id)
          .map(p => <option key={p.profile_id} value={p.profile_id}>{p.name} · {p.model}{usable(p) ? '' : '（不可用）'}</option>)}</select></label>
      {notice?.id === 'global' && <Notice error>{notice.message}</Notice>}
    </section>
    <section className="settings-section">
      <h2>模型配置</h2><p className="muted">测试会向模型服务发送少量合成请求。三项均通过后可用于任务。</p>
      {profiles.length === 0 && <Notice>还没有模型配置。添加模型后，运行一次连接测试。</Notice>}
      <div className="profile-list">{profiles.map(p => <article className="profile" key={p.profile_id}>
        <div className="profile-head"><div><strong>{p.name}</strong><div className="muted mono">{p.model}</div></div>
          <span className={usable(p) ? 'status completed' : 'status'}>{p.deletion_pending ? '清理未完成' : labels[p.test_status]}</span></div>
        <div className="muted profile-url" title={p.base_url}>{p.base_url}</div>
        {p.deletion_pending ? <Notice error>{p.deletion_error || '可重试清理。'}</Notice> : <div className="check-items">
          {(Object.keys(checks) as Capability[]).map(check => {
            const result = p.test_detail?.[check]
            return <div key={check}><span className={result?.ok ? 'good' : result ? 'bad' : 'muted'}>{checks[check]} · {result ? result.ok ? '通过' : '失败' : '未测试'}</span>
              {result?.message && <p className="muted">{result.message}</p>}</div>
          })}
        </div>}
        {notice?.id === p.profile_id && <Notice error>{notice.message}</Notice>}
        <div className="actions">
          {!p.deletion_pending && <><button className="button" disabled={Boolean(busy)} onClick={() => edit(p)}>编辑</button>
            <button className="button" disabled={Boolean(busy)} onClick={() => void test(p)}><FlaskConical size={14} />{busy === p.profile_id ? '正在测试…' : '测试连接'}</button>
            <button className="button" disabled={Boolean(busy)} onClick={() => setAction({ profile: p, mode: 'copy' })}><Copy size={14} />复制</button></>}
          <button className="button" disabled={Boolean(busy)} onClick={() => setAction({ profile: p, mode: 'delete' })}><Trash2 size={14} />{p.deletion_pending ? '重试清理' : '删除'}</button>
        </div>
      </article>)}</div>
    </section>
    <GitHubSettings />
    {editor !== undefined && <ProfileEditor key={editor?.profile_id || 'new'} profile={editor} close={() => edit(undefined)} save={async (profile, check) => {
      edit(undefined)
      refresh()
      if (check) await test(profile)
    }} />}
    {action && <ProfileAction profile={action.profile} mode={action.mode} projects={projects} threads={threads} close={() => setAction(undefined)} open={open}
      changed={updated => { setAction(undefined); refresh(); if (updated) edit(updated) }} />}
  </div>
}
