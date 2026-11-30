import { useCallback, useState } from 'react'
import { dateLabel, json, route, useData } from './mailingData'
import './groupSearch.css'
import ParserSources from './ParserSources'
import ParserWebSearch, { CandidateVerification } from './ParserWebSearch'

const root = 'group-search'
const pageSize = 25
const defaults = {
  kinds: ['group', 'supergroup'], limit: 20, open_only: true, available_only: true, check_rights: true,
  language: '', geography: '', title: '', description: '', stop_words: '', min_members: '', max_members: '', max_slow_mode: '', min_online: '',
}
const labels = {
  group: 'Група', supergroup: 'Супергрупа', channel: 'Канал', open: 'Відкритий чат', limited: 'Частково обмежений',
  closed: 'Закритий чат', review: 'Потребує перевірки', unavailable: 'Недоступний', running: 'Виконується',
  paused: 'На паузі', stopped: 'Зупинено', completed: 'Завершено', started: 'Пошук створено',
  query_completed: 'Запит завершено', account_unavailable: 'Акаунт недоступний', rate_limit: 'Telegram обмежив запити',
  catalog_not_found: 'Публічне ім’я групи не знайдено',
  failed: 'Помилка', timeout: 'Час очікування вичерпано', unauthorized: 'Потрібна авторизація',
  available: 'Доступний', connected: 'Підключено', uk: 'Українська', ru: 'Російська',
  found: 'Знайдено', new: 'Нові', duplicates: 'Дублікати', errors: 'Помилки',
  text: 'Текст', photo: 'Фото', video: 'Відео', document: 'Документи', link_previews: 'Прев’ю посилань',
}
const known = value => value == null ? 'Невідомо' : value
const right = value => value == null ? 'Невідомо' : value ? 'Дозволено' : 'Заборонено'
const displayStatus = key => labels[key] ?? 'Невідомо'
const canUseAccount = account => account?.enabled && account.status === 'connected'
  && ['available', 'unknown', undefined].includes(account.availability?.state)
const counts = [['found', 'Знайдено'], ['new', 'Нові'], ['open', 'Відкриті'], ['closed', 'Закриті'],
  ['review', 'На перевірку'], ['duplicates', 'Дублікати'], ['errors', 'Помилки']]
const numericFilters = ['min_members', 'max_members', 'max_slow_mode', 'min_online', 'limit']

function Field({ label, children }) { return <label className="group-search-field">{label}{children}</label> }
function Check({ label, checked, onChange, disabled }) {
  return <label className="group-search-check"><input type="checkbox" checked={checked} disabled={disabled}
    onChange={event => onChange(event.target.checked)} />{label}</label>
}
function Card({ title, children }) { return <section><h2>{title}</h2>{children}</section> }
function Modal({ title, children, onClose }) {
  return <dialog ref={element => { if (element && !element.open) element.showModal() }} onClose={onClose} aria-label={title}>
    <div className="group-search-row"><h2>{title}</h2><button type="button"
      onClick={event => event.currentTarget.closest('dialog').close()}>Закрити</button></div>
    {children}
  </dialog>
}

function AccountPicker({ accounts, request, selected, choose, reload, onClose }) {
  const [query, setQuery] = useState('')
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [offset, setOffset] = useState(0)
  const filtered = accounts.filter(account => [account.id, account.name, account.phone, account.username]
    .some(value => String(value ?? '').toLocaleLowerCase('uk').includes(query.trim().toLocaleLowerCase('uk'))))
  return <Modal title="Вибір акаунта" onClose={onClose}>
    <Field label="Номер телефону, ID або username"><input value={query} onChange={event => {
      setQuery(event.target.value); setOffset(0)
    }} /></Field>
    {message && <p role="status">{message}</p>}
    {filtered.slice(offset, offset + 25).map(account => <div className="group-search-account" key={account.id}>
      <Check label={`${account.name || account.phone} · #${account.id}`} checked={selected === account.id}
        disabled={!canUseAccount(account)}
        onChange={checked => choose(checked ? account.id : 0)} />
      <small>{account.status === 'connected' ? 'Підключено' : 'Не підключено'} · {displayStatus(account.availability?.state)}
        {account.availability?.last_success_at && ` · ${dateLabel(account.availability.last_success_at)}`}</small>
      <button type="button" disabled={busy} onClick={async () => {
        setBusy(true)
        try {
          const result = await request(`accounts/${account.id}/check`, { method: 'POST' })
          setMessage(result.retry_after ? `Обмеження Telegram · ${result.retry_after} с` : 'Перевірку завершено. Стан оновлено.')
          reload()
        } catch (error) { setMessage(error.message) }
        finally { setBusy(false) }
      }}>Перевірити авторизацію</button>
    </div>)}
    {!filtered.length && <p>Акаунтів не знайдено.</p>}
    <Pager offset={offset} total={filtered.length} setOffset={setOffset} />
  </Modal>
}

function Pager({ offset, total, setOffset }) {
  return (offset > 0 || total > pageSize) && <div className="group-search-row">
    <button type="button" disabled={!offset} onClick={() => setOffset(offset - pageSize)}>Попередня</button>
    <span>{offset + 1}–{Math.min(offset + pageSize, total)} із {total}</span>
    <button type="button" disabled={offset + pageSize >= total} onClick={() => setOffset(offset + pageSize)}>Наступна</button>
  </div>
}

function Rights({ rights }) {
  return <dl className="group-search-metrics">{Object.entries(rights ?? {}).map(([key, value]) =>
    <div key={key}><dt>{displayStatus(key)}</dt><dd>{right(value)}</dd></div>)}</dl>
}

export default function GroupSearchPage({ apiUrl }) {
  const [account, setAccount] = useState(() => Number(localStorage.getItem('gramgpt.groupSearch.account')) || 0)
  const [showAccounts, setShowAccounts] = useState(false)
  const [queries, setQueries] = useState('')
  const [filters, setFilters] = useState(defaults)
  const [revision, setRevision] = useState(0)
  const [message, setMessage] = useState(null)
  const [busy, setBusy] = useState(false)
  const [view, setView] = useState('open')
  const [search, setSearch] = useState('')
  const [sort, setSort] = useState('recent')
  const [offset, setOffset] = useState(0)
  const [historyOffset, setHistoryOffset] = useState(0)
  const [ids, setIds] = useState([])
  const [all, setAll] = useState(false)
  const [focus, setFocus] = useState(null)
  const [preset, setPreset] = useState(0)
  const [presetName, setPresetName] = useState('')
  const [interval, setInterval] = useState('')
  const [catalogFilters, setCatalogFilters] = useState({ q: '', topic: '' })
  const [catalogOffset, setCatalogOffset] = useState(0)
  const rawRequest = useCallback(async (path, options) => {
    const sourceRequest = path.startsWith(root + '/sources/') || path.startsWith(root + '/web/')
    let response
    try {
      response = await fetch(`${apiUrl}/api/${path}`, options)
    } catch (error) {
      if (sourceRequest && error.name !== 'AbortError') {
        throw new Error('Не вдалося підключитися до сервера GramGPT для пошуку джерел.')
      }
      throw error
    }
    if (!response.ok) {
      const data = await response.json().catch(() => null)
      if (sourceRequest && response.status === 404 && data?.detail === 'Not Found') {
        throw new Error('Запущений сервер GramGPT не обслуговує API пошуку джерел. Перезапустіть GramGPT.')
      }
      if (sourceRequest && response.status >= 500) {
        throw new Error(`Сервер GramGPT повернув помилку пошуку джерел (HTTP ${response.status}).`)
      }
      throw new Error(typeof data?.detail === 'string' ? data.detail : 'Сервер відхилив операцію. Перевірте поля й стан пошуку.')
    }
    return response
  }, [apiUrl])
  const request = useCallback(async (path, options) => {
    const response = await rawRequest(path, options)
    return response.status === 204 ? null : response.json()
  }, [rawRequest])
  const reload = () => setRevision(value => value + 1)
  const accounts = useData(request, 'accounts', revision)
  const coordinator = useData(request, 'coordinator/status', revision, 3000)
  const latest = useData(request, root + '/runs?limit=1', revision, 1500)
  const run = latest.data?.[0]
  const running = run?.status === 'running'
  const active = running || run?.status === 'paused'
  const datasetRevision = `${revision}:${run?.id}:${run?.position}:${run?.status}`
  const catalog = useData(request, route(root + '/catalog', {
    ...catalogFilters, language: filters.language, country: filters.geography, min_members: filters.min_members,
    max_members: filters.max_members, offset: catalogOffset, limit: pageSize,
  }), datasetRevision, 5000)
  const catalogStats = useData(request, root + '/catalog/stats', revision, 5000)
  const catalogUnfiltered = ![catalogFilters.q, catalogFilters.topic, filters.language, filters.geography,
    filters.min_members, filters.max_members].some(value => value != null && String(value).trim())
  const groups = useData(request, route(root + '/groups', { view, q: search, sort, offset }), datasetRevision)
  const history = useData(request, route(root + '/runs', { offset: historyOffset, limit: pageSize }), datasetRevision)
  const events = useData(request, run ? `${root}/runs/${run.id}/events` : null, revision, active ? 1800 : 0)
  const presets = useData(request, root + '/presets', revision)
  const detail = useData(request, focus ? `${root}/groups/${focus}` : null, revision)
  const accountInfo = accounts.data?.find(item => item.id === account)
  const queryList = queries.split(/\r?\n/).map(value => value.trim()).filter(Boolean)
  const serverReady = coordinator.data?.running && coordinator.data?.automation?.enabled && !coordinator.data?.paused
  const canStart = canUseAccount(accountInfo)
  const chosen = { ids, all_filtered: all, q: search, view }
  const selected = all ? groups.data?.total ?? 0 : ids.length
  const updateFilter = (key, value) => {
    setFilters(current => ({ ...current, [key]: value }))
    setCatalogOffset(0)
  }
  const resetSelection = () => { setIds([]); setAll(false); setOffset(0) }
  const chooseAccount = id => { setAccount(id); localStorage.setItem('gramgpt.groupSearch.account', String(id)) }

  function options() {
    return { account_id: account, queries: queryList, filters: {
      ...filters, ...Object.fromEntries(numericFilters
        .map(key => [key, filters[key] === '' || filters[key] == null ? null : Number(filters[key])])),
    } }
  }
  async function perform(operation) {
    if (busy) return
    setBusy(true); setMessage(null)
    try { setMessage({ text: await operation() }) }
    catch (error) { setMessage({ error: true, text: error.message }) }
    finally { setBusy(false); reload() }
  }
  function send(path, data = {}, method = 'POST') {
    return request(root + '/' + path, json(method, data))
  }
  function enableCoordinator() {
    const enable = !coordinator.data.automation.enabled
    if (!window.confirm(enable ? 'Увімкнути спільну автоматизацію та координатор GramGPT? Інші погоджені завдання також можуть виконуватися.'
      : 'Запустити спільний координатор GramGPT?')) return
    perform(async () => {
      if (enable) await request('coordinator/automation', json('PUT', { enabled: true }))
      await request('coordinator/start', { method: 'POST' })
      return 'Координатор запущено.'
    })
  }
  function batch(action) {
    if (['clear', 'delete'].includes(action) && !window.confirm(action === 'clear'
      ? 'Очистити всю локальну базу знайдених груп?' : 'Видалити вибрані записи з локальної бази?')) return
    perform(async () => {
      const result = await send('batch/' + action, { ...chosen, account_id: account || null, confirmed: true })
      if (action !== 'recheck') resetSelection()
      return action === 'recheck' ? 'Перевірку прав додано до черги.' : `Записів оброблено: ${result.count}.`
    })
  }
  function exportData(format, scope) {
    perform(async () => {
      const selection = scope === 'chosen' ? chosen : {
        ...chosen, all_filtered: true, view: scope === 'filtered' ? view : scope, q: scope === 'filtered' ? search : '',
      }
      if (selection.view === 'open') selection.confirmed_only = true
      const response = await rawRequest(`${root}/export/${format === 'copy' ? 'txt' : format}`, json('POST', selection))
      if (format === 'copy') {
        await navigator.clipboard.writeText(await response.text())
        return 'Список посилань скопійовано.'
      }
      const url = URL.createObjectURL(await response.blob())
      const anchor = document.createElement('a')
      anchor.href = url; anchor.download = `telegram-groups.${format}`; anchor.click()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
      return 'Експорт підготовлено.'
    })
  }
  const [exportScope, setExportScope] = useState('open')
  function selectPreset(id) {
    const value = presets.data?.find(item => item.id === id)
    setPreset(id); setPresetName(value?.name ?? ''); setInterval(value?.interval_minutes ?? '')
    if (value) {
      chooseAccount(value.account_id); setQueries(value.queries.join('\n')); setFilters({ ...defaults, ...value.filters })
      setView(value.filters.open_only ? 'open' : 'all'); resetSelection()
    }
  }
  function savePreset(copy = false) {
    if (interval && !window.confirm('Увімкнути пошук за розкладом для цього акаунта?')) return
    perform(async () => {
      const data = { ...options(), name: presetName, interval_minutes: Number(interval) || null }
      const result = await send(preset && !copy ? `presets/${preset}` : 'presets', data, preset && !copy ? 'PUT' : 'POST')
      setPreset(result.id)
      return 'Заготовку збережено.'
    })
  }
  const fields = [['language', 'Мова'], ['geography', 'Географічна тематика'], ['min_members', 'Мін. учасників'],
    ['max_members', 'Макс. учасників'], ['title', 'Слова в назві'], ['description', 'Слова в описі'],
    ['stop_words', 'Стоп-слова через кому'], ['limit', 'Результатів на запит'], ['max_slow_mode', 'Макс. Slow Mode, с'],
    ['min_online', 'Мін. учасників онлайн']]
  return <div className="group-search">
    <Card title="Акаунт для пошуку">
      <div className="group-search-row">
        <button type="button" onClick={() => setShowAccounts(true)}>Вибрати акаунти</button>
        <span>{accountInfo ? `1 вибрано · ${accountInfo.name || '#' + account}` : '0 вибрано'}</span>
        <span>{serverReady ? 'Координатор працює' : 'Для виконання потрібен увімкнений координатор'}</span>
        {coordinator.data && !coordinator.data.automation.emergency_stopped
          && (!coordinator.data.running || !coordinator.data.automation.enabled)
          && <button type="button" disabled={busy} onClick={enableCoordinator}>Увімкнути координатор</button>}
        {coordinator.data?.paused_until && <span>Обмеження до {dateLabel(coordinator.data.paused_until)}</span>}
      </div>
    </Card>
    {showAccounts && <AccountPicker accounts={accounts.data ?? []} request={request} selected={account}
      choose={chooseAccount} reload={reload} onClose={() => setShowAccounts(false)} />}
    <ParserWebSearch request={request} accounts={accounts.data ?? []} />
    <CandidateVerification request={request} />
    <ParserSources request={request} accounts={accounts.data ?? []} canVerify={!busy && !active && canStart}
      onVerify={username => perform(async () => {
        await send('runs', { account_id: account, queries: ['@' + username],
          filters: { open_only: false, available_only: false, check_rights: true } })
        return 'Перевірку групи додано до черги.'
      })} />
    <details>
      <summary>Локальний каталог груп</summary>
      {catalogStats.data && <p>Унікальні групи: {catalogStats.data.unique} · Російськомовні: {catalogStats.data.russian}
        {catalogStats.data.sources.map(item => <span key={item.source}> · {item.source}: {item.groups}</span>)}</p>}
      <div className="group-search-row">
        {[['q', 'Назва, опис або username'], ['topic', 'Тема']].map(([key, label]) => <Field key={key} label={label}>
          <input value={catalogFilters[key]} maxLength={key === 'q' ? 160 : 120} onChange={event => {
            setCatalogFilters(current => ({ ...current, [key]: event.target.value })); setCatalogOffset(0)
          }} />
        </Field>)}
      </div>
      {catalog.error && <p role="alert">{catalog.error}</p>}
      {catalog.data && catalog.data.items.length === 0 && <p>Груп за цими параметрами не знайдено.</p>}
      <div className="group-search-table"><table>
        <thead><tr><th>Група</th><th>Тема</th><th>Походження</th><th>Перевірка</th></tr></thead>
        <tbody>{catalog.data?.items.map(item => <tr key={item.id}>
          <td>{item.title} · @{item.username}</td><td>{known(item.topic)}</td>
          <td>{item.origins.map(origin => <div key={JSON.stringify(origin)}>
            <a href={origin.url} target="_blank" rel="noreferrer">{origin.attribution}</a>
            {' · '}{origin.license}{' · '}{origin.observed_at ? dateLabel(origin.observed_at) : 'дата знімка невідома'}
          </div>)}</td>
          <td>{item.verification && <div>
            {displayStatus(item.verification.status)} · {dateLabel(item.verification.checked_at)}
            {' · '}Текст: {right(item.verification.text)}
            {item.verification.account_id === account && <> · Для акаунта: {right(item.verification.account_text)}</>}
          </div>}<button type="button" disabled={busy || active || !canStart} onClick={() => perform(async () => {
            await send('runs', { account_id: account, queries: ['@' + item.username],
              filters: { open_only: false, available_only: false, check_rights: true } })
            return 'Перевірку групи додано до черги.'
          })}>Перевірити права</button></td>
        </tr>)}</tbody>
      </table></div>
      <div className="group-search-row">
        <button type="button" disabled={!catalogOffset} onClick={() => setCatalogOffset(value => value - pageSize)}>Назад</button>
        {catalog.data?.items.length > 0 && <span aria-live="polite">
          {catalogOffset + 1}–{catalogOffset + catalog.data.items.length}
          {catalogUnfiltered && catalogStats.data ? ' із ' + catalogStats.data.unique.toLocaleString('uk-UA') : ''}
        </span>}
        <button type="button" disabled={catalog.data?.items.length !== pageSize}
          onClick={() => setCatalogOffset(value => value + pageSize)}>Далі</button>
      </div>
    </details>
    <details><summary>Заготовки пошуку</summary><div className="group-search-row">
      <Field label="Завантажити заготовку"><select value={preset} onChange={event => selectPreset(Number(event.target.value))}>
        <option value={0}>Нова заготовка</option>
        {presets.data?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></Field>
      <Field label="Назва заготовки"><input value={presetName} maxLength={120} onChange={event => setPresetName(event.target.value)} /></Field>
      <Field label="Розклад у хвилинах (порожньо — вимкнено)"><input type="number" min={60} max={43200}
        value={interval} onChange={event => setInterval(event.target.value)} /></Field>
      <button type="button" disabled={busy || !canStart || !queryList.length || !presetName.trim()} onClick={() => savePreset()}>Зберегти</button>
      <button type="button" disabled={busy || !preset || !presetName.trim()} onClick={() => savePreset(true)}>Копіювати під новою назвою</button>
      <button type="button" disabled={busy || !preset} onClick={() => {
        if (window.confirm('Видалити заготовку?')) perform(async () => {
          await send(`presets/${preset}`, {}, 'DELETE'); selectPreset(0); return 'Заготовку видалено.'
        })
      }}>Видалити заготовку</button>
    </div></details>
    <div className="group-search-columns">
      <Card title="Пошукові запити">
        <Field label="Один запит на рядок"><textarea rows={12} value={queries} maxLength={16100}
          placeholder={'Робота за кордоном\nВакансії у Швейцарії'} onChange={event => setQueries(event.target.value)} /></Field>
        <p>Запитів: {new Set(queryList.map(value => value.replace(/\s+/g, ' ').toLocaleLowerCase('uk'))).size}</p>
      </Card>
      <Card title="Фільтри й перевірка прав">
        <div className="group-search-row">{['group', 'supergroup', 'channel'].map(kind =>
          <Check key={kind} label={displayStatus(kind)} checked={filters.kinds.includes(kind)}
            onChange={yes => updateFilter('kinds', yes ? [...filters.kinds, kind] : filters.kinds.filter(value => value !== kind))} />)}</div>
        <div className="group-search-filters">{fields.map(([key, label]) => <Field key={key} label={label}>
          {key === 'language' ? <select value={filters.language ?? ''} onChange={event => updateFilter(key, event.target.value)}>
            <option value="">Усі</option><option value="uk">Українська</option><option value="ru">Російська</option>
          </select> : <input type={numericFilters.includes(key) ? 'number' : 'text'}
            value={filters[key] ?? ''} onChange={event => updateFilter(key, event.target.value)} />}
        </Field>)}</div>
        <div className="group-search-row">
          <Check label="Тільки відкриті чати" checked={filters.open_only} onChange={value => {
            setFilters(current => ({ ...current, open_only: value, check_rights: value || current.check_rights }))
            setView(value ? 'open' : 'all'); resetSelection()
          }} />
          <Check label="Перевіряти права" disabled={filters.open_only} checked={filters.check_rights} onChange={value => updateFilter('check_rights', value)} />
          <Check label="Тільки доступні" checked={filters.available_only} onChange={value => updateFilter('available_only', value)} />
        </div>
      </Card>
    </div>
    <Card title="Керування пошуком">
      <div className="group-search-row">
        <button type="button" className="group-search-primary" disabled={busy || active || !canStart || !queryList.length || !filters.kinds.length}
          onClick={() => perform(async () => {
            await send('runs', options()); return 'Запит на пошук збережено.'
          })}>Почати пошук</button>
        {[['pause', 'Пауза', running], ['resume', 'Відновити', run?.status === 'paused'],
          ['stop', 'Зупинити', active], ['repeat', 'Повторити пошук', run && !active]].map(([action, label, enabled]) =>
          <button key={action} type="button" disabled={busy || !enabled || run?.candidate_verification} onClick={() => perform(async () => {
            await send(`runs/${run.id}/${action}`); return 'Стан пошуку оновлено.'
          })}>{label}</button>)}
        <button type="button" disabled={busy || active || !selected || !canStart} onClick={() => batch('recheck')}>Перевірити вибрані групи</button>
        <button type="button" disabled={busy || active} onClick={() => batch('clear')}>Очистити базу</button>
        <button type="button" disabled={busy || !coordinator.data?.automation?.enabled} onClick={() => {
          if (window.confirm('Аварійно зупинити автоматизацію всього GramGPT?')) perform(async () => {
            await request('coordinator/emergency-stop', { method: 'POST' }); return 'Спільну автоматизацію зупинено.'
          })
        }}>Аварійна зупинка</button>
      </div>
      {message?.text && <p role={message.error ? 'alert' : 'status'}>{message.text}</p>}
      {[accounts, coordinator, latest, groups, events, presets, history, detail].map((result, index) =>
        result.error && <p key={index} role="alert">{result.error}</p>)}
      {run && <>
        <p>{displayStatus(run.status)} · {run.position}/{run.queries.length}
          {running && ` · ${run.queries[run.position] ?? ''}`}
          {` · ${run.elapsed_seconds} с`}</p>
        <progress aria-label="Прогрес пошуку" value={run.position} max={run.queries.length} />
      </>}
      <dl className="group-search-metrics">{counts.map(([key, label]) => <div key={key}><dt>{label}</dt><dd>{run?.counters[key] ?? 0}</dd></div>)}</dl>
    </Card>
    <Card title="Знайдені групи">
      <div className="group-search-row">
        <Field label="Назва, username, посилання або ID"><input value={search} maxLength={120} onChange={event => { setSearch(event.target.value); resetSelection() }} /></Field>
        <Field label="Показати"><select value={view} onChange={event => { setView(event.target.value); resetSelection() }}>
          {[['open', 'Підтверджені відкриті'], ['all', 'Усі результати'], ['closed', 'Закриті'], ['review', 'Потребують перевірки'],
            ['unavailable', 'Недоступні']].map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></Field>
        <Field label="Сортувати"><select value={sort} onChange={event => { setSort(event.target.value); setOffset(0) }}>
          <option value="recent">Дата перевірки</option><option value="title">Назва</option><option value="members">Кількість учасників</option>
        </select></Field>
        <button type="button" disabled={!groups.data?.total} onClick={() => { setAll(true); setIds([]) }}>Вибрати всі за фільтром</button>
        <button type="button" disabled={!selected} onClick={() => { setAll(false); setIds([]) }}>Скасувати вибір</button>
        <button type="button" disabled={busy || !selected} onClick={() => batch('catalog')}>Додати до каталогу</button>
        <button type="button" disabled={busy || active || !selected} onClick={() => batch('delete')}>Видалити вибрані</button>
        <span>Вибрано: {selected}</span>
      </div>
      <div className="group-search-table"><table>
        <thead><tr>{['Вибір', '№', 'Назва', 'Username', 'Посилання', 'Telegram ID', 'Учасники', 'Тип', 'Мова', 'Географія',
          'Текст', 'Фото', 'Відео', 'Прев’ю посилань', 'Slow Mode', 'Стан', 'Знайдено', 'Перевірено', 'Дії']
          .map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{groups.data?.items.map((row, index) => <tr key={row.id}>
          <td><input type="checkbox" aria-label={`Вибрати ${row.title}`} checked={all || ids.includes(row.id)} disabled={all}
            onChange={event => setIds(current => event.target.checked ? [...current, row.id].slice(0, 500) : current.filter(id => id !== row.id))} /></td>
          <td>{offset + index + 1}</td><td>{row.title}</td><td>{row.username ? '@' + row.username : '—'}</td>
          <td>{row.link ? <a href={row.link} target="_blank" rel="noreferrer">Відкрити в Telegram</a> : '—'}</td>
          {[row.id, known(row.members), displayStatus(row.kind), displayStatus(row.language), known(row.geography),
            right(row.rights.text), right(row.rights.photo), right(row.rights.video), right(row.rights.link_previews),
            row.slow_mode == null ? 'Невідомо' : `${row.slow_mode} с`, displayStatus(row.status),
            dateLabel(row.first_seen_at), dateLabel(row.checked_at)].map((value, column) => <td key={column}>{value}</td>)}
          <td><button type="button" onClick={() => setFocus(row.id)}>Деталі</button>{row.link &&
            <button type="button" onClick={() => perform(async () => { await navigator.clipboard.writeText(row.link); return 'Посилання скопійовано.' })}>Копіювати</button>}</td>
        </tr>)}
        {!groups.data?.items.length && <tr><td colSpan={19}>Записів за цим фільтром немає.</td></tr>}</tbody>
      </table></div>
      <Pager offset={offset} total={groups.data?.total ?? 0} setOffset={setOffset} />
      <div className="group-search-row">
        <Field label="Обсяг експорту"><select value={exportScope} onChange={event => setExportScope(event.target.value)}>
          <option value="open">Підтверджені відкриті</option><option value="all">Усі групи</option>
          <option value="filtered">Після фільтрації</option><option value="chosen">Вибрані</option>
        </select></Field>
        {['txt', 'csv', 'xlsx', 'copy'].map(format => <button key={format} type="button" disabled={busy || (exportScope === 'chosen' && !selected)}
          onClick={() => exportData(format, exportScope)}>
          {format === 'copy' ? 'Копіювати список посилань' : `Експорт ${format.toUpperCase()}`}</button>)}
      </div>
    </Card>
    {focus && <Modal title="Деталі групи" onClose={() => setFocus(null)}>{detail.data && <>
      <strong>{detail.data.title}</strong><p>{detail.data.description || 'Опис недоступний.'}</p>
      <p>Пошукові запити: {detail.data.queries.join(', ') || '—'}</p><h3>Загальні права учасників</h3><Rights rights={detail.data.rights} />
      <h3>Права акаунта №{detail.data.checked_account_id}</h3><Rights rights={detail.data.account_rights} />
      <p>Потрібне членство: {detail.data.membership_required ? 'Так' : 'Ні'} · Реклама: {right(detail.data.advertising_allowed)} ·
        Учасників онлайн: {known(detail.data.online_count)}</p>
      <p>Пишуть лише адміністратори: {detail.data.admins_only == null ? 'Невідомо' : detail.data.admins_only ? 'Так' : 'Ні'}</p>
    </>}</Modal>}
    <details><summary>Журнал пошуку</summary><ul>{events.data?.map((event, index) => <li key={index}>
      {dateLabel(event.at)} · {displayStatus(event.category)} · запит №{event.position + 1}
    </li>)}</ul></details>
    <details><summary>Історія запусків</summary>
      {history.data?.map(row => <details key={row.id}><summary>№{row.id} · {dateLabel(row.started_at)} · {displayStatus(row.status)}</summary>
        <p>Акаунт №{row.account_id ?? '—'} · Завершення: {dateLabel(row.finished_at)}</p><p>{row.queries.join(' · ')}</p>
        <p>{counts.map(([key, label]) => `${label}: ${row.counters[key] ?? 0}`).join(' · ')}</p>
        <p>Типи: {row.filters.kinds.map(displayStatus).join(', ')}</p>
        <ul>{fields.filter(([key]) => row.filters[key] != null && row.filters[key] !== '').map(([key, label]) =>
          <li key={key}>{label}: {key === 'language' ? displayStatus(row.filters[key]) : row.filters[key]}</li>)}
          <li>Тільки відкриті чати: {row.filters.open_only ? 'Так' : 'Ні'}</li>
          <li>Тільки доступні: {row.filters.available_only ? 'Так' : 'Ні'}</li>
          <li>Перевірка прав: {row.filters.check_rights ? 'Так' : 'Ні'}</li>
        </ul>
      </details>)}
      <Pager offset={historyOffset} total={historyOffset + (history.data?.length ?? 0) + (history.data?.length === pageSize ? 1 : 0)}
        setOffset={setHistoryOffset} />
    </details>
  </div>
}
