import { useEffect, useMemo, useState } from 'react'
import { Ban, CalendarClock, CircleCheck, CircleSlash, Clock3, FlaskConical, History as HistoryIcon, ListChecks, OctagonX, Pause, Play,
  Radio, SearchCheck, SkipForward, Square, TriangleAlert, Users } from 'lucide-react'
import ActionButton from './ActionButton'
import { useAccountDirectory, useStoredState } from './accountStatus'
import { accountKind, accountTone, limitText } from './accountStateRules'
import { cancelledAction } from './buttonActions'
import { Feedback } from './MailingControls'
import { AccountJournal, History, RunJournal } from './MailingHistory'
import { Badge, Block, Fold } from './MailingLayout'
import { accountTitle, button, dateLabel, errors, input, root, rowMatches, statuses, useData } from './mailingData'

const empty = []
const active = ['running', 'paused']
const runTones = { running: 'clear', completed: 'clear', paused: 'wait', stopped: 'error' }
const cards = [['published', 'Опубліковано', CircleCheck], ['queued', 'Очікують', Clock3], ['failed', 'Невдалі', TriangleAlert],
  ['skipped', 'Пропущені', SkipForward], ['review', 'Потребують звірки', SearchCheck], ['cancelled', 'Скасовані', Ban]]
const chatTitle = row => row.title ?? String(row.chat_id)

function elapsed(from, until) {
  const seconds = Math.max(0, Math.floor((new Date(until) - new Date(from)) / 1000))
  const [days, hours, minutes] = [Math.floor(seconds / 86400), Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60]
  return [days && `${days} дн`, (days || hours) && `${hours} год`, `${minutes} хв`, !days && `${seconds % 60} с`].filter(Boolean).join(' ')
}

/** Тривалість активного запуску йде щосекунди; завершеного — рахується до збереженого часу завершення. */
function Elapsed({ run }) {
  const running = active.includes(run.status)
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!running) return undefined
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [running])
  const until = running ? now : run.finished_at
  return run.created_at && until ? elapsed(run.created_at, until) : 'Невідомо'
}

/** Стан акаунта в запуску: лише зі станів його завдань, стану запуску та чинного обмеження акаунта. */
function workState(account, run, limited) {
  if (account.rows.some(row => row.status === 'processing')) return ['Публікує', 'clear']
  if (account.queued) {
    if (run.status === 'paused') return ['На паузі', 'wait']
    return limited ? ['Чекає через обмеження', 'error'] : ['Очікує', 'wait']
  }
  if (account.review) return ['Потребує звірки', 'wait']
  return account.rows.length ? ['Завершено', 'clear'] : ['Завдань немає', 'unknown']
}

function NextAction({ account, run }) {
  // Рядки сервера вже впорядковано за запланованим часом.
  const next = account.rows.find(row => row.status === 'planned')
  if (!next) return '—'
  return <>{chatTitle(next)}<small className="mailing-state block">{run.status === 'paused' ? 'Час невідомий: графік зсунеться після паузи'
    : next.scheduled_at ? dateLabel(next.scheduled_at) : 'Час невідомий'}</small></>
}

function AccountsTable({ accounts, run, onOpen }) {
  const directory = useAccountDirectory()
  if (!accounts.length) return <p className="mailing-state">Акаунтів у цьому запуску немає.</p>
  return <div className="mailing-scroll mailing-scroll-tall"><table className="mailing-stats-table mailing-state-table mailing-run-table">
    <thead><tr>{['Акаунт', 'Стан', 'Поточна група', 'Поточний матеріал', 'Опубліковано', 'Залишилось', 'Помилки', 'Наступна запланована дія'].map(label =>
      <th key={label} scope="col">{label}</th>)}</tr></thead>
    <tbody>{accounts.map(account => {
      const status = directory.statuses.get(account.account_id) ?? account.account_status
      const limited = status && ['limited', 'spam', 'unavailable'].includes(accountKind(status))
      const [label, tone] = workState(account, run, limited)
      const current = account.rows.filter(row => row.status === 'processing')
      return <tr key={account.account_id ?? 'none'} data-run-account={account.account_id ?? 'none'} onClick={() => onOpen(account)}>
        <td><button type="button" className="mailing-account-open" title="Відкрити в журналі"
          onClick={event => { event.stopPropagation(); onOpen(account) }}>{accountTitle(account)}</button></td>
        <td><Badge tone={tone}>{label}</Badge>
          {limited && <small className="mailing-tone block" data-tone={accountTone(status)}>{limitText(status)}</small>}</td>
        <td>{current.length ? <>{chatTitle(current[0])}{current.length > 1 && <small className="mailing-state block">і ще {current.length - 1}</small>}</> : '—'}</td>
        <td>{current.length ? current[0].material ?? 'Невідомо' : '—'}</td>
        <td>{account.published}{account.simulated > 0 && <small className="mailing-state block">симуляцій {account.simulated}</small>}</td>
        <td>{account.queued}</td>
        <td><span className={account.failed ? 'mailing-bad' : undefined}>{account.failed}</span>
          {account.skipped > 0 && <small className="mailing-reason block">пропущено {account.skipped}</small>}
          {account.review > 0 && <small className="mailing-reason block">на звірці {account.review}</small>}</td>
        <td><NextAction account={account} run={run} /></td>
      </tr>
    })}</tbody>
  </table></div>
}

function SkipReasons({ rows }) {
  const reasons = new Map()
  for (const row of rows) if (rowMatches(row, 'skipped')) reasons.set(row.failure_reason, [...(reasons.get(row.failure_reason) ?? []), row])
  if (!reasons.size) return <p className="mailing-state">Пропущених завдань немає.</p>
  return <ul className="mailing-plain-list">{[...reasons].sort((a, b) => b[1].length - a[1].length).map(([reason, items]) => <li key={reason ?? 'none'}>
    <Badge tone="wait">{items.length}</Badge>
    <span>{reason ? errors[reason] ?? reason : 'Невідомо: причину не збережено'}
      <small className="mailing-state block" title={[...new Set(items.map(chatTitle))].join(', ')}>груп: {new Set(items.map(row => row.chat_id)).size}</small></span>
  </li>)}</ul>
}

function RunDetails({ run, name, runs, onRun, coordinator, request, revision, perform, busy, busyReason }) {
  const directory = useAccountDirectory()
  // Зміна статусу будь-якого акаунта (потік SSE) одразу оновлює таблицю й журнал.
  const journal = useData(request, `${root}/runs/${run.id}/journal`, `${revision}:${directory.receivedAt ?? 0}`, 5000)
  const [query, setQuery] = useStoredState('mailingJournal.query', '')
  const [filter, setFilter] = useStoredState('mailingJournal.filter', 'all')
  const [open, setOpen] = useState(() => new Set())
  const accounts = journal.data ?? empty
  const rows = useMemo(() => accounts.flatMap(account => account.rows), [accounts])
  const plans = useMemo(() => new Map(accounts.flatMap(account => account.rows.map(row => [row.plan_id, { account: accountTitle(account), group: chatTitle(row) }]))), [accounts])
  const count = key => rows.filter(row => rowMatches(row, key)).length
  // Після першого завантаження журналу всі показники беруться з одного знімка.
  const total = journal.data ? rows.length : run.total
  const processed = journal.data ? total - count('queued') : run.processed
  const percent = total ? Math.floor(processed * 100 / total) : null
  const attempts = count('published') + count('failed') + count('review')
  const deleted = rows.filter(row => row.deleted_confirmed_at).length
  const simulated = count('simulated')
  const live = active.includes(run.status)
  const scroll = () => requestAnimationFrame(() => document.getElementById('mailing-run-journal')?.scrollIntoView({ block: 'start', behavior: 'smooth' }))
  function show(key) {
    setFilter(filter === key ? 'all' : key)
    setQuery('')
    if (filter !== key) scroll()
  }
  function openAccount(account) {
    setFilter('all')
    setQuery('')
    setOpen(current => new Set(current).add(String(account.account_id ?? 'none')))
    requestAnimationFrame(() => document.querySelector(`[data-journal-id="${account.account_id ?? 'none'}"]`)?.scrollIntoView({ block: 'start', behavior: 'smooth' }))
  }
  function control(command) {
    if (command === 'stop' && !window.confirm('Зупинити цей запуск і скасувати його заплановані завдання?')) return cancelledAction
    return perform(async () => {
      const result = await request(`${root}/runs/${run.id}/${command}`, { method: 'POST' })
      const check = result?.resume_check
      if (!check) return 'Стан запуску оновлено.'
      // Після паузи невиконані публікації зсунуто на тривалість паузи; умови перевірено повторно.
      const minutes = Math.round(check.shifted_seconds / 60)
      return `Кампанію відновлено. Невиконаних публікацій — ${check.planned}${minutes ? `, графік зсунуто на ${minutes} хв` : ''}.`
        + (check.not_current ? ` Не пройдуть перевірку актуальності чи погодження — ${check.not_current}.` : '')
        + (check.account_blocked ? ` Чекають через обмеження акаунта — ${check.account_blocked}.` : '')
    })
  }
  const picker = runs.length > 1 ? <select className={input} aria-label="Номер запуску" value={run.id}
      onChange={event => onRun(Number(event.target.value))}>{runs.map(item => <option key={item.id} value={item.id}>#{item.id} · {statuses[item.status]}</option>)}</select> : `#${run.id}`
  const facts = [
    ['name', 'Кампанія', name], ['run', 'Номер запуску', picker],
    ['state', 'Поточний стан', <span key="state" className="mailing-tags"><Badge tone={runTones[run.status] ?? 'unknown'}>{statuses[run.status] ?? 'Невідомо'}</Badge>
      {run.dry_run && <Badge tone="unknown">Тестовий режим</Badge>}</span>],
    ['started', 'Час початку', run.created_at ? dateLabel(run.created_at) : 'Невідомо'],
    ['elapsed', live ? 'Триває' : 'Тривалість', <Elapsed key={run.id} run={run} />],
    ['processed', 'Оброблено завдань', `${processed} із ${total}`],
  ]
  return <>
    <dl className="mailing-run-facts">{facts.map(([key, label, value]) => <div key={key} data-run-fact={key}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    <div className="mailing-run-progress"><progress aria-label="Прогрес кампанії" className="mailing-progress" value={processed} max={Math.max(total, 1)} />
      <strong>{percent == null ? 'Невідомо' : `${percent}%`}</strong></div>
    {run.status === 'running' && coordinator && !coordinator.running && <p role="alert" className="mailing-reason">
      Координатор зупинено: завдання не виконуються. Запустити його можна у вкладці «Стан акаунтів».</p>}
    {live && <div className="mailing-launch">
      {run.status === 'running'
        ? <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} disabledReason={busyReason} onClick={() => control('pause')}>
          <Pause aria-hidden="true" className="mailing-inline-icon" />Пауза кампанії</ActionButton>
        : <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} disabledReason={busyReason} onClick={() => control('resume')}>
          <Play aria-hidden="true" className="mailing-inline-icon" />Продовжити кампанію</ActionButton>}
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} disabledReason={busyReason} onClick={() => control('stop')}>
        <Square aria-hidden="true" className="mailing-inline-icon" />Зупинити кампанію</ActionButton></div>}
    <Feedback result={journal} />
    <div className="mailing-state-cards" role="group" aria-label="Показники запуску">
      {[...cards, ...(run.dry_run || simulated ? [['simulated', 'Симуляції', FlaskConical]] : [])].map(([key, label, Icon]) =>
        <button key={key} type="button" data-kind={key} aria-pressed={filter === key} title="Показати в журналі" onClick={() => show(key)}>
          <span><Icon aria-hidden="true" className="mailing-inline-icon" />{label}</span>
          <strong>{journal.data ? count(key) : '—'}</strong></button>)}
    </div>
    {journal.data && <p className="mailing-state">Частка успішних серед завершених спроб: {attempts ? `${(count('published') * 100 / attempts).toLocaleString('uk-UA', { maximumFractionDigits: 1 })}%` : '—'}
      {deleted > 0 && ` · видалено після публікації: ${deleted}`}</p>}
    <section className="mailing-stack"><h3 className="mailing-detail-title"><Users aria-hidden="true" />Виконання за акаунтами</h3>
      {journal.data ? <AccountsTable accounts={accounts} run={run} onOpen={openAccount} />
        : !journal.error && <p className="mailing-state" role="status">Завантаження…</p>}</section>
    <section id="mailing-run-journal" className="mailing-stack mailing-run-journal"><h3 className="mailing-detail-title"><ListChecks aria-hidden="true" />Журнал за акаунтами</h3>
      <AccountJournal runId={run.id} result={journal} request={request} perform={perform} query={query} setQuery={setQuery}
        filter={filter} setFilter={setFilter} open={open} setOpen={setOpen} /></section>
    <div className="mailing-columns">
      <section className="mailing-stack"><h3 className="mailing-detail-title"><TriangleAlert aria-hidden="true" />Журнал помилок</h3>
        <RunJournal request={request} revision={revision} runId={run.id} plans={plans} /></section>
      <section className="mailing-stack"><h3 className="mailing-detail-title"><CircleSlash aria-hidden="true" />Причини пропусків</h3>
        {journal.data ? <SkipReasons rows={rows} /> : <p className="mailing-state">Невідомо</p>}</section>
    </div>
  </>
}

/** Вкладка «Поточна розсилка»: хід, керування й журнали запуску вибраної кампанії. */
export default function MailingRun({ profile, current, history, coordinator, request, revision, perform, busy, busyReason, onStop, stopReason,
  onHistory, historyProps }) {
  const [chosen, setChosen] = useState(null)
  const runs = history.data ?? empty
  const run = runs.find(item => item.id === chosen) ?? current
  return <>
    <Block title="Поточна розсилка" Icon={Radio} actions={<>
      <ActionButton type="button" className={button + ' mailing-icon-button'} onClick={onHistory}>
        <HistoryIcon aria-hidden="true" className="mailing-inline-icon" />Історія розсилок</ActionButton>
      <ActionButton type="button" className={button + ' mailing-icon-button text-red-200'} disabled={Boolean(stopReason)} disabledReason={stopReason} onClick={onStop}>
        <OctagonX aria-hidden="true" className="mailing-inline-icon" />Аварійна зупинка</ActionButton>
    </>}>
      <Feedback result={history} />
      {coordinator?.automation.emergency_stopped && <p role="alert" className="mailing-reason">Діє аварійна зупинка. Скинути її можна у вкладці «Стан акаунтів».</p>}
      {/* Вибір останнього запуску знову вмикає автоматичне стеження за новими. */}
      {run ? <RunDetails key={run.id} run={run} name={run.options?.name ?? profile.name} runs={runs} onRun={id => setChosen(id === current?.id ? null : id)}
        coordinator={coordinator} request={request} revision={revision} perform={perform} busy={busy} busyReason={busyReason} />
        : <p className="mailing-state">{!profile ? 'Виберіть або збережіть кампанію.' : history.data ? 'Запусків цієї кампанії ще немає.' : 'Завантаження запусків…'}</p>}
    </Block>
    <Fold id="mailing-tasks" title="Календар публікацій" Icon={CalendarClock}><History {...historyProps} calendar /></Fold>
  </>
}
