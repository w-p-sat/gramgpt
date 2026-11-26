import { useEffect, useState } from 'react'

const durationFormat = new Intl.NumberFormat('uk', { maximumFractionDigits: 1 })
const costFormat = new Intl.NumberFormat('uk', { style: 'currency', currency: 'USD', maximumFractionDigits: 6 })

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
const geminiColumns = [
  ['model', 'Модель'], ['requests', 'Запити'], ['cache_hits', 'Результати з кешу'], ['errors', 'Помилки'],
  ['retries', 'Повтори черги'], ['coverage', 'Запитів із токенами'], ['estimate', 'Оцінка, USD'],
]

export default function AnalyticsPage({ Section, request, formatDate, availabilityLabels, chatTypeLabels }) {
  const [accounts, setAccounts] = useState(null)
  const [sources, setSources] = useState(null)
  const [gemini, setGemini] = useState(null)
  const [revision, setRevision] = useState(0)
  const [error, setError] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    Promise.all(['analytics/accounts', 'analytics/sources', 'analytics/gemini'].map(path => request(path, { signal: controller.signal })))
      .then(([accountRows, sourceRows, modelRows]) => {
      if (!controller.signal.aborted) {
        setAccounts(accountRows)
        setSources(sourceRows)
        setGemini(modelRows)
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
    <Section title="Статистика Gemini">
      {gemini && <MetricTable columns={geminiColumns} empty="Записів про використання Gemini поки немає." rows={
        gemini.map(row => ({
          ...row, id: row.model, coverage: `${row.metered_requests} з ${row.requests}`,
          estimate: row.estimated_standard_usd === null ? '—' : costFormat.format(row.estimated_standard_usd),
        }))
      } />}
      {gemini?.filter(row => row.pricing_source && row.metered_requests > 0).map(row => (
        <p key={row.model} className="text-xs text-gray-400">
          Оцінка за доступними токенами й стандартним платним тарифом, перевіреним {row.pricing_verified_on}.{' '}
          <a href={row.pricing_source} target="_blank" rel="noreferrer" className="text-[#a3ff12]">Тарифи Google</a>
        </p>
      ))}
    </Section>
  </div>
}
