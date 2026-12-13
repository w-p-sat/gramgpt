import { why } from './uiState'
import ActionButton, { ActionForm } from './ActionButton'
import { useState } from 'react'
import { button, input, json, root, route, useData, dateLabel } from './mailingData'
import { Feedback, Field, PanePages } from './MailingControls'
import { undoableDelete } from './undo'

const reasons = {
  manual: 'Ручне виключення', ads_forbidden: 'Рекламу заборонено', consent_revoked: 'Погодження відкликано',
  access_lost: 'Втрачено доступ', removed: 'Акаунт видалено з групи', blocked: 'Блокування',
}
const size = 20

export default function MailingExclusions({ apiUrl, request, revision, perform, busy }) {
  const [query, setQuery] = useState('')
  const [reason, setReason] = useState('')
  const [newReason, setNewReason] = useState('manual')
  const [entries, setEntries] = useState('')
  const [page, setPage] = useState(0)
  const [hidden, setHidden] = useState([])
  const [cleared, setCleared] = useState(false)
  const [localRevision, setLocalRevision] = useState(0)
  const path = root + '/exclusions'
  const filters = { q: query, reason }
  const result = useData(request, route(path, { ...filters, limit: size + 1, offset: page * size }), revision + localRevision)
  const rows = cleared ? [] : (result.data ?? []).filter(row => !hidden.includes(row.chat_id))
  const reload = () => setLocalRevision(value => value + 1)
  async function add(value) {
    const result = await request(path, json('POST', { entries: value.trim().split(/\s+/u), reason: newReason }))
    setEntries('')
    setPage(0)
    return `Знайдено груп у каталозі: ${result.matched}. Нерозпізнані посилання: ${result.unresolved.length}.`
  }
  // Вилучення з чорного списку можна скасувати протягом кількох секунд: запит надсилається після відліку.
  const remove = row => undoableDelete({
    title: 'Групу вилучено.', message: `${row.title}: для публікації потрібне нове погодження.`,
    apply: () => setHidden(current => [...current, row.chat_id]),
    restore: () => setHidden(current => current.filter(id => id !== row.chat_id)),
    commit: () => request(`${path}/${row.chat_id}`, { method: 'DELETE' }),
    done: () => { setHidden(current => current.filter(id => id !== row.chat_id)); reload() },
  })
  return <div className="space-y-3">
    <div className="flex flex-wrap items-end gap-2">
      <Field label="Пошук у чорному списку"><input className={input} maxLength={120} value={query}
        onChange={e => { setQuery(e.target.value); setPage(0) }} placeholder="Назва, username або ID" /></Field>
      <Field label="Причина виключення"><select className={input} value={reason} onChange={e => { setReason(e.target.value); setPage(0) }}>
        <option value="">Усі причини</option>{Object.entries(reasons).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></Field>
      <label className={button + ' cursor-pointer focus-within:ring-2'}>
        Імпорт TXT
        <input className="sr-only" type="file" accept=".txt,text/plain" disabled={busy} onChange={e => {
          const file = e.target.files[0]
          e.target.value = ''
          if (file) perform(async () => {
            if (file.size > 32000) throw new Error('Файл має містити до 32 000 байт.')
            return add(await file.text())
          })
        }} />
      </label>
      {['txt', 'csv'].map(format => <a key={format} className={button}
        href={`${apiUrl}/api/${route(path + '/export', { ...filters, format })}`}>Експорт {format.toUpperCase()}</a>)}
      <ActionButton className={button} type="button" disabled={busy || !rows.length}
        disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!rows.length, 'Чорний список порожній.']])}
        onClick={() => {
          if (!window.confirm('Очистити весь чорний список груп? Погодження залишаться відкликаними. Протягом 7 секунд дію можна скасувати.')) return
          undoableDelete({
            title: 'Чорний список очищено.',
            apply: () => { setCleared(true); setPage(0) },
            restore: () => setCleared(false),
            commit: () => request(path, { method: 'DELETE' }),
            done: () => { setCleared(false); reload() },
          })
        }}>Очистити все</ActionButton>
    </div>
    <ActionForm className="flex flex-wrap items-end gap-2" onSubmit={e => { e.preventDefault(); return perform(() => add(entries)) }}>
      <Field label="Групи для виключення"><textarea className={input} rows={2} maxLength={32000} value={entries}
        onChange={e => setEntries(e.target.value)} placeholder="@username, t.me/посилання або ID" /></Field>
      <Field label="Причина нового виключення"><select className={input} value={newReason} onChange={e => setNewReason(e.target.value)}>
        {Object.entries(reasons).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></Field>
      <ActionButton className={button} disabled={busy || !entries.trim()} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!entries.trim(), 'Введіть @username, посилання t.me або ID груп для чорного списку.']])}>До чорного списку</ActionButton>
    </ActionForm>
    <Feedback result={result} />
    {result.data && <div className="mailing-exclusions-table overflow-x-auto"><table className="w-full text-left text-sm">
      <thead className="text-gray-400"><tr>{['Група', 'Причина', 'Додано', 'Дії'].map(title => <th key={title} scope="col" className="p-2">{title}</th>)}</tr></thead>
      <tbody>{rows.slice(0, size).map(row => <tr key={row.chat_id} className="border-t border-white/10">
        <td className="p-2">{row.title}<small className="block text-gray-400">{row.username && `@${row.username} · `}{row.chat_id}</small></td>
        <td className="p-2">{reasons[row.reason]}</td>
        <td className="p-2">{dateLabel(row.created_at)}</td>
        <td className="p-2"><ActionButton className={button} type="button" disabled={busy}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.']])} onClick={() => remove(row)}>Вилучити</ActionButton></td>
      </tr>)}
      {!rows.length && <tr><td colSpan={4} className="mailing-preview-placeholder">
        {query || reason ? 'Груп за цими умовами немає.' : 'Чорний список порожній.'}
      </td></tr>}</tbody>
    </table></div>}
    <PanePages page={page} size={size} length={Math.max(0, (result.data?.length ?? 0) - 1)} onPage={setPage} />
  </div>
}
