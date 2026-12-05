import ActionButton, { ActionForm } from './ActionButton'
import { useState } from 'react'
import { button, grid, input, root, route, json, useData, statuses, errors, dateLabel } from './mailingData'
import { Field, Feedback, PanePages } from './MailingControls'

const size = 20
const planStates = ['planned', 'processing', 'published', 'simulated', 'cancelled', 'failed', 'review']

function Reconcile({ row, request, perform }) {
  const [id, setId] = useState('')
  return <ActionForm className="flex flex-wrap items-end gap-2" onSubmit={event => {
    event.preventDefault()
    if (!window.confirm('Підтвердити вже знайдену в групі публікацію за цим ID?')) return
    return perform(async () => {
      await request(`${root}/plans/${row.plan_id}/confirm-outcome`, json('POST', { telegram_message_id: Number(id) }))
      return 'Результат звірки збережено.'
    })
  }}>
    <Field label="ID знайденого повідомлення"><input className={input} type="number" min="1" max={Number.MAX_SAFE_INTEGER}
      required value={id} onChange={e => setId(e.target.value)} /></Field>
    <ActionButton className={button}>Підтвердити публікацію</ActionButton>
  </ActionForm>
}

export function TaskTable({ rows, chats, accounts, request, perform }) {
  return <div className="overflow-x-auto">
    <table className="w-full text-left text-sm text-gray-300">
      <thead className="text-gray-400"><tr>{['Запуск', 'Джерело', 'Акаунт', 'Заплановано', 'Стан', 'Результат'].map(label => <th className="p-2" key={label}>{label}</th>)}</tr></thead>
      <tbody>{rows.map(row => <tr key={row.plan_id} className="border-t border-white/10">
        <td className="p-2">#{row.run_id}</td>
        <td className="p-2">{chats.find(chat => chat.telegram_chat_id === row.chat_id)?.title ?? row.chat_id}</td>
        <td className="p-2">{accounts.find(account => account.id === row.account_id)?.name ?? row.account_id ?? '—'}</td>
        <td className="whitespace-nowrap p-2">{dateLabel(row.scheduled_at)}</td>
        <td className="p-2">{statuses[row.status] ?? 'Невідомий стан'}{row.dry_run && <small className="block text-gray-400">Тестовий режим</small>}</td>
        <td className="p-2">{row.status === 'review' ? <Reconcile row={row} request={request} perform={perform} />
          : row.telegram_message_id || dateLabel(row.finished_at)}
          {!!row.deleted_confirmed_at && <small className="block text-amber-200">Видалення підтверджено {dateLabel(row.deleted_confirmed_at)}</small>}
          {row.status === 'published' && !row.dry_run && row.account_id && row.telegram_message_id && !row.deleted_confirmed_at &&
            <ActionButton type="button" className={button + ' block mt-1'} onClick={() => {
              if (!window.confirm('Перевірити наявність цього повідомлення в Telegram?')) return
              return perform(async () => {
                const result = await request(`${root}/plans/${row.plan_id}/verify-deletion`, json('POST', { confirm: true }))
                return result.deleted_confirmed_at ? 'Видалення підтверджено.' : 'Публікація все ще доступна.'
              })
            }}>Перевірити видалення</ActionButton>}
        </td>
      </tr>)}</tbody>
    </table>
    {!rows.length && <p className="py-3 text-sm text-gray-400">Завдань за цими умовами немає.</p>}
  </div>
}

export function RunJournal({ request, revision, runId }) {
  const [page, setPage] = useState(0)
  const result = useData(request, route(root + '/errors', { run_id: runId, limit: size, offset: page * size }), revision, 5000)
  return <div className="space-y-2">
    <h3 className="font-semibold">Журнал помилок</h3>
    <Feedback result={result} />
    {result.data && !result.data.length && <p className="text-sm text-gray-400">Записів немає.</p>}
    <ul className="space-y-1 text-sm text-gray-300">
      {result.data?.map(entry => <li key={`${entry.plan_id}:${entry.attempt}`}>
        {dateLabel(entry.occurred_at)} · запуск #{entry.run_id} · план #{entry.plan_id} · {errors[entry.category] ?? 'Помилка виконання'}
        {entry.attempt ? ` · спроба ${entry.attempt}` : ''}
      </li>)}
    </ul>
    <PanePages page={page} size={size} length={result.data?.length ?? 0} onPage={setPage} />
  </div>
}

function Statistics({ request, revision, filters, chats, accounts }) {
  const [group, setGroup] = useState('profile')
  const [page, setPage] = useState(0)
  const result = useData(request, route(root + '/statistics', { ...filters, group, limit: size, offset: page * size }), revision, 5000)
  return <div className="space-y-2">
    <Field label="Групування статистики"><select className={input} value={group} onChange={e => { setGroup(e.target.value); setPage(0) }}>
      <option value="profile">Кампанії</option><option value="account">Акаунти</option><option value="source">Джерела</option>
    </select></Field>
    <Feedback result={result} />
    <ul className="grid gap-2 text-sm text-gray-300">
      {result.data?.map(({ id, counts }) => <li key={id ?? 'unassigned'} className="rounded-lg border border-white/10 p-2">
        <strong>{(group === 'account' ? accounts.find(a => a.id === id)?.name
          : group === 'source' ? chats.find(chat => chat.telegram_chat_id === id)?.title : null) ?? (id ? `#${id}` : 'Ще не призначено')}</strong>
        <Counts counts={counts} />
      </li>)}
    </ul>
    {result.data && !result.data.length && <p className="text-sm text-gray-400">Даних за цими умовами немає.</p>}
    <PanePages page={page} size={size} length={result.data?.length ?? 0} onPage={setPage} />
  </div>
}

export function Counts({ counts }) {
  const attempts = (counts.published ?? 0) + (counts.failed ?? 0) + (counts.review ?? 0)
  const success = attempts ? new Intl.NumberFormat('uk-UA', { style: 'percent', maximumFractionDigits: 1 })
    .format((counts.published ?? 0) / attempts) : '—'
  return <p className="text-sm text-gray-300">Опубліковано {counts.published ?? 0} · симуляцій {counts.simulated ?? 0}
    {' · '}скасовано {counts.cancelled ?? 0} · заблоковано для звірки {counts.review ?? 0} · невдалих {counts.failed ?? 0}
    {' · '}у черзі {(counts.planned ?? 0) + (counts.processing ?? 0)}
    {' · '}частка успішних серед завершених спроб {success}
    {!!counts.confirmed_deleted && ` · підтверджено видалених ${counts.confirmed_deleted}`}</p>
}

export function History({ Section, apiUrl, request, revision, chats, accounts, perform, calendar = false }) {
  const [query, setQuery] = useState('')
  const [from, setFrom] = useState('')
  const [until, setUntil] = useState('')
  const [filters, setFilters] = useState({})
  const [page, setPage] = useState(0)
  const [runsPage, setRunsPage] = useState(0)
  const [runState, setRunState] = useState('')
  const result = useData(request, route(root + '/calendar', { ...filters, limit: size, offset: page * size }), revision, 5000)
  const runs = useData(request, calendar ? null : route(root + '/runs', {
    limit: size, offset: runsPage * size, q: filters.q, state: runState,
    started_from: filters.scheduled_from, started_until: filters.scheduled_until,
  }), revision, 5000)
  function filter(name, value) { setFilters(current => ({ ...current, [name]: value })); setPage(0) }
  function apply(event) {
    event.preventDefault()
    setFilters(current => ({ ...current, q: query, scheduled_from: from ? new Date(from).toISOString() : '',
      scheduled_until: until ? new Date(until).toISOString() : '' }))
    setPage(0)
    setRunsPage(0)
  }
  return <div className="space-y-4">
    <Section title={calendar ? 'Календар публікацій' : 'Історія завдань'}>
      <ActionForm className="space-y-3" onSubmit={apply}>
        <div className={grid}>
          <Field label={calendar ? 'Пошук у календарі' : 'Пошук у завданнях'}><input className={input} maxLength={120} placeholder="Кампанія, група або акаунт" value={query} onChange={e => setQuery(e.target.value)} /></Field>
          <Field label="Стан завдання"><select className={input} value={filters.status ?? ''} onChange={e => filter('status', e.target.value)}>
            <option value="">Усі стани</option>{planStates.map(key => <option key={key} value={key}>{statuses[key]}</option>)}
          </select></Field>
          <Field label="Джерело звіту"><select className={input} value={filters.chat_id ?? ''} onChange={e => filter('chat_id', e.target.value)}>
            <option value="">Усі джерела</option>{chats.filter(chat => chat.chat_type !== 'channel').map(chat => <option key={chat.telegram_chat_id} value={chat.telegram_chat_id}>{chat.title}</option>)}
          </select></Field>
          <Field label="Акаунт звіту"><select className={input} value={filters.account_id ?? ''} onChange={e => filter('account_id', e.target.value)}>
            <option value="">Усі акаунти</option>{accounts.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
          </select></Field>
          <Field label="Початок періоду"><input type="datetime-local" className={input} value={from} onChange={e => setFrom(e.target.value)} /></Field>
          <Field label="Кінець періоду, виключно"><input type="datetime-local" className={input} min={from || undefined} value={until} onChange={e => setUntil(e.target.value)} /></Field>
        </div>
        <ActionButton className={button}>{calendar ? 'Відфільтрувати календар' : 'Застосувати пошук і період'}</ActionButton>
      </ActionForm>
      <Feedback result={result} />
      {filters.run_id && <ActionButton type="button" className={button} onClick={() => filter('run_id', '')}>
        Скинути фільтр запуску №{filters.run_id}
      </ActionButton>}
      {result.data && <TaskTable rows={result.data} chats={chats} accounts={accounts} request={request} perform={perform} />}
      <PanePages page={page} size={size} length={result.data?.length ?? 0} onPage={setPage} />
      {!calendar && <div className="mt-3 flex gap-2">{['csv', 'xlsx'].map(format => <a key={format} className={button}
        href={apiUrl + '/api/' + route(root + '/reports', { ...filters, format })}>Експорт {format.toUpperCase()}</a>)}</div>}
    </Section>
    {!calendar && <>
      <Section title="Історія запусків">
        <Field label="Стан запуску"><select className={input} value={runState} onChange={e => { setRunState(e.target.value); setRunsPage(0) }}>
          <option value="">Усі стани</option>
          {['running', 'paused', 'stopped', 'completed'].map(state => <option key={state} value={state}>{statuses[state]}</option>)}
        </select></Field>
        <Feedback result={runs} />
        {runs.data?.map(run => <div key={run.id} className="space-y-1 border-b border-white/10 py-2 text-sm">
          <strong>#{run.id} · {run.options.name} · {statuses[run.status]}</strong>
          <small className="block text-gray-400">{dateLabel(run.created_at)} · {run.dry_run ? 'Тестовий запуск' : 'Реальний запуск'}</small>
          {run.finished_at && <small className="block text-gray-400">Завершено {dateLabel(run.finished_at)}</small>}
          <small className="block text-gray-400">Акаунтів {run.options.account_ids?.length ?? 0} · груп {run.options.chat_ids?.length ?? 0}
            {' · '}матеріалів {run.total}</small>
          <Counts counts={run.counts} />
          <ActionButton type="button" className={button} onClick={() => filter('run_id', run.id)}>Показати завдання запуску №{run.id}</ActionButton>
        </div>)}
        <PanePages page={runsPage} size={size} length={runs.data?.length ?? 0} onPage={setRunsPage} />
      </Section>
      <Section title="Статистика"><Statistics key={JSON.stringify(filters)} request={request} revision={revision} filters={filters} chats={chats} accounts={accounts} /></Section>
      <Section title="Помилки виконання"><RunJournal request={request} revision={revision} /></Section>
    </>}
  </div>
}
