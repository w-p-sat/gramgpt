import { useCallback, useEffect, useRef, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { Card, Empty, Field, Spinner, Switch } from './OpsUi'
import { downloadFile, usePolling, zonedToIso } from './operationsData'
import { eventText, levelText, localZone, zonedTime } from './primingData'

const DETAIL = { status: 'статус', items: 'дій', mode: 'режим', senders: 'відправників', seconds: 'с' }

function details(row, reasons) {
  const parts = []
  if (row.category) parts.push(row.category_text ?? reasons?.[row.category] ?? { operator: 'дія оператора', restart: 'перезапуск' }[row.category] ?? row.category)
  for (const [key, value] of Object.entries(row.detail ?? {})) {
    if (key === 'counts') parts.push(Object.entries(value).map(([name, count]) => `${name}: ${count}`).join(', '))
    else if (key === 'mode') parts.push(value === 'real' ? 'перевірка власних акаунтів' : 'симуляція')
    else parts.push(`${DETAIL[key] ?? key}: ${value}`)
  }
  return parts.join(' · ') || '—'
}

function buildSearch(filters, zone) {
  const params = new URLSearchParams()
  if (filters.task) params.set('task_id', filters.task)
  if (filters.account) params.set('account_id', filters.account)
  if (filters.kind) params.set('kind', filters.kind)
  if (filters.level) params.set('level', filters.level)
  if (filters.category) params.set('category', filters.category)
  if (filters.from) params.set('since', zonedToIso(`${filters.from}T00:00`, zone))
  if (filters.to) params.set('until', new Date(new Date(zonedToIso(`${filters.to}T00:00`, zone)).getTime() + 86400000).toISOString())
  return params.toString()
}

export default function PrimingJournal({ request, apiUrl, info, tasks, taskId, accounts }) {
  const [filters, setFilters] = useState({ task: taskId ?? '', account: '', kind: '', level: '', category: '', from: '', to: '' })
  const [follow, setFollow] = useState(true)
  const box = useRef(null)
  const zone = localZone()
  const set = patch => setFilters(previous => ({ ...previous, ...patch }))
  const search = buildSearch(filters, zone)
  const path = `priming/events?${search}${search ? '&' : ''}tail=true&limit=300`
  const load = useCallback(() => request(path), [request, path])
  const { data, error } = usePolling(load, search, () => follow)
  const last = data?.rows?.at(-1)?.id
  useEffect(() => {
    if (follow && box.current) box.current.scrollTop = box.current.scrollHeight
  }, [follow, last])
  const categories = Object.entries(info?.reasons ?? {})
  return <Card title="Журнал" subtitle="Події виконання. Секрети, сесії й токени не записуються."
    actions={<div className="ops-row">
      <div style={{ minWidth: 200 }}><Switch label="Автопрокручування" checked={follow} onChange={setFollow} /></div>
      <ActionButton type="button" className="ops-btn ops-btn-small" disabled={!data?.total} disabledReason="Немає записів."
        onClick={async () => {
          try { await downloadFile(`${apiUrl}/api/priming/events.csv?${search}`, 'priming-log.csv') } catch (failure) { return failedAction(failure) }
        }}>Експортувати журнал</ActionButton>
    </div>}>
    <div className="pr-filters">
      <Field label="Завдання"><select aria-label="Завдання" className="ops-select" value={filters.task} onChange={event => set({ task: event.target.value })}>
        <option value="">Усі завдання</option>{(tasks ?? []).map(row => <option key={row.id} value={row.id}>{row.title}</option>)}</select></Field>
      <Field label="Акаунт"><select aria-label="Акаунт" className="ops-select" value={filters.account} onChange={event => set({ account: event.target.value })}>
        <option value="">Усі акаунти</option>{(accounts ?? []).map(row => <option key={row.id} value={row.id}>{row.name}</option>)}</select></Field>
      <Field label="Тип події"><select aria-label="Тип події" className="ops-select" value={filters.kind} onChange={event => set({ kind: event.target.value })}>
        <option value="">Усі події</option>{(data?.kinds ?? []).map(kind => <option key={kind} value={kind}>{eventText[kind] ?? kind}</option>)}</select></Field>
      <Field label="Рівень"><select aria-label="Рівень" className="ops-select" value={filters.level} onChange={event => set({ level: event.target.value })}>
        <option value="">Усі рівні</option>{Object.entries(levelText).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></Field>
      <Field label="Категорія помилки"><select aria-label="Категорія помилки" className="ops-select" value={filters.category} onChange={event => set({ category: event.target.value })}>
        <option value="">Усі категорії</option>{categories.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></Field>
      <Field label="Від дати"><input aria-label="Від дати" className="ops-input" type="date" value={filters.from} onChange={event => set({ from: event.target.value })} /></Field>
      <Field label="До дати"><input aria-label="До дати" className="ops-input" type="date" value={filters.to} onChange={event => set({ to: event.target.value })} /></Field>
    </div>
    {error && <div className="ops-alert" data-tone="danger">{error}</div>}
    {!data ? <Spinner /> : data.rows.length ? <div ref={box} className="ops-table-wrap pr-log">
      <table className="ops-table" aria-label="Журнал праймінгу">
        <thead><tr><th>Дата</th><th>Час</th><th>Завдання</th><th>Акаунт</th><th>Отримувач</th><th>Подія</th><th>Статус</th><th>Деталі</th></tr></thead>
        <tbody>{data.rows.map(row => <tr key={row.id}>
          <td className="pr-time">{zonedTime(row.at, zone, true).split(',')[0]}</td>
          <td className="pr-time">{zonedTime(row.at, zone)}</td>
          <td className="ops-clip">{row.task}</td>
          <td>{row.account ?? '—'}</td>
          <td>{row.recipient ? `@${row.recipient}` : '—'}</td>
          <td>{eventText[row.kind] ?? row.kind}</td>
          <td><span className="pr-level" data-level={row.level}>{levelText[row.level] ?? row.level}</span></td>
          <td className="ops-help">{details(row, info?.reasons)}</td>
        </tr>)}</tbody>
      </table>
    </div> : <Empty title="Записів немає">Змініть фільтри або запустіть завдання.</Empty>}
    {data && data.total > data.rows.length && <p className="ops-help">Показано останні {data.rows.length} з {data.total}. Повний журнал — у вивантаженні.</p>}
  </Card>
}
