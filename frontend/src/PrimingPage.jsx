import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { useStoredState } from './accountStatus'
import { Badge, Empty, Spinner, Tabs } from './OpsUi'
import { SaveState } from './StatusBadge'
import { Modal } from './PrimingUi'
import PrimingNewTask from './PrimingNewTask'
import PrimingTasks from './PrimingTasks'
import PrimingResults from './PrimingResults'
import PrimingJournal from './PrimingJournal'
import PrimingPairTest from './PrimingPairTest'
import { useDraftState } from './uiHooks'
import { opsRequest, usePolling } from './operationsData'
import { cleanConfig, defaultConfig, modeText, smartTime } from './primingData'
import './priming.css'

const TABS = ['new', 'tasks', 'results', 'log']

function DraftsModal({ request, currentId, onOpen, onClose, onDeleted }) {
  const [editing, setEditing] = useState(null)
  const loadDrafts = useCallback(() => request('priming/drafts'), [request])
  const { data, error, refresh: load } = usePolling(loadDrafts, 'drafts')
  const rows = data ?? (error ? [] : null)
  const call = handler => async () => {
    try { await handler(); await load(); return null } catch (failure) { return failedAction(failure) }
  }
  return <Modal title="Чернетки праймінгу" onClose={onClose} footer={<span className="ops-help">Відкриття чернетки лише заповнює форму — нічого не запускається.</span>}>
    {error && <div className="ops-alert" data-tone="danger">{error}</div>}
    {rows === null ? <Spinner /> : rows.length ? <div className="ops-table-wrap">
      <table className="ops-table" aria-label="Чернетки">
        <thead><tr><th>Назва</th><th>Змінено</th><th>Створено</th><th>Дії</th></tr></thead>
        <tbody>{rows.map(row => <tr key={row.id} data-selected={row.id === currentId || undefined}>
          <td>{editing?.id === row.id ? <div className="ops-row" style={{ flexWrap: 'nowrap' }}>
            <input className="ops-input" aria-label="Нова назва чернетки" value={editing.name} maxLength={120}
              onChange={event => setEditing({ ...editing, name: event.target.value })} />
            <ActionButton type="button" className="ops-btn ops-btn-small ops-btn-primary" disabled={!editing.name.trim()} disabledReason="Вкажіть назву."
              onClick={call(async () => { await request(`priming/drafts/${row.id}`, 'PUT', { name: editing.name }); setEditing(null) })}>Зберегти</ActionButton>
          </div> : <strong>{row.name}</strong>}{row.id === currentId && <> <Badge tone="accent">відкрита</Badge></>}</td>
          <td>{smartTime(row.updated_at)}</td>
          <td>{smartTime(row.created_at)}</td>
          <td><div className="ops-row">
            <ActionButton type="button" className="ops-btn ops-btn-small ops-btn-primary" onClick={async () => {
              try { onOpen(await request(`priming/drafts/${row.id}`)); return null } catch (failure) { return failedAction(failure) }
            }}>Відкрити</ActionButton>
            <button type="button" className="ops-btn ops-btn-small" onClick={() => setEditing({ id: row.id, name: row.name })}>Перейменувати</button>
            <ActionButton type="button" className="ops-btn ops-btn-small" onClick={call(() => request(`priming/drafts/${row.id}/duplicate`, 'POST'))}>Дублювати</ActionButton>
            <ActionButton type="button" className="ops-btn ops-btn-small" disabled={!row.has_previous} disabledReason="Попереднього ручного збереження немає."
              onClick={async () => {
                try {
                  const restored = await request(`priming/drafts/${row.id}/restore-previous`, 'POST')
                  if (row.id === currentId) onOpen(restored)
                  await load()
                  return null
                } catch (failure) { return failedAction(failure) }
              }}>Повернути попередню</ActionButton>
            <ActionButton type="button" className="ops-btn ops-btn-small ops-btn-danger" onClick={async () => {
              if (!window.confirm(`Видалити чернетку «${row.name}»?`)) return null
              try { await request(`priming/drafts/${row.id}`, 'DELETE'); onDeleted(row.id); await load(); return null } catch (failure) { return failedAction(failure) }
            }}>Видалити</ActionButton>
          </div></td>
        </tr>)}</tbody>
      </table>
    </div> : <Empty title="Збережених чернеток немає">Натисніть «Зберегти чернетку».</Empty>}
  </Modal>
}

export default function PrimingPage({ apiUrl }) {
  const request = useMemo(() => opsRequest(apiUrl), [apiUrl])
  const [storedTab, setTab] = useStoredState('priming.tab', 'new')
  const tab = TABS.includes(storedTab) ? storedTab : 'new'
  const [taskId, setTaskId] = useStoredState('priming.task', null)
  const [resultsTask, setResultsTask] = useStoredState('priming.resultsTask', null)
  const [draftId, setDraftId] = useStoredState('priming.draftId', null)
  const [config, setConfig, local] = useDraftState('priming.newTask', () => defaultConfig())
  const [info, setInfo] = useState(null)
  const [accounts, setAccounts] = useState(null)
  const [revision, setRevision] = useState(0)
  const [drafts, setDrafts] = useState(false)
  const [pairTest, setPairTest] = useState(false)
  const [server, setServer] = useState({ state: null, savedAt: null })
  const form = useMemo(() => cleanConfig(config), [config])
  const update = useCallback(patch => setConfig(previous => ({ ...cleanConfig(previous), ...patch })), [setConfig])

  const loadInfo = useCallback(async () => {
    try {
      const next = await request('priming/batch/info')
      setInfo(next)
      return next
    } catch { return null }
  }, [request])
  const fresh = useRef(!local.restored && !draftId)
  useEffect(() => {
    request('priming/batch/info').then(next => {
      setInfo(next)
      // Нова форма без збереженої чернетки отримує наступний номер завдання.
      if (fresh.current) setConfig(previous => ({ ...previous, name: next.next_name }))
    }, () => {})
  }, [request, setConfig])
  useEffect(() => {
    const load = () => request('priming/batch/accounts').then(setAccounts).catch(() => setAccounts(previous => previous ?? []))
    load()
    const timer = setInterval(load, 30000)
    return () => clearInterval(timer)
  }, [request])
  const loadTasks = useCallback(async () => {
    const [count, list] = await Promise.all([request('priming/tasks/active-count'), request('priming/tasks?limit=100')])
    return { active: count.active, list }
  }, [request])
  const overview = usePolling(loadTasks, revision, data => data?.active > 0).data
  const active = overview?.active ?? 0
  const tasks = overview?.list ?? null

  // Автозбереження відкритої серверної чернетки (точка відновлення змінюється лише ручним збереженням).
  const serialized = JSON.stringify(form)
  const savedConfig = useRef(null)
  useEffect(() => {
    if (!draftId || serialized === savedConfig.current) return undefined
    const timer = setTimeout(async () => {
      setServer(previous => ({ ...previous, state: 'saving' }))
      try {
        await request(`priming/drafts/${draftId}`, 'PUT', { config: JSON.parse(serialized), autosave: true })
        savedConfig.current = serialized
        setServer({ state: 'saved', savedAt: new Date().toISOString() })
      } catch (failure) {
        setServer({ state: 'error', error: failure.message })
        if (/не знайдено/i.test(failure.message)) setDraftId(null)
      }
    }, 1500)
    return () => clearTimeout(timer)
  }, [draftId, serialized, request, setDraftId])

  const openDraft = draft => {
    const next = cleanConfig({ ...draft.config, name: draft.name })
    savedConfig.current = JSON.stringify(next)
    fresh.current = false
    setConfig(next)
    setDraftId(draft.id)
    setServer({ state: 'saved', savedAt: draft.updated_at })
    setDrafts(false)
    setTab('new')
  }
  const saveDraft = async () => {
    try {
      const name = form.name.trim() || 'Праймінг'
      const row = draftId
        ? await request(`priming/drafts/${draftId}`, 'PUT', { name, config: form })
        : await request('priming/drafts', 'POST', { name, config: form })
      savedConfig.current = serialized
      fresh.current = false
      setDraftId(row.id)
      setServer({ state: 'saved', savedAt: row.updated_at })
      return null
    } catch (failure) {
      if (/не знайдено/i.test(failure.message)) setDraftId(null)
      return failedAction(failure)
    }
  }
  const resetForm = async () => {
    const next = await loadInfo()
    savedConfig.current = null
    setDraftId(null)
    setServer({ state: null, savedAt: null })
    local.clear(defaultConfig(next?.next_name))
  }
  const started = async task => {
    setTaskId(task.id)
    setResultsTask(task.id)
    setRevision(value => value + 1)
    const next = await loadInfo()
    // Після запуску форма отримує новий номер, а список отримувачів очищується від випадкового повтору.
    savedConfig.current = null
    setDraftId(null)
    setServer({ state: null, savedAt: null })
    setConfig(previous => ({ ...cleanConfig(previous), name: next?.next_name ?? previous.name, recipients_text: '' }))
    setTab('tasks')
  }

  const tabs = [['new', 'Новий тест'], ['tasks', 'Завдання', active, 'accent'], ['results', 'Результати'], ['log', 'Журнал']]
  const saveState = draftId ? server : local
  return <section className="ops pr pr-page" aria-label="Праймінг">
    <header className="pr-header">
      <div className="pr-title">
        <Badge tone={form.mode === 'real' ? 'accent' : 'info'} dot>{modeText[form.mode]}</Badge>
        {tab === 'new' && <SaveState state={saveState.state} savedAt={saveState.savedAt} error={saveState.error} />}
      </div>
      <div className="pr-header-actions">
        <button type="button" className="ops-btn ops-btn-ghost" onClick={() => setPairTest(true)}>Тест пари акаунтів</button>
        <button type="button" className="ops-btn" onClick={() => setDrafts(true)}>Відкрити чернетку</button>
        <ActionButton type="button" className="ops-btn ops-btn-primary" disabled={!form.name.trim()} disabledReason="Вкажіть назву завдання."
          onClick={saveDraft}>Зберегти чернетку</ActionButton>
      </div>
    </header>
    <Tabs label="Розділи праймінгу" tabs={tabs} value={tab} onChange={setTab} />
    {tab === 'new' && <>
      {draftId && <p className="ops-help">Відкрито серверну чернетку — зміни зберігаються автоматично.
        {' '}<button type="button" className="ops-btn ops-btn-small ops-btn-ghost" onClick={resetForm}>Нова форма</button></p>}
      <PrimingNewTask request={request} info={info} config={form} update={update} onStarted={started} accounts={accounts} />
    </>}
    {tab === 'tasks' && <PrimingTasks request={request} apiUrl={apiUrl} info={info} taskId={taskId} setTaskId={setTaskId} revision={revision}
      onChanged={() => setRevision(value => value + 1)}
      onResults={id => { setResultsTask(id); setTab('results') }} onDuplicate={openDraft} />}
    {tab === 'results' && <PrimingResults request={request} apiUrl={apiUrl} info={info} taskId={resultsTask} setTaskId={setResultsTask} tasks={tasks} />}
    {tab === 'log' && <PrimingJournal request={request} apiUrl={apiUrl} info={info} tasks={tasks} taskId={taskId} accounts={accounts} />}
    {drafts && <DraftsModal request={request} currentId={draftId} onOpen={openDraft} onClose={() => setDrafts(false)}
      onDeleted={id => { if (id === draftId) { setDraftId(null); setServer({ state: null, savedAt: null }) } }} />}
    {pairTest && <PrimingPairTest request={request} onClose={() => setPairTest(false)} />}
  </section>
}
