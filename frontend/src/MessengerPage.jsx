import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { LayoutTemplate, RefreshCw, Settings, Users, WifiOff } from 'lucide-react'
import MessengerAccounts from './MessengerAccounts'
import MessengerDialogs from './MessengerDialogs'
import MessengerChat from './MessengerChat'
import MessengerSide from './MessengerSide'
import MessengerTemplates from './MessengerTemplates'
import MessengerSettings, { beep } from './MessengerSettings'
import { Banner, EmptyState, Toasts } from './MessengerUi'
import { MESSENGER_CONTRACT, STALE_SERVER, messengerRequest, timeText } from './messengerData'
import './opsTheme.css'
import './messenger.css'

const POLL = 4000
const FRESH_MS = 15 * 60 * 1000

function useStored(key, initial) {
  const [value, setValue] = useState(() => {
    try { const raw = localStorage.getItem(key); return raw === null ? initial : JSON.parse(raw) } catch { return initial }
  })
  useEffect(() => { try { localStorage.setItem(key, JSON.stringify(value)) } catch { /* сховище недоступне */ } }, [key, value])
  return [value, setValue]
}

export default function MessengerPage({ apiUrl, openAccounts }) {
  const request = useMemo(() => messengerRequest(apiUrl), [apiUrl])
  const [info, setInfo] = useState(null)
  const [offline, setOffline] = useState('')
  const [health, setHealth] = useState(null)
  const [accounts, setAccounts] = useState(null)
  const [dialogs, setDialogs] = useState(null)
  const [counts, setCounts] = useState(null)
  const [tags, setTags] = useState(null)
  const [templates, setTemplates] = useState(null)
  const [loading, setLoading] = useState(false)
  const [account, setAccount] = useStored('gramgpt_messages_account', null)
  const [tab, setTab] = useStored('gramgpt_messages_tab', 'all')
  const [tagFilter, setTagFilter] = useState(null)
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const [activeId, setActiveId] = useStored('gramgpt_messages_dialog', null)
  const [active, setActive] = useState(null)
  const [text, setText] = useState('')
  const [collapsed, setCollapsed] = useStored('gramgpt_messages_accounts_collapsed', false)
  const [side, setSide] = useStored('gramgpt_messages_side', null)
  const [infoTab, setInfoTab] = useState('profile')
  const [aiTab, setAiTab] = useState('reply')
  const [translateSeed, setTranslateSeed] = useState(null)
  const [modal, setModal] = useState(null)
  const [error, setError] = useState('')
  const [toasts, setToasts] = useState([])
  const [syncError, setSyncError] = useState('')
  const revision = info?.revision ?? 0
  const locked = Boolean(info) && info.contract !== MESSENGER_CONTRACT
  const seen = useRef(null)
  const reading = useRef(new Set())
  const withoutUnread = useCallback(rows => rows.map(row => reading.current.has(row.id) ? { ...row, unread: 0, unread_mark: false } : row), [])
  const accountsRef = useRef([])
  useEffect(() => { accountsRef.current = accounts ?? [] }, [accounts])

  // Стан сервера: дешевий опит /info; списки перечитуються лише коли змінився revision.
  useEffect(() => {
    const run = { stopped: false, timer: null }
    const tick = async () => {
      try { setInfo(await request('info')); setOffline('') }
      catch (failure) { setOffline(failure.message.startsWith('Помилка запиту') || failure.message.includes('fetch') ? 'Сервер GramGPT недоступний.' : failure.message) }
      if (!run.stopped) run.timer = setTimeout(tick, POLL)
    }
    tick()
    return () => { run.stopped = true; clearTimeout(run.timer) }
  }, [request])
  useEffect(() => {
    const run = { live: true }
    const check = () => fetch(`${apiUrl}/api/health`).then(response => response.json()).then(next => { if (run.live) setHealth(next) }, () => {})
    check()
    const timer = setInterval(check, 60000)
    return () => { run.live = false; clearInterval(timer) }
  }, [apiUrl])

  useEffect(() => { const timer = setTimeout(() => setQuery(search), 250); return () => clearTimeout(timer) }, [search])

  const loadAccounts = useCallback(async () => {
    try { setAccounts(await request('accounts')) } catch (failure) { setError(failure.message) }
  }, [request])
  const loadTags = useCallback(async () => { try { setTags(await request('tags')) } catch (failure) { setError(failure.message) } }, [request])
  const loadTemplates = useCallback(async () => { try { setTemplates(await request('templates')) } catch (failure) { setError(failure.message) } }, [request])
  const loadDialogs = useCallback(async () => {
    const params = new URLSearchParams({ tab, limit: '500' })
    if (account !== null) params.set('account_id', String(account))
    if (query.trim()) params.set('search', query.trim())
    if (tagFilter !== null) params.set('tag_id', String(tagFilter))
    setLoading(true)
    try {
      const [list, tabCounts] = await Promise.all([request(`dialogs?${params}`), request(`dialogs/counts${account !== null ? `?account_id=${account}` : ''}`)])
      setDialogs({ ...list, rows: withoutUnread(list.rows) }); setCounts(tabCounts)
    } catch (failure) { setError(failure.message) }
    finally { setLoading(false) }
  }, [request, tab, account, query, tagFilter, withoutUnread])
  const loadActive = useCallback(async () => {
    if (!activeId) { setActive(null); return }
    try { setActive(await request(`dialogs/${activeId}`)) }
    catch (failure) { if (failure.status === 404) { setActiveId(null); setActive(null) } else setError(failure.message) }
  }, [request, activeId, setActiveId])

  useEffect(() => { loadTags(); loadTemplates() }, [loadTags, loadTemplates])
  useEffect(() => { loadDialogs() }, [loadDialogs])
  useEffect(() => { loadAccounts() }, [loadAccounts, revision])
  useEffect(() => { if (revision) loadDialogs() }, [revision]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { loadActive() }, [loadActive, revision])

  // Чернетка поля введення відновлюється для кожного діалогу окремо.
  const draftFor = useRef(null)
  useEffect(() => {
    if (active && draftFor.current !== active.id) { draftFor.current = active.id; setText(active.draft ?? '') }
  }, [active])

  // Сповіщення про нові вхідні: лише після першого знімка, без вимкнених діалогів і акаунтів.
  useEffect(() => {
    if (!info) return
    const run = { live: true }
    request('dialogs?tab=unread&limit=100').then(list => {
      if (!run.live) return
      const snapshot = Object.fromEntries(list.rows.map(row => [row.id, row.last_at]))
      const previous = seen.current
      seen.current = snapshot
      if (!previous) return
      const notify = info.notifications ?? {}
      // Лише справді нові: первинна звірка історії не має засипати сповіщеннями про давні повідомлення.
      const fresh = list.rows.filter(row => !row.last_out && !row.muted && row.last_at && row.last_at !== previous[row.id]
        && Date.now() - Date.parse(row.last_at) < FRESH_MS
        && (accountsRef.current.find(item => item.id === row.account_id)?.notify ?? true))
      if (!fresh.length) return
      if (notify.sound) beep()
      if (notify.visual) {
        setToasts(current => [...current, ...fresh.slice(0, 3).map(row => ({ key: `${row.id}-${row.last_at}`, id: row.id, title: `${row.title} · ${row.account}`, text: row.preview }))].slice(-4))
      }
      if (notify.system && typeof Notification !== 'undefined' && Notification.permission === 'granted' && document.hidden) {
        for (const row of fresh.slice(0, 3)) new Notification(`${row.title} · ${row.account}`, { body: row.preview, tag: `gramgpt-${row.id}` })
      }
    }, () => {})
    return () => { run.live = false }
  }, [revision]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!toasts.length) return undefined
    const timer = setTimeout(() => setToasts(current => current.slice(1)), 6000)
    return () => clearTimeout(timer)
  }, [toasts])

  const open = row => { setActiveId(row.id); setActive(current => current?.id === row.id ? current : null) }
  const refreshAll = useCallback(async () => { await Promise.all([loadDialogs(), loadActive(), loadAccounts()]) }, [loadDialogs, loadActive, loadAccounts])

  const onAction = useCallback(async (dialog, action) => {
    if (locked) { setError(STALE_SERVER); return }
    try {
      if (typeof action === 'object') await request(`dialogs/${dialog.id}/tags`, 'PUT', { tag_ids: action.tags })
      else await request(`dialogs/${dialog.id}/actions`, 'POST', { action })
      await Promise.all([refreshAll(), loadTags()])
    } catch (failure) { setError(failure.message) }
  }, [request, locked, refreshAll, loadTags])

  // Прочитання: лічильники зникають одразу, сервер позначає в Telegram і базі; після відповіді — перерахунок із сервера.
  const markRead = useCallback(async (dialog, maxId) => {
    const drop = dialog.unread || (dialog.unread_mark ? 1 : 0)
    reading.current.add(dialog.id)
    setDialogs(current => current && { ...current, rows: withoutUnread(current.rows) })
    setActive(current => current?.id === dialog.id ? { ...current, unread: 0, unread_mark: false } : current)
    setCounts(current => current && { ...current, unread: Math.max(0, (current.unread ?? 0) - 1) })
    setAccounts(current => current && current.map(row => row.id === dialog.account_id ? { ...row, unread: Math.max(0, (row.unread ?? 0) - drop) } : row))
    setInfo(current => current && { ...current, totals: { ...current.totals, unread: Math.max(0, current.totals.unread - drop) } })
    try { await request(`dialogs/${dialog.id}/actions`, 'POST', { action: 'read', max_id: maxId }) }
    finally {
      reading.current.delete(dialog.id)
      refreshAll()
      request('info').then(setInfo, () => {})
    }
  }, [request, refreshAll, withoutUnread])

  const startSync = async () => {
    setSyncError('')
    try { await request('sync', 'POST'); setInfo(await request('info')) }
    catch (failure) { setSyncError(failure.status === 409 && failure.code !== 'contract_mismatch' ? 'Оновлення вже виконується.' : failure.message) }
  }

  const toggleSide = (mode, force) => setSide(current => (current === mode && !force ? null : mode))
  const settings = info?.general
  const sync = info?.sync
  const receiver = info?.receiver
  const live = receiver?.enabled && receiver.total > 0
  const syncState = sync?.running ? 'running' : sync?.errors ? 'error' : live ? (receiver.online === receiver.total ? 'ok' : 'warn')
    : sync?.finished_at ? 'ok' : 'idle'
  const syncTitle = [live ? `Нові повідомлення надходять автоматично: на зв'язку ${receiver.online} з ${receiver.total} акаунтів.`
    : sync && !sync.auto ? 'Автоматичне отримання вимкнено в налаштуваннях.' : null,
  sync?.finished_at ? `Повна звірка: ${timeText(sync.finished_at)}.` : null].filter(Boolean).join(' ')
  const accountName = account !== null ? accounts?.find(row => row.id === account)?.name : null
  const noAccounts = accounts !== null && accounts.length === 0

  return <section className="ops msg" aria-label="Повідомлення" data-density={settings?.density ?? 'comfortable'} data-avatars={settings?.avatars !== false}
    style={{ '--msg-font': `${settings?.font_size ?? 14}px` }}>
    <header className="msg-top">
      <h1>Повідомлення</h1>
      <div className="msg-metrics" aria-label="Показники">
        <span className="msg-metric">Акаунтів підключено <strong>{info ? info.totals.accounts_connected : '—'}</strong></span>
        <span className="msg-metric" data-tone="accent">Непрочитані <strong>{info ? info.totals.unread : '—'}</strong></span>
        <span className="msg-metric" data-tone="warn">Без відповіді <strong>{info ? info.totals.unanswered : '—'}</strong></span>
      </div>
      <div className="msg-top-actions">
        <span className="msg-sync" data-state={syncState} role="status" aria-label="Стан синхронізації" title={syncTitle || undefined}>
          <span className="msg-sync-dot" />
          {sync?.running ? `Синхронізація ${sync.done}/${sync.total}…` : sync?.errors ? `Помилки синхронізації: ${sync.errors}`
            : live ? `На зв'язку ${receiver.online}/${receiver.total}`
            : sync?.finished_at ? `Оновлено о ${timeText(sync.finished_at)}` : sync && !sync.auto ? 'Отримання вимкнено' : 'Не синхронізовано'}
        </span>
        <button type="button" className="msg-icon" aria-label="Оновити" title="Оновити діалоги з Telegram" disabled={locked || sync?.running} onClick={startSync}>
          <RefreshCw size={16} className={sync?.running ? 'spin' : undefined} /></button>
        <button type="button" className="msg-icon" aria-label="Шаблони" title="Керування шаблонами" onClick={() => setModal({ kind: 'templates' })}><LayoutTemplate size={16} /></button>
        <button type="button" className="msg-icon" aria-label="Налаштування" title="Налаштування" onClick={() => setModal({ kind: 'settings', section: 'general' })}><Settings size={16} /></button>
      </div>
    </header>
    {(locked || health?.code_stale || offline || error || syncError) && <div style={{ display: 'grid', gap: 6 }}>
      {locked && <Banner tone="danger">{STALE_SERVER}</Banner>}
      {!locked && health?.code_stale && <Banner tone="warn">Сервер GramGPT працює на застарілому коді (змінено: {health.changed_files?.join(', ') || 'коміт'}). Перезапустіть GramGPT: scripts/stop.ps1, потім scripts/start.ps1.</Banner>}
      {offline && <Banner tone="danger" action={<button type="button" className="ops-btn ops-btn-small" onClick={() => request('info').then(next => { setInfo(next); setOffline('') }, () => {})}>Повторити</button>}>
        <WifiOff size={14} /> {offline} Дані можуть бути неактуальними.</Banner>}
      {error && <Banner tone="danger" action={<button type="button" className="ops-btn ops-btn-small" onClick={() => setError('')}>Закрити</button>}>{error}</Banner>}
      {syncError && <Banner tone="warn" action={<button type="button" className="ops-btn ops-btn-small" onClick={() => setSyncError('')}>Закрити</button>}>{syncError}</Banner>}
    </div>}
    {noAccounts
      ? <div className="msg-panel"><EmptyState icon={Users} title="Немає підключених Telegram-акаунтів"
        action={openAccounts && <button type="button" className="ops-btn ops-btn-primary" onClick={openAccounts}>Перейти до «Акаунтів»</button>}>
        Підключіть акаунт у розділі «Акаунти». Повторна авторизація вже підключених акаунтів не потрібна.</EmptyState></div>
      : <div className="msg-body" data-accounts={collapsed ? 'collapsed' : 'expanded'} data-side={side && active ? 'open' : 'closed'} data-chat={active ? 'open' : 'closed'}>
        <MessengerAccounts apiUrl={apiUrl} accounts={accounts} selected={account} totals={info?.totals}
          onSelect={id => { setAccount(id); setTagFilter(null) }} collapsed={collapsed} onCollapse={() => setCollapsed(value => !value)} />
        <MessengerDialogs apiUrl={apiUrl} request={request} data={dialogs} loading={loading} tab={tab} setTab={setTab} search={search} setSearch={setSearch}
          tagFilter={tagFilter} setTagFilter={setTagFilter} tags={tags} onTagsChanged={loadTags} activeId={activeId} onOpen={open} onAction={onAction}
          counts={counts} rowHeight={settings?.density === 'compact' ? 54 : 68} showAvatar={settings?.avatars !== false} accountName={accountName} />
        <MessengerChat key={active?.id ?? 'none'} apiUrl={apiUrl} request={request} dialog={active} revision={revision} settings={settings} locked={locked}
          text={text} setText={setText} onAction={onAction} onToggleSide={toggleSide} side={side} info={info} templates={templates}
          onOpenTemplates={() => setModal({ kind: 'templates' })} onError={setError} onDialogChanged={refreshAll} onRead={markRead}
          onTranslateText={value => { setTranslateSeed(value); setAiTab('translate'); setSide('ai') }} />
        <MessengerSide apiUrl={apiUrl} request={request} mode={side ?? 'info'} setMode={setSide} dialog={active} revision={revision} tags={tags}
          onTagsChanged={loadTags} onDialogChanged={refreshAll} info={info} text={text} setText={setText} translateSeed={translateSeed}
          onClose={() => setSide(null)} onSettings={() => setModal({ kind: 'settings', section: 'ai' })}
          infoTab={infoTab} setInfoTab={setInfoTab} aiTab={aiTab} setAiTab={setAiTab} />
      </div>}
    {modal?.kind === 'templates' && <MessengerTemplates request={request} data={templates} reload={loadTemplates} dialog={active}
      onInsert={value => setText(current => current.trim() ? `${current}\n${value}` : value)} onClose={() => setModal(null)} />}
    {modal?.kind === 'settings' && <MessengerSettings apiUrl={apiUrl} request={request} initial={modal.section} accounts={accounts} info={info}
      reloadAccounts={loadAccounts} onSaved={async () => setInfo(await request('info'))} onClose={() => setModal(null)} />}
    <Toasts items={toasts} onOpen={item => setActiveId(item.id)} onDismiss={key => setToasts(current => current.filter(row => row.key !== key))} />
  </section>
}
