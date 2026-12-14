import ActionButton from './ActionButton'
import { actionFetch as fetch, failedAction } from './buttonActions'
import { useCallback, useEffect, useState } from 'react'
import { useAccountDirectory } from './accountStatus'
import { AccountStatusBadge } from './AccountStatusBadge'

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
  ['name', 'Акаунт'], ['state', 'Доступність'], ['antispam', 'Антиспам-статус'], ['checked', 'Остання успішна перевірка'],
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

const reportMetrics = [
  ['publications', 'Публікації'], ['inquiries', 'Вхідні звернення'], ['relevant', 'Релевантні звернення'],
  ['with_reply', 'Звернення з чернеткою відповіді'], ['completed', 'Завершені завдання'], ['errors', 'Помилки завдань'],
]

function Reports({ Section, request, apiUrl, revision }) {
  const [period, setPeriod] = useState('day')
  const [date, setDate] = useState('')
  const [snapshot, setSnapshot] = useState(null)
  const [error, setError] = useState('')
  const [exporting, setExporting] = useState(false)
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
  const query = new URLSearchParams({ period, timezone, ...(date ? { date } : {}) }).toString()

  useEffect(() => {
    const controller = new AbortController()
    request(`analytics/reports?${query}`, { signal: controller.signal }).then(report => {
      if (!controller.signal.aborted) {
        setSnapshot({ query, report })
        setError('')
      }
    }).catch(() => {
      if (!controller.signal.aborted) setError('Не вдалося завантажити звіт.')
    })
    return () => controller.abort()
  }, [query, request, revision])

  async function download() {
    setExporting(true)
    setError('')
    try {
      const response = await fetch(`${apiUrl}/api/analytics/reports?${query}&format=csv`)
      if (!response.ok) throw new Error()
      const url = URL.createObjectURL(await response.blob())
      const link = document.createElement('a')
      link.href = url
      link.download = `gramgpt-${period}-report.csv`
      link.click()
      setTimeout(() => URL.revokeObjectURL(url), 0)
    } catch (error) {
      const message = 'Не вдалося експортувати звіт.'
      setError(message)
      return failedAction(error?.message || message)
    } finally {
      setExporting(false)
    }
  }

  const report = snapshot?.query === query ? snapshot.report : null
  const input = 'rounded-lg border border-white/10 bg-[#090b0a] px-3 py-2 text-sm text-white'
  return <Section title="Звіти">
    <div className="flex flex-wrap items-end gap-3 text-sm text-gray-300">
      <label className="grid gap-1">Період
        <select className={input} value={period} onChange={event => setPeriod(event.target.value)}>
          <option value="day">День</option><option value="week">Тиждень</option><option value="month">Місяць</option>
        </select>
      </label>
      <label className="grid gap-1">Опорна дата
        <input className={input} type="date" value={date} onChange={event => setDate(event.target.value)} />
      </label>
      <ActionButton type="button" disabled={exporting || !report} onClick={download}
        className="rounded-lg border border-white/10 px-3 py-2 text-sm disabled:opacity-40">Експортувати CSV</ActionButton>
    </div>
    {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
    {report && <>
      <p className="text-sm text-gray-400">
        {report.start_date}{report.end_date !== report.start_date && ` – ${report.end_date}`} · {report.timezone}
      </p>
      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3">
        {reportMetrics.map(([key, label]) => <div key={key} className="rounded-lg border border-white/10 p-3">
          <dt className="text-xs text-gray-400">{label}</dt><dd className="mt-1 text-lg font-semibold">{report[key]}</dd>
        </div>)}
      </dl>
      <p className="text-sm">
        Частка звернень із чернеткою відповіді {report.conversion_percent === null ? '—' : `${durationFormat.format(report.conversion_percent)}%`}
      </p>
    </>}
  </Section>
}

export default function AnalyticsPage({ Section, request, apiUrl, formatDate, availabilityLabels, chatTypeLabels }) {
  const directory = useAccountDirectory()
  const [accounts, setAccounts] = useState(null)
  const [sources, setSources] = useState(null)
  const [gemini, setGemini] = useState(null)
  const [revision, setRevision] = useState(0)
  const [error, setError] = useState(false)

  const load = useCallback(signal =>
    Promise.all(['analytics/accounts', 'analytics/sources', 'analytics/gemini'].map(path => request(path, { signal })))
      .then(([accountRows, sourceRows, modelRows]) => {
      if (!signal?.aborted) {
        setAccounts(accountRows)
        setSources(sourceRows)
        setGemini(modelRows)
        setError(false)
      }
    }).catch(error => {
      if (!signal?.aborted) setError(true)
      if (!signal) throw error
    }), [request])
  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load])

  return <div className="space-y-4">
    <ActionButton type="button" onClick={() => { setRevision(value => value + 1); return load() }}
      className="rounded-lg border border-white/10 px-3 py-2 text-sm">Оновити статистику</ActionButton>
    {error && <p role="alert" className="text-sm text-red-300">Не вдалося завантажити статистику.</p>}
    <Section title="Статистика акаунтів">
      {accounts && <MetricTable columns={accountColumns} empty="Збережених акаунтів поки немає." rows={
        accounts.map(row => ({
          ...row, id: row.account_id, state: row.enabled ? availabilityLabels[row.availability] : 'Вимкнено',
          antispam: <AccountStatusBadge status={directory.statuses.get(row.account_id)} />,
          checked: formatDate(row.last_success_at), duration: durationFormat.format(row.duration_ms / 1000),
        }))
      } />}
    </Section>
    <Section title="Статистика джерел">
      {sources && <MetricTable columns={sourceColumns} empty="Даних за джерелами поки немає." rows={
        sources.map(row => ({ ...row, id: row.chat_id, type: chatTypeLabels[row.chat_type] ?? 'Інший тип' }))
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
    <Reports Section={Section} request={request} apiUrl={apiUrl} revision={revision} />
  </div>
}
