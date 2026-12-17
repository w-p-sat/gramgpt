import ActionButton from './ActionButton'
import { actionFetch as fetch, failedAction } from './buttonActions'
import { useCallback, useEffect, useState } from 'react'
import { SaveState } from './StatusBadge'
import { useAutosave, useUnsavedWarning } from './uiHooks'
import { why } from './uiState'
import { connectionLabel, technicalLabels, workLabels } from './accountStates'
import { accountRequest, dateTime, useAccountDirectory } from './accountStatus'
import { AccountStatusBadge } from './AccountStatusBadge'
import { dateLabel, json, route, useData } from './mailingData'
import { Hours } from './MailingControls'
import { lazy, Suspense } from 'react'

const AccountProfileBulk = lazy(() => import('./AccountProfileBulk'))

const cards = [
  ['all', 'Усього акаунтів'], ['connected', 'Підключені'], ['running', 'У роботі'],
  ['idle', 'Вільні'], ['pending', 'Очікують завдання'], ['restricted', 'Тимчасово обмежені'],
  ['spam_block', 'SpamBlock'], ['banned', 'Заблоковані'], ['authorization', 'Проблеми авторизації'],
  ['disconnected', 'Не підключені'], ['unknown', 'Статус невідомий'],
]
const columns = [
  ['name', 'Акаунт'], ['username', 'Username'], ['status', 'Підключення'], ['technical', 'Сесія та антиспам-статус'],
  ['module', 'Модуль'], ['task_id', 'Завдання'], ['today', 'Сьогодні'], ['day', '24 години'],
  ['pending', 'Навантаження'], ['latest', 'Остання активність'], ['reason', 'Обмеження'], ['retry_at', 'Відновлення'],
]
const taskTypes = { group_search: 'Пошук груп', parser_read: 'Парсер повідомлень', publication: 'Публікація',
  monitoring: 'Моніторинг', sync: 'Синхронізація', inbound: 'Вхідне звернення', ai_analysis: 'Аналіз' }
const taskStates = { running: 'У роботі', completed: 'Завершено', pending: 'У черзі', failed: 'Помилка', retry: 'Повтор' }
const restrictions = { rate_limit: 'FloodWait', slow_mode: 'Повільний режим чату', flood_wait: 'FloodWait' }
const historyStates = { connected: 'Підключений', not_connected: 'Не підключений', disabled: 'Вимкнено' }
const historySources = { coordinator: 'Координатор', local: 'Локальні налаштування', telegram_check: 'Перевірка Telegram' }
const pageSize = 25
const empty = []

function Deadline({ value, instant }) {
  if (!value) return '—'
  const left = Math.max(0, Math.ceil((Date.parse(value) - instant) / 1000))
  const countdown = [Math.floor(left / 3600), Math.floor(left / 60) % 60, left % 60]
    .map(unit => String(unit).padStart(2, '0')).join(':')
  return <>{dateLabel(value)}<br /><small>{left ? countdown : 'Очікує перевірки доступності'}</small></>
}

function AccountDetail({ id, request, modules, modulePages, navigate, revision, refresh, close, instant }) {
  const directory = useAccountDirectory()
  const [offset, setOffset] = useState(0)
  const [errorsOnly, setErrorsOnly] = useState(false)
  const [name, setName] = useState(null)
  const [country, setCountry] = useState(null)
  const [hours, setHours] = useState(undefined)
  const [showHours, setShowHours] = useState(false)
  const [message, setMessage] = useState('')
  const result = useData(request, route(`account-dashboard/${id}`, { history: errorsOnly ? 'errors' : 'all', offset }), revision, 5000)
  const data = result.data
  const hoursPath = `accounts/${id}/work-hours`
  const savedHours = useData(request, showHours ? hoursPath : null, revision)
  async function change(operation) {
    try { await operation(); setMessage('Збережено.'); refresh() }
    catch (error) { setMessage(error.message); return failedAction(error) }
  }
  // Назва й країна — лише підписи акаунта, тому зберігаються автоматично; робочі години — кнопкою.
  const labels = data ? { name: name ?? data.name, country: country ?? data.country ?? '' } : null
  const labelSave = useAutosave(labels, value => request(`account-dashboard/${id}`, json('PATCH', {
    name: value.name.trim(), ...(country !== null && { country: value.country }),
  })).then(saved => { refresh(); return saved }), {
    enabled: Boolean(data), blocked: labels && !labels.name.trim() ? 'вкажіть назву акаунта.' : '',
  })
  useUnsavedWarning(hours !== undefined)
  return <section className="account-dashboard" aria-label="Деталі акаунта">
    <div className="account-bar"><h3>{data?.name ?? `Акаунт №${id}`}</h3><ActionButton type="button" onClick={close}>Закрити деталі</ActionButton></div>
    {result.error && <p role="alert">{result.error}</p>}
    {data && <>
      <p>{connectionLabel(data)} · {technicalLabels[data.technical]} · {workLabels[data.workload]} ·
        {data.checked_at ? ` Перевірка Telegram ${dateLabel(data.checked_at)}` : ' Перевірку не збережено'}</p>
      <p>Антиспам-статус: <AccountStatusBadge status={directory.statuses.get(data.id)} details /></p>
      {data.reason && <p>{restrictions[data.reason] ?? 'Обмеження Telegram'} · <Deadline value={data.retry_at} instant={instant} /></p>}
      <div className="account-bar">
        <label>Назва<input maxLength={100} value={name ?? data.name} onChange={event => setName(event.target.value)} /></label>
        <label>Країна<input maxLength={100} value={country ?? data.country ?? ''} onChange={event => setCountry(event.target.value)} /></label>
        <SaveState state={labelSave.state} savedAt={labelSave.savedAt} error={labelSave.error} />
        <ActionButton type="button" disabled={(name === null && country === null) || !(name ?? data.name).trim()}
          disabledReason={why([[!(name ?? data.name).trim(), 'Вкажіть назву акаунта.'], [true, 'Змін немає: назву й країну вже збережено.']])}
          onClick={() => change(() => request(`account-dashboard/${id}`, json('PATCH', {
            name: name ?? data.name, ...(country !== null && { country }),
          })))}>Зберегти налаштування</ActionButton>
        <ActionButton type="button" onClick={() => change(() => request(`accounts/${id}/enabled`,
          json('PATCH', { enabled: !data.enabled })))}>{data.enabled ? 'Вимкнути акаунт' : 'Увімкнути акаунт'}</ActionButton>
        <ActionButton type="button" disabled={!data.enabled || Boolean(data.reason) || data.paused || Boolean(data.task_id)}
          disabledReason={why([[!data.enabled, 'Акаунт вимкнено.'], [Boolean(data.reason), 'Діє обмеження Telegram — дочекайтеся часу повтору.'],
            [data.paused, 'Акаунт призупинено.'], [Boolean(data.task_id), `Для акаунта вже виконується завдання №${data.task_id}.`]])}
          onClick={() => change(() => request(`accounts/${id}/check`, { method: 'POST' }))}>Перевірити авторизацію</ActionButton>
        <ActionButton type="button" onClick={() => setShowHours(!showHours)}>Робочі години</ActionButton>
      </div>
      {showHours && savedHours.error && <p role="alert">{savedHours.error}</p>}
      {showHours && savedHours.path && <>
        <Hours title="Робочі години акаунта" value={hours === undefined ? savedHours.data : hours} onChange={setHours} />
        <div className="account-bar"><ActionButton type="button" disabled={hours === undefined}
          disabledReason="Змін немає: робочі години вже збережено." onClick={async () => {
            const result = await change(() => request(hoursPath, json(hours === null ? 'DELETE' : 'PUT', hours)))
            if (!result) setHours(undefined)
            return result
          }}>Зберегти години</ActionButton>
          <SaveState state={hours !== undefined ? 'manual' : null} error="робочі години впливають на автоматичні завдання, тому зберігаються кнопкою." /></div>
      </>}
      {message && <p role="status">{message}</p>}
      <p>Виконано сьогодні {data.today} · за 24 години {data.day} · за 7 днів {data.week} · усього {data.completed}</p>
      <h4>Призначення</h4>
      <ul>{data.assignments.map(item => <li key={`${item.module}:${item.id}:${item.name}`}>
        <ActionButton type="button" className="account-link" onClick={() => navigate(modulePages[item.module])}>
          {modules[item.module]} · {item.name}
        </ActionButton>
      </li>)}</ul>
      {!data.assignments.length && <p className="account-muted">Збережених призначень немає.</p>}
      <h4>Активні завдання та черга</h4>
      <ul>{data.tasks.map(task => <li key={task.id}>№{task.id} · {taskTypes[task.type]} · {taskStates[task.status]}</li>)}</ul>
      <div className="account-bar"><h4>Журнал завдань</h4><label><input type="checkbox" checked={errorsOnly}
        onChange={event => { setErrorsOnly(event.target.checked); setOffset(0) }} /> Тільки помилки</label></div>
      <ul>{data.history.map(event => <li key={`${event.id}:${event.attempt}`}>№{event.id} · {dateLabel(event.at)} ·
        {taskTypes[event.type]} · {taskStates[event.status]}{event.error ? ` · ${restrictions[event.error] ?? 'Помилка завдання'}` : ''}</li>)}</ul>
      <div className="account-bar">
        <ActionButton type="button" disabled={!offset} onClick={() => setOffset(offset - 30)}>Попередні записи</ActionButton>
        <ActionButton type="button" disabled={data.history.length < 30} onClick={() => setOffset(offset + 30)}>Наступні записи</ActionButton>
      </div>
      <h4>Історія технічних статусів</h4>
      <ul>{data.status_history.map((event, index) => <li key={`${event.at}:${index}`}>{dateLabel(event.at)} ·
        {technicalLabels[event.state] ?? restrictions[event.state] ?? historyStates[event.state] ?? technicalLabels.unknown} ·
        {historySources[event.source]}</li>)}</ul>
    </>}
  </section>
}

export default function AccountDashboard({ apiUrl, navigate }) {
  const directory = useAccountDirectory()
  const [revision, setRevision] = useState(0)
  const [instant, setInstant] = useState(Date.now)
  const [filter, setFilter] = useState('all')
  const [query, setQuery] = useState('')
  const [submittedQuery, setSubmittedQuery] = useState('')
  const [order, setOrder] = useState({ key: 'name', direction: 1 })
  const [page, setPage] = useState(0)
  const [selected, setSelected] = useState(null)
  // Масове оформлення має власний вибір акаунтів; selected лишається для деталей одного акаунта.
  const [profilesOpen, setProfilesOpen] = useState(false)
  const request = useCallback(async (path, options) => {
    const response = await fetch(`${apiUrl}/api/${path}`, options)
    if (!response.ok) {
      const error = await response.json().catch(() => null)
      throw new Error(typeof error?.detail === 'string' ? error.detail : 'Не вдалося завантажити стан акаунтів.')
    }
    return response.status === 204 ? null : response.json()
  }, [apiUrl])
  // Лічильники й таблиця перечитуються, щойно потік статусів повідомив про зміну.
  const checking = directory.job?.status === 'running'
  const result = useData(request, route('account-dashboard', {
    q: submittedQuery, state: filter, sort: order.key, descending: order.direction < 0, offset: page * pageSize,
  }), `${revision}:${directory.receivedAt ?? 0}`, 5000)
  useEffect(() => {
    const id = setInterval(() => setInstant(Date.now()), 1000)
    return () => clearInterval(id)
  }, [])
  useEffect(() => {
    const timer = setTimeout(() => { setSubmittedQuery(query); setPage(0) }, 180)
    return () => clearTimeout(timer)
  }, [query])
  const rows = result.data?.accounts ?? empty
  const total = result.data?.total ?? 0
  const modules = Object.fromEntries((result.data?.modules ?? []).map(item => [item.id, item.title]))
  const modulePages = Object.fromEntries((result.data?.modules ?? []).map(item => [item.id, item.page]))
  const refresh = () => setRevision(value => value + 1)
  return <section className="account-dashboard" aria-label="Стан Telegram-акаунтів">
    <div className="account-bar"><h2>Telegram-акаунти</h2>
      {/* Перевіряє Telegram (@SpamBot), а не лише перечитує збережені дані: таблиця оновлюється наживо. */}
      <ActionButton type="button" disabled={checking || !directory.total}
        disabledReason={checking ? 'Перевірка вже виконується.' : 'Акаунтів немає.'} onClick={async () => {
          if (!window.confirm(`Перевірити антиспам-статус усіх акаунтів (${directory.total}) через офіційний @SpamBot?\n\nКожен акаунт надішле боту /start і прочитає відповідь. Між акаунтами пауза 4 с, апеляції не надсилаються. Акаунти з FloodWait або без підключення буде пропущено з причиною.`)) return
          await accountRequest('account-status/check', 'POST', { all: true })
        }}>Оновити статуси</ActionButton>
      <ActionButton type="button" aria-expanded={profilesOpen} onClick={() => setProfilesOpen(!profilesOpen)}>Оформити профілі</ActionButton></div>
    {profilesOpen && <Suspense fallback={<p role="status">Завантаження оформлення…</p>}>
      <AccountProfileBulk apiUrl={apiUrl} onClose={() => setProfilesOpen(false)} />
    </Suspense>}
    {directory.job && <p className="account-muted" role="status">
      {checking ? `Перевірка через @SpamBot: ${directory.job.done} із ${directory.job.total}`
        : `Остання перевірка через @SpamBot: ${directory.job.done} із ${directory.job.total}${directory.job.finished_at ? ` · завершено ${dateTime(directory.job.finished_at)}` : ''}`}
    </p>}
    {result.error && <p role="alert">{result.error}</p>}
    <div className="account-cards">{cards.map(([key, title]) =>
      <ActionButton key={key} type="button" aria-pressed={filter === key} onClick={() => { setFilter(key); setPage(0) }}>
        <strong>{result.data?.counts[key] ?? '—'}</strong>{title}</ActionButton>)}</div>
    <div className="account-bar"><label>Пошук акаунтів<input maxLength={100} value={query} onChange={event => {
      setQuery(event.target.value); setPage(0)
    }} /></label></div>
    <div className="account-table"><table>
      <thead><tr>{columns.map(([key, title]) => <th key={key} aria-sort={order.key === key
        ? order.direction === 1 ? 'ascending' : 'descending' : 'none'}>
        <ActionButton type="button" onClick={() => { setOrder({ key, direction: order.key === key ? -order.direction : 1 }); setPage(0) }}>{title}</ActionButton>
      </th>)}</tr></thead>
      <tbody>{rows.map(row => <tr key={row.id}>
        <td><ActionButton className="account-link" onClick={() => setSelected(row.id)}>{row.name}</ActionButton></td>
        <td>{row.username ? `@${row.username}` : '—'}</td><td>{connectionLabel(row)}</td>
        <td><span className="account-state" data-state={row.reason || directory.statuses.get(row.id)?.tone === 'red' ? 'restricted' : row.technical}>{technicalLabels[row.technical]}</span>
          <div className="account-muted">{row.checked_at ? `Telegram · ${dateLabel(row.checked_at)}` : 'Без перевірки'}</div>
          <AccountStatusBadge status={directory.statuses.get(row.id)} details /></td>
        <td>{modules[row.module] ?? taskTypes[row.module] ?? '—'}</td><td>{row.task_id ? `№${row.task_id}` : '—'}</td>
        <td>{row.today}</td><td>{row.day}</td><td>{row.paused && !row.task_id ? 'Пауза координатора' : workLabels[row.workload]} · {row.pending}</td>
        <td>{dateLabel(row.latest)}</td><td>{row.reason ? restrictions[row.reason] ?? 'Обмеження Telegram' : '—'}</td>
        <td><Deadline value={row.retry_at} instant={instant} /></td>
      </tr>)}</tbody>
    </table></div>
    {result.data && !rows.length && <p>Акаунтів не знайдено.</p>}
    <div className="account-bar">
      <ActionButton type="button" disabled={!page} onClick={() => setPage(page - 1)}>Попередня</ActionButton>
      <span>{rows.length ? page * pageSize + 1 : 0}–{Math.min(total, (page + 1) * pageSize)} із {total}</span>
      <ActionButton type="button" disabled={(page + 1) * pageSize >= total} onClick={() => setPage(page + 1)}>Наступна</ActionButton>
    </div>
    {selected && <AccountDetail key={selected} id={selected} {...{ request, modules, modulePages, navigate, revision, refresh, instant }}
      close={() => setSelected(null)} />}
    <h3>Активність модулів</h3>
    <div className="account-table"><table>
      <thead><tr>{['Модуль', 'Стан', 'Вибрано', 'У роботі', 'Очікують', 'Обмежено', 'Виконано', 'У черзі', 'Остання активність']
        .map(label => <th key={label}>{label}</th>)}</tr></thead>
      <tbody>{result.data?.modules.map(item => <tr key={item.id}>
        <td><ActionButton className="account-link" onClick={() => navigate(item.page)}>{item.title}</ActionButton></td>
        <td>{item.running ? 'У роботі' : item.waiting ? 'Очікує' : item.enabled ? 'Увімкнено' : 'Без активних завдань'}</td>
        <td>{item.selected}</td><td>{item.running}</td><td>{item.waiting}</td><td>{item.restricted}</td>
        <td>{item.completed ?? '—'}</td><td>{item.pending ?? '—'}</td><td>{dateLabel(item.latest)}</td>
      </tr>)}</tbody>
    </table></div>
  </section>
}
