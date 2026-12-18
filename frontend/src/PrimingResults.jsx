import { Fragment, useCallback, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { Card, Empty, Field, Segmented, Spinner } from './OpsUi'
import { Tone } from './PrimingUi'
import { downloadFile, usePolling } from './operationsData'
import { confirmationText, modeText, resultStatusPair, restoredText, smartTime, stepText } from './primingData'

const FILTERS = [['all', 'Усі'], ['success', 'Успішні операції'], ['confirmed', 'Підтверджені події'], ['unconfirmed', 'Непідтверджені'],
  ['errors', 'Помилки'], ['skipped', 'Пропущені'], ['pending', 'Очікують'], ['simulation', 'Симуляція']]
const COLUMNS = [['number', '№', null], ['recipient', 'Отримувач', 'recipient'], ['sender', 'Відправник', 'sender'],
  ['planned', 'Запланований час', 'planned'], ['actual', 'Фактичний час', 'actual'], ['status', 'Результат', 'status'],
  ['confirmation', 'Підтвердження', null], ['restored', 'Відновлення таймера', null], ['reason', 'Причина помилки', null]]
const PAGE = 50

export default function PrimingResults({ request, apiUrl, info, taskId, setTaskId, tasks }) {
  const [kind, setKind] = useState('all')
  const [query, setQuery] = useState('')
  const [sort, setSort] = useState({ key: '', descending: false })
  const [page, setPage] = useState(0)
  const [open, setOpen] = useState(null)
  const params = new URLSearchParams({ kind, q: query.trim(), ...(taskId ? { task_id: taskId } : {}) })
  const search = params.toString()
  const full = new URLSearchParams(search)
  full.set('offset', page * PAGE)
  full.set('limit', PAGE)
  if (sort.key) { full.set('sort', sort.key); full.set('descending', sort.descending) }
  const key = full.toString()
  const load = useCallback(() => request(`priming/results?${key}`), [request, key])
  const { data, error } = usePolling(load, key, rows => rows?.rows?.some(row => ['pending', 'running'].includes(row.status)))
  const task = (tasks ?? []).find(row => row.id === taskId)
  // Час показується в часовому поясі завдання, як і в розкладі.
  const zones = Object.fromEntries((tasks ?? []).map(row => [row.id, row.config?.timezone]))
  const pages = data ? Math.max(1, Math.ceil(data.total / PAGE)) : 1
  const sortBy = key => { setSort(previous => ({ key, descending: previous.key === key ? !previous.descending : false })); setPage(0) }
  const download = format => async () => {
    try { await downloadFile(`${apiUrl}/api/priming/results.${format}?${search}`, `priming-results-${taskId ?? 'all'}.${format}`) }
    catch (failure) { return failedAction(failure) }
  }
  return <Card title="Результати" subtitle="Прийняття запиту Telegram ≠ доставка: «Підтверджено» лише тоді, коли службову подію прочитав власний акаунт-отримувач."
    actions={<div className="ops-row">
      <ActionButton type="button" className="ops-btn ops-btn-small" disabled={!data?.total} disabledReason="Немає рядків для вивантаження." onClick={download('csv')}>Завантажити CSV</ActionButton>
      <ActionButton type="button" className="ops-btn ops-btn-small" disabled={!data?.total} disabledReason="Немає рядків для вивантаження." onClick={download('txt')}>Завантажити TXT</ActionButton>
    </div>}>
    <div className="pr-filters">
      <Field label="Завдання">
        <select aria-label="Завдання" className="ops-select" value={taskId ?? ''} onChange={event => { setTaskId(event.target.value ? Number(event.target.value) : null); setPage(0) }}>
          <option value="">Останні завдання (усі)</option>
          {(tasks ?? []).map(row => <option key={row.id} value={row.id}>{row.title} · {modeText[row.mode]}</option>)}
        </select>
      </Field>
      <Field label="Пошук отримувача">
        <input aria-label="Пошук отримувача" className="ops-input" type="search" placeholder="@username" value={query} onChange={event => { setQuery(event.target.value); setPage(0) }} />
      </Field>
    </div>
    <Segmented label="Фільтр результатів" value={kind} onChange={value => { setKind(value); setPage(0) }} options={FILTERS} />
    {task?.mode === 'simulation' && <div className="ops-alert">Симуляція: ці результати не є перевіркою Telegram і вивантажуються з позначкою «Симуляція».</div>}
    {error && <div className="ops-alert" data-tone="danger">{error}</div>}
    {!data ? <Spinner /> : data.rows.length ? <div className="ops-table-wrap">
      <table className="ops-table" aria-label="Результати праймінгу">
        <thead><tr>{COLUMNS.map(([key, label, sortKey]) => <th key={key}
          aria-sort={sort.key === sortKey && sortKey ? (sort.descending ? 'descending' : 'ascending') : undefined}>
          {sortKey ? <button type="button" onClick={() => sortBy(sortKey)}>{label}{sort.key === sortKey ? (sort.descending ? ' ↓' : ' ↑') : ''}</button> : label}
        </th>)}</tr></thead>
        <tbody>{data.rows.map(row => <Fragment key={row.item_id}>
          <tr onClick={() => setOpen(open === row.item_id ? null : row.item_id)} style={{ cursor: 'pointer' }} aria-expanded={open === row.item_id}>
            <td className="ops-num">{row.number}</td>
            <td>@{row.recipient}</td>
            <td>{row.sender}</td>
            <td className="pr-time">{smartTime(row.planned_at, zones[row.job_id])}</td>
            <td className="pr-time">{smartTime(row.actual_at, zones[row.job_id])}</td>
            <td><Tone pair={resultStatusPair(row)} fallback={row.status} /></td>
            <td><Tone pair={confirmationText[row.confirmation]} /></td>
            <td><Tone pair={restoredText[row.restored]} /></td>
            <td className="ops-clip" title={row.reason_text ?? ''}>{row.reason_text ?? '—'}</td>
          </tr>
          {open === row.item_id && <tr className="pr-detail"><td colSpan={9}>
            <div className="pr-detail-grid">
              {Object.entries(info?.steps ?? {}).map(([key, label]) => <div key={key}><span>{key === 'push' ? 'Push-сповіщення' : label}: </span>
                {row.steps?.[key] ? stepText[row.steps[key]] ?? row.steps[key] : 'не виконано'}</div>)}
              <div><span>Завдання: </span>{row.task}</div>
            </div>
            {row.action && <div className="ops-alert" data-tone="danger" style={{ marginTop: 8 }}>{row.action}</div>}
          </td></tr>}
        </Fragment>)}</tbody>
      </table>
    </div> : <Empty title="Результатів немає">Змініть фільтр або запустіть завдання.</Empty>}
    {data && data.total > PAGE && <div className="pr-pager">
      <span>Рядки {page * PAGE + 1}–{Math.min(data.total, (page + 1) * PAGE)} з {data.total}</span>
      <div className="ops-row">
        <button type="button" className="ops-btn ops-btn-small" disabled={page === 0} onClick={() => setPage(page - 1)}>← Попередня</button>
        <span>{page + 1} / {pages}</span>
        <button type="button" className="ops-btn ops-btn-small" disabled={page + 1 >= pages} onClick={() => setPage(page + 1)}>Наступна →</button>
      </div>
    </div>}
  </Card>
}
