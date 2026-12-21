import { lazy, Suspense, useState } from 'react'
import { ChartNoAxesCombined, CircleCheck, CircleSlash, FilterX, History as HistoryIcon, ListChecks, MessagesSquare, Percent, Rocket,
  SearchCheck, SkipForward, TriangleAlert, Users } from 'lucide-react'
import ActionButton from './ActionButton'
import { useAccountDirectory } from './accountStatus'
import { Feedback, Field } from './MailingControls'
import { AccountJournal } from './MailingHistory'
import { Badge, Block } from './MailingLayout'
import { button, dateLabel, errors, input, root, route, statuses, useData } from './mailingData'
import { emptyFilters as initial, periods } from './statsPeriod'

const MailingCharts = lazy(() => import('./MailingCharts'))
const choices = [['profile_id', 'Кампанія', 'Усі кампанії', 'campaigns'], ['account_id', 'Акаунт', 'Усі акаунти', 'accounts'],
  ['chat_id', 'Група', 'Усі групи', 'groups'], ['material_id', 'Матеріал', 'Усі матеріали', 'materials']]
const percent = value => value == null ? '—' : `${value.toLocaleString('uk-UA')}%`
const reasonTitle = value => value ? errors[value] ?? value : 'Невідомо: причину не збережено'
const attempted = row => row.published + row.failed + row.review
const accountName = row => row.name ?? (row.id ? `#${row.id}` : attempted(row) ? 'Невідомий акаунт' : 'Не призначено')
const groupName = row => row.name ?? String(row.id)
const materialName = row => row.name ?? (row.id ? 'Матеріал без назви' : 'Без матеріалу з бібліотеки')

function Filters({ filters, options }) {
  const { values, setValues } = filters
  const set = (name, value) => setValues({ ...values, [name]: value })
  const changed = Object.keys(initial).some(key => values[key] !== initial[key])
  return <div className="mailing-stack" role="group" aria-label="Фільтри статистики">
    <div className="mailing-period" role="group" aria-label="Період">
      {periods.map(([key, label]) => <button key={key} type="button" className={button} aria-pressed={values.period === key}
        onClick={() => set('period', key)}>{label}</button>)}
      {changed && <ActionButton type="button" className={button + ' mailing-icon-button'} onClick={() => setValues(initial)}>
        <FilterX aria-hidden="true" className="mailing-inline-icon" />Скинути фільтри</ActionButton>}
    </div>
    <div className="mailing-stats-filters">
      {values.period === 'custom' && <>
        <Field label="Початок"><input type="date" className={input} max={values.until || undefined} value={values.from} onChange={event => set('from', event.target.value)} /></Field>
        <Field label="Кінець включно"><input type="date" className={input} min={values.from || undefined} value={values.until} onChange={event => set('until', event.target.value)} /></Field>
      </>}
      {choices.map(([key, label, all, list]) => {
        const items = options?.[list] ?? []
        return <Field key={key} label={label}><select className={input} value={values[key]} onChange={event => set(key, event.target.value)}>
          <option value="">{all}</option>
          {values[key] && !items.some(item => String(item.id) === values[key]) && <option value={values[key]}>Вибране значення без історії</option>}
          {items.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></Field>
      })}
    </div>
    {values.period === 'custom' && values.from && values.until && values.from > values.until &&
      <p role="alert" className="mailing-reason">Кінець періоду раніше за початок.</p>}
  </div>
}

function Cards({ data }) {
  const { totals } = data
  const cards = [
    ['runs', 'Усього запусків', Rocket, data.runs_total, data.runs_test > 0 && `із них тестових ${data.runs_test}`],
    ['processed', 'Оброблено завдань', ListChecks, totals.processed, totals.waiting > 0 && `ще очікують ${totals.waiting}`],
    ['published', 'Успішно опубліковано', CircleCheck, totals.published, data.deleted > 0 && `згодом видалено ${data.deleted}`],
    ['failed', 'Невдалі публікації', TriangleAlert, totals.failed],
    ['skipped', 'Пропущено', SkipForward, totals.skipped, 'без спроби надсилання'],
    ['review', 'Потребують звірки', SearchCheck, totals.review],
    ['rate', 'Відсоток успішності', Percent, percent(totals.success_rate), 'серед завершених спроб'],
    ['groups', 'Унікальні групи', MessagesSquare, data.published_groups, 'з опублікованими повідомленнями'],
  ]
  return <dl className="mailing-kpi">{cards.map(([key, label, Icon, value, note]) => <div key={key} data-kpi={key}>
    <dt><Icon aria-hidden="true" className="mailing-inline-icon" />{label}</dt><dd>{value}</dd>{note && <dd className="mailing-kpi-note">{note}</dd>}</div>)}</dl>
}

function SkipReasons({ items }) {
  return items.length ? <ul className="mailing-plain-list">{items.map(item => <li key={item.reason ?? 'none'}>
    <Badge tone="unknown">{item.count}</Badge><span>{reasonTitle(item.reason)}</span></li>)}</ul>
    : <p className="mailing-state">Пропущених публікацій за цими фільтрами немає.</p>
}

function Results({ first, data, name }) {
  if (!data.rows.length) return <p className="mailing-state">Даних за цими фільтрами немає.</p>
  return <>
    <div className="mailing-scroll mailing-details-scroll"><table className="mailing-stats-table">
      <thead><tr>{[first, 'Усього', 'Успішні', 'Невдалі', 'Пропущені', 'Звірка', 'Скасовані', 'Очікують', 'Успішність'].map(label =>
        <th key={label} scope="col">{label}</th>)}</tr></thead>
      <tbody>{data.rows.map(row => <tr key={row.id ?? 'none'}><td><strong>{name(row)}</strong></td>
        {['total', 'published', 'failed', 'skipped', 'review', 'cancelled', 'waiting'].map(key => <td key={key}>{row[key]}</td>)}
        <td>{percent(row.success_rate)}</td></tr>)}</tbody>
    </table></div>
    {data.total > data.rows.length && <p className="mailing-state">Показано {data.rows.length} найбільших із {data.total}.</p>}
  </>
}

function RunResult({ run, request, revision, perform }) {
  const directory = useAccountDirectory()
  const journal = useData(request, `${root}/runs/${run.id}/journal`, `${revision}:${directory.receivedAt ?? 0}`, 10000)
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('all')
  const [open, setOpen] = useState(() => new Set())
  return <section id="mailing-stats-run" className="mailing-stack mailing-run-journal">
    <h3 className="mailing-detail-title"><ListChecks aria-hidden="true" />Детальні результати запуску #{run.id} · {run.name}</h3>
    <p className="mailing-state">Усі завдання запуску незалежно від фільтрів статистики.</p>
    <Feedback result={journal} />
    <AccountJournal runId={run.id} result={journal} request={request} perform={perform} query={query} setQuery={setQuery}
      filter={filter} setFilter={setFilter} open={open} setOpen={setOpen} />
  </section>
}

function Runs({ data, request, revision, perform, onHistory }) {
  const [opened, setOpened] = useState(null)
  const run = data.runs.find(item => item.id === opened)
  return <Block id="mailing-stats-runs" title="Історія розсилок" Icon={HistoryIcon} count={data.runs_total} actions={
    <ActionButton type="button" className={button} onClick={onHistory}>Повна історія й звіти</ActionButton>}>
    {!data.runs.length ? <p className="mailing-state">Запусків за цими фільтрами немає.</p>
      : <div className="mailing-scroll mailing-details-scroll"><table className="mailing-stats-table">
        <thead><tr>{['Запуск', 'Початок', 'Завершення', 'Стан', 'Оброблено', 'Успішні', 'Невдалі', 'Пропущені', 'Звірка', 'Успішність', 'Результати'].map(label =>
          <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{data.runs.map(row => <tr key={row.id} data-stats-run={row.id}>
          <td><strong>#{row.id} · {row.name}</strong>{row.dry_run && <small className="mailing-state block">Тестовий запуск</small>}</td>
          <td>{row.created_at ? dateLabel(row.created_at) : 'Невідомо'}</td><td>{dateLabel(row.finished_at)}</td>
          <td>{statuses[row.status] ?? 'Невідомо'}</td>
          {row.dry_run ? <td colSpan={6} className="mailing-neutral">Без реальних публікацій</td> : <>
            <td className="whitespace-nowrap">{row.processed} із {row.total}</td><td>{row.published}</td><td>{row.failed}</td><td>{row.skipped}</td><td>{row.review}</td>
            <td>{percent(row.success_rate)}</td></>}
          <td><button type="button" className="mailing-text-action" aria-expanded={opened === row.id} aria-label={`Результати запуску #${row.id}`}
            onClick={() => setOpened(opened === row.id ? null : row.id)}>{opened === row.id ? 'Згорнути' : 'Детальніше'}</button></td>
        </tr>)}</tbody>
      </table></div>}
    {data.runs_total > data.runs.length && <p className="mailing-state">Показано останні {data.runs.length} із {data.runs_total}.</p>}
    {run && <RunResult key={run.id} run={run} request={request} revision={revision} perform={perform} />}
  </Block>
}

function ErrorJournal({ journal }) {
  if (!journal.rows.length) return <p className="mailing-state">Помилок за цими фільтрами немає.</p>
  return <>
    <div className="mailing-scroll mailing-details-scroll"><table className="mailing-stats-table">
      <thead><tr>{['Час', 'Результат', 'Акаунт', 'Група', 'Причина', 'Запуск'].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
      <tbody>{journal.rows.map(row => <tr key={row.plan_id}>
        <td className="whitespace-nowrap">{dateLabel(row.at)}</td>
        <td><Badge tone={row.outcome === 'failed' ? 'error' : 'wait'}>{row.outcome === 'failed' ? 'Невдала' : 'Потребує звірки'}</Badge></td>
        <td>{row.account ?? (row.account_id ? `#${row.account_id}` : 'Невідомий акаунт')}</td><td>{row.title ?? row.chat_id}</td>
        <td>{reasonTitle(row.reason)}{row.telegram_error && <small className="mailing-state block">Код Telegram: {row.telegram_error}</small>}</td>
        <td>#{row.run_id} · {row.campaign}</td>
      </tr>)}</tbody>
    </table></div>
    {journal.total > journal.rows.length && <p className="mailing-state">Показано останні {journal.rows.length} із {journal.total}.</p>}
  </>
}

/** Дашборд: картки, графіки й журнали будуються з однієї відповіді сервера, тому завжди узгоджені між собою. */
export default function MailingDashboard({ filters, request, revision, perform, onHistory }) {
  const options = useData(request, root + '/stats/dashboard/options', revision, 60000)
  const result = useData(request, route(root + '/stats/dashboard', filters.scope), revision, 10000)
  // Під час зміни фільтра попередні графіки лишаються на місці, приглушені, доки не надійдуть нові дані.
  const [data, setData] = useState(null)
  if (result.data && result.data !== data) setData(result.data)
  const shown = result.error ? null : result.data ?? data
  const refreshing = !result.data || undefined
  return <>
    <Block title="Статистика розсилки" Icon={ChartNoAxesCombined} actions={<span className="mailing-state">
      Оновлюється автоматично{shown ? ` · ${dateLabel(shown.updated_at)}` : ''}</span>}>
      <Filters filters={filters} options={options.data} />
      <Feedback result={result} />
      {shown ? <div data-refreshing={refreshing}><Cards data={shown} /></div>
        : !result.error && <p role="status" className="mailing-state">Завантаження…</p>}
    </Block>
    {shown && <div className="mailing-stack" data-refreshing={refreshing}>
      <Suspense fallback={<p role="status" className="mailing-state">Завантаження графіків…</p>}>
        <MailingCharts data={shown} accountName={accountName} groupName={groupName} materialName={materialName} /></Suspense>
      <Runs data={shown} request={request} revision={revision} perform={perform} onHistory={onHistory} />
      <Block title="Журнал помилок" Icon={TriangleAlert} count={shown.errors.total}><ErrorJournal journal={shown.errors} /></Block>
      <Block title="Причини пропущених публікацій" Icon={CircleSlash} count={shown.totals.skipped}><SkipReasons items={shown.skip_reasons} /></Block>
      <Block title="Деталізація за акаунтами" Icon={Users} count={shown.accounts.total}><Results first="Акаунт" data={shown.accounts} name={accountName} /></Block>
      <Block title="Деталізація за групами" Icon={MessagesSquare} count={shown.groups.total}><Results first="Група" data={shown.groups} name={groupName} /></Block>
    </div>}
  </>
}
