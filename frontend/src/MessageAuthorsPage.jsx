import ActionButton from './ActionButton'
import { actionFetch, failedAction } from './buttonActions'
import { useEffect, useMemo, useState } from 'react'
import { useStoredState } from './accountStatus'
import { dateLabel } from './mailingData'
import { useDraftState } from './uiHooks'
import { JobControls, JobList, JobLog } from './AccountOperations'
import { commonReasons, opsRequest, requestKey, useJob, zonedToIso } from './operationsData'

const base = 'message-authors'
const permissionLabels = { none: 'Не погоджено', stats: 'Лише статистика', contacts: 'Статистика й публічні @username' }
const skipLabels = { service: 'службові події', anonymous: 'анонімні автори', channel: 'від імені каналу', deleted: 'видалені акаунти',
  no_username: 'без публічного username (у статистиці)', limit_reached: 'досягнуто ліміту повідомлень' }
const chatReasons = { chat_inaccessible: 'Немає доступу до чату', permission_revoked: 'Дозвіл на обробку відкликано' }
const browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
const zones = [...new Set([browserZone, 'Europe/Kyiv', 'Europe/Warsaw', 'UTC'])]
const pageSize = 50

const defaults = () => {
  const now = new Date()
  const local = value => new Date(value.getTime() - value.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
  return { account_id: '', chat_ids: [], since: local(new Date(now.getTime() - 7 * 86400000)), until: local(now),
    zone: browserZone, max_messages: 1000, min_messages: 1 }
}

function Results({ apiUrl, request, job }) {
  const [summary, setSummary] = useState(null)
  const [data, setData] = useState({ rows: [], total: 0, mode: null })
  const [query, setQuery] = useState('')
  const [sort, setSort] = useState({ key: 'messages', descending: true })
  const [bots, setBots] = useState('include')
  const [admins, setAdmins] = useState('include')
  const [page, setPage] = useState(0)
  const [error, setError] = useState('')
  const status = job?.status
  useEffect(() => {
    if (!job) return
    const params = new URLSearchParams({ q: query, sort: sort.key, descending: sort.descending, offset: page * pageSize,
      limit: pageSize, bots, admins })
    Promise.all([request(`${base}/jobs/${job.id}/summary`), request(`${base}/jobs/${job.id}/authors?${params}`)])
      .then(([nextSummary, rows]) => { setSummary(nextSummary); setData(rows); setError('') })
      .catch(failure => setError(failure.message))
  }, [request, job, query, sort, bots, admins, page, status, job?.updated_at])
  if (!job) return null
  const header = (key, label) => <th aria-sort={sort.key === key ? (sort.descending ? 'descending' : 'ascending') : 'none'}>
    <ActionButton type="button" onClick={() => { setSort({ key, descending: sort.key === key ? !sort.descending : true }); setPage(0) }}>{label}</ActionButton></th>
  return <section aria-label="Результати авторів">
    {error && <p role="alert">{error}</p>}
    {summary && <>
      <p><strong>Авторів: {summary.authors}</strong> · повідомлень у періоді: {summary.messages} · ботів: {summary.bots} ·
        адміністраторів: {summary.admins} · статус адміністратора невідомий: {summary.admin_unknown} · з публічним username: {summary.with_username}</p>
      <p className="account-muted">Пропущено: {Object.entries(summary.skipped).map(([key, value]) => `${skipLabels[key] ?? key} — ${value}`).join(' · ') || 'немає'}</p>
      <ul className="account-muted">{summary.chats.map(chat => <li key={chat.chat_id}>{chat.title}: прочитано {chat.read} · {permissionLabels[chat.permission]}
        {chat.admin_status === 'unknown' ? ' · статус адміністраторів невідомий' : ''}{chat.reason ? ` · ${chatReasons[chat.reason] ?? commonReasons[chat.reason] ?? chat.reason}` : ''}</li>)}</ul>
    </>}
    {data.mode === 'stats' ? <p role="status">Для вибраних чатів дозволено лише статистику: показано агреговані лічильники, без імен користувачів.</p> : <>
      <div className="account-bar">
        <label>Пошук @username<input value={query} maxLength={64} onChange={event => { setQuery(event.target.value); setPage(0) }} /></label>
        <label>Боти<select value={bots} onChange={event => { setBots(event.target.value); setPage(0) }}>
          <option value="include">Усі</option><option value="exclude">Без ботів</option><option value="only">Лише боти</option></select></label>
        <label>Адміністратори<select value={admins} onChange={event => { setAdmins(event.target.value); setPage(0) }}>
          <option value="include">Усі</option><option value="exclude">Без адміністраторів</option><option value="only">Лише адміністратори</option>
          <option value="unknown">Статус невідомий</option></select></label>
        <ActionButton type="button" disabled={!data.total} disabledReason="Немає контактів для вивантаження." onClick={async () => {
          const response = await actionFetch(`${apiUrl}/api/${base}/jobs/${job.id}/authors.csv?bots=${bots === 'include' ? 'include' : bots}&admins=${admins}`)
          if (!response.ok) return failedAction(new Error('Не вдалося сформувати CSV.'))
          const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(await response.blob()), download: `message-authors-${job.id}.csv` })
          link.click()
          URL.revokeObjectURL(link.href)
        }}>Експортувати CSV дозволених контактів</ActionButton>
      </div>
      <div className="account-table"><table aria-label="Автори повідомлень">
        <thead><tr>{header('username', '@username')}{header('messages', 'Повідомлень')}{header('chats', 'Чатів')}
          {header('first', 'Перша активність')}{header('last', 'Остання активність')}<th>Позначки</th></tr></thead>
        <tbody>{data.rows.map(row => <tr key={row.key}>
          <td>{row.username ? `@${row.username}` : <em className="account-muted">без публічного username</em>}</td>
          <td>{row.messages}</td>
          <td><details><summary>{row.chats}</summary><ul>{row.per_chat.map(chat => <li key={chat.chat_id}>{chat.title}: {chat.messages} · {dateLabel(chat.first_at)} – {dateLabel(chat.last_at)}</li>)}</ul></details></td>
          <td>{dateLabel(row.first_at)}</td><td>{dateLabel(row.last_at)}</td>
          <td>{[row.bot && 'бот', row.admin === true && 'адміністратор', row.admin === null && 'статус адміністратора невідомий'].filter(Boolean).join(', ') || '—'}</td>
        </tr>)}</tbody></table></div>
      {!data.rows.length && <p>Авторів за фільтром немає.</p>}
      <div className="account-bar">
        <ActionButton type="button" disabled={!page} onClick={() => setPage(page - 1)}>Попередня</ActionButton>
        <span>{data.rows.length ? page * pageSize + 1 : 0}–{Math.min(data.total, (page + 1) * pageSize)} із {data.total}</span>
        <ActionButton type="button" disabled={(page + 1) * pageSize >= data.total} onClick={() => setPage(page + 1)}>Наступна</ActionButton>
      </div>
    </>}
    <p className="account-muted">Участь у чаті не підтверджує згоду на звернення. Результати не передаються в розсилки чи праймінг автоматично.</p>
  </section>
}

export default function MessageAuthorsPage({ apiUrl }) {
  const request = useMemo(() => opsRequest(apiUrl), [apiUrl])
  const [form, setForm] = useDraftState('messageAuthors.form', defaults)
  const [jobId, setJobId] = useStoredState('messageAuthors.job', null)
  const [accounts, setAccounts] = useState([])
  const [sources, setSources] = useState([])
  const [revision, setRevision] = useState(0)
  const [error, setError] = useState('')
  const job = useJob(request, base, jobId)
  const update = patch => setForm(previous => ({ ...previous, ...patch }))
  useEffect(() => { request('accounts').then(setAccounts).catch(failure => setError(failure.message)) }, [request])
  useEffect(() => {
    const suffix = form.account_id ? `?account_id=${form.account_id}` : ''
    request(`${base}/sources${suffix}`).then(setSources).catch(failure => setError(failure.message))
  }, [request, form.account_id, revision])
  const chosen = new Set(form.chat_ids)
  const usable = chat => chat.access && chat.permission !== 'none'
  const since = zonedToIso(form.since, form.zone)
  const until = zonedToIso(form.until, form.zone)
  const max = Number(form.max_messages)
  const min = Number(form.min_messages)
  const reason = [[!form.account_id, 'Виберіть акаунт.'], [!form.chat_ids.length, 'Виберіть хоча б один погоджений чат.'],
    [!since || !until || since >= until, 'Початок періоду має бути раніше за кінець.'],
    [!Number.isInteger(max) || max < 1 || max > 20000, 'Максимум повідомлень на чат: 1–20000.'],
    [!Number.isInteger(min) || min < 1 || min > 1000, 'Мінімум повідомлень автора: 1–1000.']].find(([on]) => on)?.[1]
  return <section className="account-dashboard" aria-label="Автори повідомлень">
    <p className="account-muted">Враховуються лише ті, хто писав у вибраних чатах за період. Список учасників не вивантажується, тексти повідомлень і телефони не зберігаються, у групи акаунт не вступає.</p>
    {error && <p role="alert">{error}</p>}
    <div className="account-bar">
      <label>Акаунт з доступом<select value={form.account_id} onChange={event => update({ account_id: event.target.value ? Number(event.target.value) : '', chat_ids: [] })}>
        <option value="">Виберіть акаунт…</option>{accounts.map(account => <option key={account.id} value={account.id}>{account.name}{account.status !== 'connected' ? ' (не підключено)' : ''}</option>)}</select></label>
    </div>
    <div className="account-table"><table aria-label="Чати для аналізу">
      <thead><tr><th>Вибрати</th><th>Чат</th><th>Доступ акаунта</th><th>Дозвіл на обробку авторів</th></tr></thead>
      <tbody>{sources.map(chat => <tr key={chat.chat_id}>
        <td><input type="checkbox" aria-label={`Вибрати ${chat.title}`} disabled={!usable(chat)} checked={chosen.has(chat.chat_id)}
          onChange={() => update({ chat_ids: chosen.has(chat.chat_id) ? form.chat_ids.filter(id => id !== chat.chat_id) : [...form.chat_ids, chat.chat_id] })} /></td>
        <td>{chat.title}{chat.username ? ` · @${chat.username}` : ''}</td>
        <td>{chat.access === null ? 'Виберіть акаунт' : chat.access ? 'Є (учасник, читання)' : 'Немає — вступ не виконується'}</td>
        <td><select aria-label={`Дозвіл для ${chat.title}`} value={chat.permission} onChange={async event => {
          const level = event.target.value
          if (level === 'contacts' && !window.confirm('Дозволити показ і вивантаження публічних @username авторів цього чату? Підтвердіть, що обробка погоджена.')) return
          try { await request(`${base}/sources/${chat.chat_id}/permission`, 'PUT', { level }); setRevision(value => value + 1)
            if (level === 'none') update({ chat_ids: form.chat_ids.filter(id => id !== chat.chat_id) }) }
          catch (failure) { setError(failure.message) }
        }}>{Object.entries(permissionLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></td>
      </tr>)}</tbody></table></div>
    {!sources.length && <p>У каталозі ще немає груп. Додайте їх у розділі «Канали та чати».</p>}
    <div className="account-bar">
      <label>Від<input type="datetime-local" value={form.since} onChange={event => update({ since: event.target.value })} /></label>
      <label>До<input type="datetime-local" value={form.until} onChange={event => update({ until: event.target.value })} /></label>
      <label>Часовий пояс<select value={form.zone} onChange={event => update({ zone: event.target.value })}>
        {zones.map(zone => <option key={zone}>{zone}</option>)}</select></label>
      <label>Максимум повідомлень на чат<input type="number" min={1} max={20000} value={form.max_messages} onChange={event => update({ max_messages: event.target.value })} /></label>
      <label>Мінімум повідомлень автора<input type="number" min={1} max={1000} value={form.min_messages} onChange={event => update({ min_messages: event.target.value })} /></label>
    </div>
    <div className="account-bar">
      <ActionButton type="button" className="account-accent" disabled={Boolean(reason)} disabledReason={reason} onClick={async () => {
        try {
          const created = await request(`${base}/jobs`, 'POST', { account_id: form.account_id, chat_ids: form.chat_ids, since, until,
            timezone: form.zone, max_messages: max, min_messages: min, request_key: requestKey() })
          setJobId(created.id)
        } catch (failure) { return failedAction(failure) }
      }}>Запустити аналіз авторів</ActionButton>
    </div>
    <JobControls request={request} base={base} job={job.job} reload={job.reload} />
    {job.error && <p role="alert">{job.error}</p>}
    <Results apiUrl={apiUrl} request={request} job={job.job} />
    <details><summary>Завдання</summary><JobList request={request} base={base} current={jobId} onOpen={setJobId} revision={job.job?.status} /></details>
    <details><summary>Журнал</summary><JobLog events={job.events} /></details>
  </section>
}
