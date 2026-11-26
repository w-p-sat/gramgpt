import { useEffect, useState } from 'react'

const durationFormat = new Intl.NumberFormat('uk', { maximumFractionDigits: 1 })

function MetricTable({ columns, rows, empty }) {
  if (!rows.length) return <p className="text-sm text-gray-400">{empty}</p>
  return <div className="overflow-x-auto">
    <table className="w-full text-left text-sm text-gray-300">
      <thead className="border-b border-white/10 text-xs text-gray-400">
        <tr>{columns.map(([key, label]) => <th key={key} scope="col" className="px-3 py-2">{label}</th>)}</tr>
      </thead>
      <tbody className="divide-y divide-white/10">
        {rows.map(row => <tr key={row.id}>
          {columns.map(([key]) => <td key={key} className="px-3 py-2">{row[key]}</td>)}
        </tr>)}
      </tbody>
    </table>
  </div>
}

const accountColumns = [
  ['name', 'Акаунт'], ['state', 'Доступність'], ['checked', 'Остання успішна перевірка'],
  ['completed', 'Завершено'], ['errors', 'Помилки'], ['duration', 'Тривалість, с'],
  ['pending', 'У черзі'], ['running', 'У роботі'],
]
const sourceColumns = [
  ['title', 'Джерело'], ['type', 'Тип'], ['allowed_messages', 'Дозволені повідомлення'],
  ['voluntary_responses', 'Добровільні відгуки'], ['relevant_inquiries', 'Релевантні звернення'], ['errors', 'Помилки'],
]

export default function AnalyticsPage({ Section, request, formatDate, availabilityLabels, chatTypeLabels }) {
  const [accounts, setAccounts] = useState(null)
  const [sources, setSources] = useState(null)
  const [revision, setRevision] = useState(0)
  const [error, setError] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    Promise.all(['analytics/accounts', 'analytics/sources'].map(path => request(path, { signal: controller.signal })))
      .then(([accountRows, sourceRows]) => {
      if (!controller.signal.aborted) {
        setAccounts(accountRows)
        setSources(sourceRows)
        setError(false)
      }
    }).catch(() => {
      if (!controller.signal.aborted) setError(true)
    })
    return () => controller.abort()
  }, [request, revision])

  return <div className="space-y-4">
    <button type="button" onClick={() => setRevision(value => value + 1)}
      className="rounded-lg border border-white/10 px-3 py-2 text-sm">Оновити статистику</button>
    {error && <p role="alert" className="text-sm text-red-300">Не вдалося завантажити статистику.</p>}
    <Section title="Статистика акаунтів">
      {accounts && <MetricTable columns={accountColumns} empty="Збережених акаунтів поки немає." rows={
        accounts.map(row => ({
          ...row, id: row.account_id, state: row.enabled ? availabilityLabels[row.availability] : 'Вимкнено',
          checked: formatDate(row.last_success_at), duration: durationFormat.format(row.duration_ms / 1000),
        }))
      } />}
    </Section>
    <Section title="Статистика джерел">
      {sources && <MetricTable columns={sourceColumns} empty="Даних за джерелами поки немає." rows={
        sources.map(row => ({ ...row, id: row.chat_id, type: chatTypeLabels[row.chat_type] ?? row.chat_type }))
      } />}
    </Section>
  </div>
}
