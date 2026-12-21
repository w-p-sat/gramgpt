import { useMemo, useState } from 'react'
import { CircleCheck, CircleHelp, CircleOff, Clock3, Hash, History as HistoryIcon, Plug, RefreshCw, Search, ShieldAlert,
  TriangleAlert, Users, X } from 'lucide-react'
import ActionButton from './ActionButton'
import { StatusLiveNote } from './AccountStatusBadge'
import { accountRequest, antispamReasons, antispamSources, antispamStateLabels, checkedText, dateTime, operationLabels, statusText,
  useAccountDirectory } from './accountStatus'
import { matchAccount } from './accountStates'
import { cancelledAction } from './buttonActions'
import { Feedback, PanePages } from './MailingControls'
import { Block } from './MailingLayout'
import { accountKind, accountKinds, accountTone, groupsQuery, limitUntil, mediaLabels, reasonsFor, stateUpdatedAt } from './accountStateRules'
import { button, errors, input, primary, publicationStates, root, route, useData } from './mailingData'

const empty = []
const pageSize = 20
const groupStep = 60
const cards = [['all', 'Усього акаунтів', Users], ['connected', 'Підключені', Plug], ['clear', accountKinds.clear, CircleCheck],
  ['limited', accountKinds.limited, Clock3], ['spam', accountKinds.spam, ShieldAlert],
  ['unavailable', accountKinds.unavailable, CircleOff], ['unknown', accountKinds.unknown, CircleHelp]]
const connections = { connected: 'Підключений', unauthorized: 'Втрата авторизації', not_connected: 'Не підключений' }
const activities = [['all', 'Будь-яка дія'], ['busy', 'Є дія або черга'], ['failed', 'Є невдалі публікації']]
const columns = ['Назва акаунта', 'Стан підключення', 'Поточні обмеження Telegram', 'Завершення обмеження', 'Кількість груп', 'Вибрані групи',
  'Опубліковано сьогодні', 'Опубліковано за весь час', 'Невдалі публікації', 'Поточна дія', 'Останнє оновлення']
const historyStates = ['published', 'sent', 'failed', 'forbidden', 'review', 'not_sent', 'expired', 'planned', 'processing', 'moderation',
  'absent', 'deleted', 'unverifiable', 'cancelled', 'simulated']
const byName = (a, b) => (a.name ?? '').localeCompare(b.name ?? '', 'uk', { numeric: true }) || a.id - b.id
const reasonText = value => value ? errors[value] ?? antispamReasons[value] ?? value : 'Причину не збережено'
const contains = (term, ...values) => !term || values.some(value => String(value ?? '').toLocaleLowerCase('uk').includes(term))
const matchesCard = (status, card) => card === 'all' || (card === 'connected' ? status?.connection === 'connected' : accountKind(status) === card)

/** Підсумок перевірки: пропуски й збої не видаються за оновлений стан. */
function jobSummary(job) {
  const { clear = 0, spam_block = 0, banned = 0, ...rest } = job.summary ?? {}
  const missed = Object.values(rest).reduce((sum, count) => sum + count, 0)
  return [[clear, 'без обмежень'], [spam_block, 'SpamBlock'], [banned, 'заблоковано'], [missed, 'не перевірено']]
    .filter(([count]) => count).map(([count, label]) => ` · ${label}: ${count}`).join('')
}

function Badge({ tone, children, title }) {
  return <span className="mailing-badge mailing-tone" data-tone={tone} title={title}>{children}</span>
}

function limitText(status) {
  const kind = accountKind(status)
  if (kind === 'clear') return accountKinds.clear
  if (kind === 'unknown') return status?.antispam?.state === 'check_failed' ? 'Не вдалося перевірити' : 'Не перевірено'
  // Дата завершення має власну колонку.
  return status.status === 'flood_wait' ? 'FloodWait' : kind === 'spam' ? 'SpamBlock' : statusText(status)
}

function Restriction({ status }) {
  const antispam = status?.antispam ?? {}
  const failed = antispam.attempt_error ?? (antispam.state === 'check_failed' ? antispam.reason : null)
  // Без підключення чинні обмеження перевірити неможливо: сам стан підключення показує сусідня колонка.
  const offline = accountKind(status) === 'unavailable' && status.status !== 'banned'
  return <>
    <Badge tone={offline ? 'unknown' : accountTone(status)} title={checkedText(status)}>{offline ? 'Невідомо' : limitText(status)}</Badge>
    {status?.group_restrictions?.length > 0 && <small className="mailing-reason block">обмеження в групах: {status.group_restrictions.length}</small>}
    {failed && <small className="mailing-bad block">перевірка не вдалася: {reasonText(failed)}</small>}
  </>
}

function untilText(status) {
  const until = limitUntil(status)
  if (until) return dateTime(until)
  return ['spam', 'limited'].includes(accountKind(status)) ? 'Невідомо' : '—'
}

function Action({ row, checking }) {
  if (checking) return <Badge tone="wait">Перевірка статусу</Badge>
  if (!row) return '—'
  if (row.running) return <><Badge tone="clear">{row.running.title ?? 'Виконує завдання'}</Badge>
    {row.running.chat && <small className="mailing-state block">{row.running.chat}</small>}</>
  if (row.pending) return <Badge tone="wait">У черзі: {row.pending}</Badge>
  if (row.planned) return <><Badge tone="wait">Очікує публікації</Badge>
    <small className="mailing-state block">{dateTime(row.next_publication_at)} · заплановано {row.planned}</small></>
  return <Badge tone="unknown">Без завдань</Badge>
}

function Facts({ account, status, details }) {
  const antispam = status?.antispam ?? {}
  const until = limitUntil(status)
  const facts = [
    ['Підключення', `${connections[status?.connection] ?? 'Невідомо'}${account.enabled === false ? ', вимкнено у GramGPT' : ''}`],
    ['Обмеження Telegram', status ? statusText(status) : 'Невідомо'],
    ['Завершення', until ? dateTime(until) : ['spam', 'limited'].includes(accountKind(status)) ? 'Telegram не вказав час' : '—'],
    ['Причина', antispam.reason ? reasonText(antispam.reason) : '—'],
    ['Джерело', antispam.source ? antispamSources[antispam.source] ?? antispam.source : '—'],
    ['Перевірка', checkedText(status)],
  ]
  if (antispam.attempt_error) facts.push(['Остання спроба', `${dateTime(antispam.attempt_at)} — ${reasonText(antispam.attempt_error)}`])
  return <>
    <dl className="mailing-facts">{facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    {details?.restrictions.length > 0 && <ul className="mailing-plain-list" aria-label="Чинні обмеження">
      {details.restrictions.map((row, index) => <li key={index}>
        <Badge tone={row.needs_confirmation ? 'error' : 'wait'}>{row.scope === 'mailing_join' ? 'Вступ до груп' : 'Акаунт'}</Badge>
        <span>{reasonText(row.reason === 'rate_limit' ? 'flood_wait' : row.reason)}{row.until ? ` — до ${dateTime(row.until)}` : ' — час завершення невідомий'}
          {row.needs_confirmation && '. Зняття підтверджує оператор: «Статистика» → «Стан акаунтів».'}</span></li>)}
    </ul>}
  </>
}

function RestrictionHistory({ id, request, revision }) {
  const [opened, setOpened] = useState(false)
  const result = useData(request, opened ? `account-status/${id}/history` : null, revision)
  return <details className="mailing-subpanel" onToggle={event => setOpened(event.currentTarget.open)}>
    <summary>Історія обмежень</summary>
    <Feedback result={result} />
    {result.data && (result.data.length ? <ul className="mailing-plain-list">{result.data.map((row, index) => <li key={index}>
      <span className="mailing-state">{dateTime(row.occurred_at)}</span>
      <span>{antispamStateLabels[row.state] ?? row.state}{row.until ? ` до ${dateTime(row.until)}` : ''}
        {row.reason ? ` · ${reasonText(row.reason)}` : ''}{row.operation ? ` · ${operationLabels[row.operation] ?? row.operation}` : ''}</span>
    </li>)}</ul> : <p className="mailing-state">Змін статусу ще не зафіксовано.</p>)}
  </details>
}

function Failures({ details }) {
  if (!details) return <p className="mailing-state" role="status">Завантаження…</p>
  const reasons = new Map()
  for (const row of details.failures) {
    const item = reasons.get(row.reason) ?? { reason: row.reason, count: 0, last_at: row.last_at, groups: [] }
    item.count += row.count
    item.groups.push(row.title ?? String(row.chat_id))
    reasons.set(row.reason, item)
  }
  if (!reasons.size) return <p className="mailing-state">Невдалих публікацій немає.</p>
  return <ul className="mailing-plain-list">{[...reasons.values()].sort((a, b) => b.count - a.count).map(item => <li key={item.reason ?? 'none'}>
    <Badge tone="error">{item.count}</Badge>
    <span>{reasonText(item.reason)}<small className="mailing-state block" title={item.groups.join(', ')}>
      груп: {item.groups.length} · востаннє {dateTime(item.last_at)}</small></span></li>)}</ul>
}

function Right({ label, has, allowed = true }) {
  const text = !has ? 'немає права в Telegram' : allowed ? 'дозволено' : 'право є, але правила групи не дозволяють'
  return <Badge tone={!has ? 'error' : allowed ? 'clear' : 'wait'} title={`${label}: ${text}`}>
    {has && allowed ? '✓' : has ? '!' : '✕'} {label}</Badge>
}

function Groups({ id, status, selected, details, request, revision }) {
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('all')
  const [limit, setLimit] = useState(groupStep)
  const load = useMemo(() => groupsQuery(request, { account_ids: [id] }), [id, request])
  const result = useData(load, `${root}/sources/by-accounts`, revision)
  const restricted = new Set(status?.group_restrictions ?? empty)
  const refusals = new Map()
  for (const row of details?.failures ?? empty) if (!refusals.has(row.chat_id)) refusals.set(row.chat_id, row.reason)
  const groups = new Map((result.data?.groups ?? empty).map(group => [group.chat_id, group]))
  const account = result.data?.accounts[0]
  const all = (account?.groups ?? empty).filter(row => groups.has(row.chat_id)).map(row => {
    const group = groups.get(row.chat_id)
    const reasons = reasonsFor(group, row.rights)
    // Право писати є, але Telegram нещодавно відмовив саме в цій групі.
    if (restricted.has(row.chat_id) && row.rights.includes('text')) {
      reasons.unshift(`Telegram відмовив у публікації: ${reasonText(refusals.get(row.chat_id))}`)
    }
    return { group, rights: row.rights, reasons }
  })
  const term = query.trim().toLocaleLowerCase('uk').replace(/^@/, '')
  const rows = all.filter(item => contains(term, item.group.title, item.group.username, item.group.chat_id)
    && (filter === 'all' || (filter === 'selected' ? selected.has(item.group.chat_id)
      : (filter === 'available') === !item.reasons.length)))
  return <>
    <div className="mailing-tree-tools">
      <div className="mailing-search"><Search aria-hidden="true" className="mailing-inline-icon" />
        <input className={input} type="search" aria-label="Пошук групи акаунта" placeholder="Пошук за назвою групи" maxLength={120} value={query}
          onChange={event => { setQuery(event.target.value); setLimit(groupStep) }} /></div>
      <select className={input} aria-label="Доступність груп" value={filter} onChange={event => { setFilter(event.target.value); setLimit(groupStep) }}>
        <option value="all">Усі групи</option><option value="available">Доступні</option>
        <option value="blocked">Недоступні</option><option value="selected">Вибрані в кампанії</option></select>
    </div>
    <Feedback result={result} />
    {result.data && <p className="mailing-state">Показано {rows.length} із {all.length} · доступні {all.filter(item => !item.reasons.length).length}
      {' · '}{account?.synced_at ? `права станом на ${dateTime(account.synced_at)}` : 'групи ще не отримано з Telegram'}</p>}
    {!result.data && !result.error && <p className="mailing-state" role="status">Завантаження груп…</p>}
    <ul className="mailing-list" aria-label="Групи акаунта">{rows.slice(0, limit).map(({ group, rights, reasons }) => <li key={group.chat_id} data-account-group={group.chat_id}>
      <div className="mailing-list-row"><div className="mailing-list-main">
        <strong title={group.title}>{group.title ?? group.chat_id}</strong>
        <span className="mailing-tags">
          <Badge tone={reasons.length ? 'error' : 'clear'}>{reasons.length ? 'Недоступна' : 'Доступна'}</Badge>
          {selected.has(group.chat_id) && <Badge tone="clear">у кампанії</Badge>}
          <Right label="повідомлення" has={rights.includes('text')} />
          {Object.entries(mediaLabels).map(([kind, label]) => <Right key={kind} label={label} has={rights.includes(kind)}
            allowed={group.media.includes(kind)} />)}
        </span>
        {reasons.length > 0 && <small className="mailing-reason">{reasons.join(' · ')}</small>}
      </div></div></li>)}</ul>
    {rows.length > limit && <button type="button" className="mailing-text-action" onClick={() => setLimit(value => value + groupStep)}>
      Показати ще ({rows.length - limit})</button>}
  </>
}

function PublicationHistory({ id, request, revision }) {
  const [state, setState] = useState('')
  const [page, setPage] = useState(0)
  const result = useData(request, route(root + '/stats/publications', { account_id: id, state, limit: pageSize, offset: page * pageSize }), revision, 10000)
  const rows = result.data?.rows ?? empty
  return <>
    <div className="mailing-list-tools">
      <select className={input + ' mailing-narrow'} aria-label="Стан публікації" value={state} onChange={event => { setState(event.target.value); setPage(0) }}>
        <option value="">Усі стани</option>
        {historyStates.map(key => <option key={key} value={key}>{publicationStates[key]}</option>)}
      </select>
      {result.data && <span>Записів: {result.data.total}</span>}
    </div>
    <Feedback result={result} />
    {!result.data && !result.error && <p className="mailing-state" role="status">Завантаження історії…</p>}
    {rows.length > 0 && <div className="mailing-scroll mailing-scroll-tall"><table className="mailing-stats-table mailing-history-table">
      <thead><tr>{['Дата й час', 'Група', 'Кампанія', 'Стан', 'Причина'].map(label => <th key={label}>{label}</th>)}</tr></thead>
      <tbody>{rows.map(row => <tr key={row.plan_id}>
        <td className="whitespace-nowrap">{dateTime(row.published_at ?? row.started_at ?? row.scheduled_at)}</td>
        <td>{row.title ?? row.chat_id}{row.message_link && row.published_at && <a className="mailing-link" href={row.message_link} target="_blank" rel="noreferrer">Повідомлення</a>}</td>
        <td>{row.campaign}</td>
        <td className={`mailing-state-${row.state}`}>{publicationStates[row.state] ?? row.state}{row.dry_run && row.state !== 'simulated' && ' (тестовий режим)'}</td>
        <td>{row.reason ? reasonText(row.reason) : '—'}</td>
      </tr>)}</tbody></table></div>}
    {result.data && !rows.length && <p className="mailing-state">Публікацій за цими умовами немає.</p>}
    {result.data?.total > pageSize && <PanePages page={page} size={pageSize} length={(page + 1) * pageSize < result.data.total ? pageSize : 0} onPage={setPage} />}
  </>
}

function Details({ account, status, selected, request, revision, onClose }) {
  const result = useData(request, `${root}/accounts/${account.id}/state`, revision, 10000)
  return <Block id="mailing-account-details" title={account.name} Icon={Users}
    actions={<><Badge tone={accountTone(status)}>{limitText(status)}</Badge>
      <button type="button" className={button + ' mailing-icon-button'} aria-label="Закрити деталі акаунта" onClick={onClose}>
        <X aria-hidden="true" className="mailing-inline-icon" />Закрити</button></>}>
    <Feedback result={result} />
    <div className="mailing-columns">
      <section className="mailing-stack"><h3 className="mailing-detail-title"><ShieldAlert aria-hidden="true" />Наявні обмеження</h3>
        <Facts account={account} status={status} details={result.data} />
        <RestrictionHistory id={account.id} request={request} revision={revision} /></section>
      <section className="mailing-stack"><h3 className="mailing-detail-title"><TriangleAlert aria-hidden="true" />Причини помилок</h3>
        {(result.data || !result.error) && <Failures details={result.data} />}</section>
    </div>
    <section className="mailing-stack"><h3 className="mailing-detail-title"><Hash aria-hidden="true" />Групи та права на публікацію</h3>
      <Groups id={account.id} status={status} selected={selected} details={result.data} request={request} revision={revision} /></section>
    <section className="mailing-stack"><h3 className="mailing-detail-title"><HistoryIcon aria-hidden="true" />Історія публікацій</h3>
      <PublicationHistory id={account.id} request={request} revision={revision} /></section>
  </Block>
}

/** Вкладка «Стан акаунтів»: зведення, таблиця та деталі лише з даних сервера. */
export default function MailingAccountState({ accounts, accountsResult, selected, chatIds, request, revision }) {
  const directory = useAccountDirectory()
  const overview = useData(request, route(root + '/accounts/overview', { chat_ids: chatIds }), revision, 10000)
  const [card, setCard] = useState('all')
  const [query, setQuery] = useState('')
  const [scope, setScope] = useState('all')
  const [activity, setActivity] = useState('all')
  const [openId, setOpenId] = useState(null)
  const chosen = useMemo(() => new Set(selected), [selected])
  const chats = useMemo(() => new Set(chatIds), [chatIds])
  const { statuses, job } = directory
  const checking = job?.status === 'running'
  const visible = accounts.filter(account => {
    const row = overview.data?.[account.id]
    return matchesCard(statuses.get(account.id), card) && matchAccount(account, query)
      && (scope === 'all' || (scope === 'campaign') === chosen.has(account.id))
      && (activity === 'all' || (activity === 'failed' ? row?.failed > 0 : Boolean(row?.running || row?.pending || row?.planned)))
  }).sort(byName)
  const filtered = visible.length !== accounts.length
  const opened = accounts.find(account => account.id === openId)
  function open(id) {
    setOpenId(openId === id ? null : id)
    if (openId !== id) requestAnimationFrame(() => document.getElementById('mailing-account-details')?.scrollIntoView({ block: 'start', behavior: 'smooth' }))
  }
  async function refresh() {
    if (!window.confirm(`Оновити стан акаунтів (${visible.length}) через офіційний @SpamBot?\n\nКожен акаунт надішле боту /start і прочитає відповідь. Між акаунтами пауза 4 с. Акаунти з FloodWait, вимкнені й не підключені буде пропущено. Повідомлення в групи не надсилаються.`)) return cancelledAction
    await accountRequest('account-status/check', 'POST', filtered ? { account_ids: visible.map(account => account.id) } : { all: true })
    // Кнопка повідомляє про завершення лише після фактичного закінчення перевірки на сервері.
    let current = await accountRequest('account-status/check')
    while (current?.status === 'running') {
      await new Promise(resolve => setTimeout(resolve, 2000))
      current = await accountRequest('account-status/check')
    }
    if (current?.status === 'stopped') return cancelledAction
    if (current?.status !== 'finished') throw new Error('Перевірку не завершено')
  }
  return <>
    <div className="mailing-state-cards" role="group" aria-label="Зведення стану акаунтів">
      {cards.map(([key, label, Icon]) => <button key={key} type="button" data-kind={key} aria-pressed={card === key} onClick={() => setCard(card === key ? 'all' : key)}>
        <span><Icon aria-hidden="true" className="mailing-inline-icon" />{label}</span>
        <strong>{!accountsResult.data || !directory.loaded ? '—' : accounts.filter(account => matchesCard(statuses.get(account.id), key)).length}</strong>
      </button>)}
    </div>
    <Block id="mailing-accounts-state" title="Акаунти" Icon={Users} count={visible.length}
      actions={<ActionButton type="button" className={primary + ' mailing-icon-button'} disabled={checking || !visible.length}
        disabledReason={checking ? 'Недоступно: перевірка вже виконується.' : 'Недоступно: акаунтів за цими умовами немає.'} onClick={refresh}>
        <RefreshCw aria-hidden="true" className="mailing-inline-icon" />Оновити стан акаунтів</ActionButton>}>
      <div className="mailing-state-tools">
        <div className="mailing-search"><Search aria-hidden="true" className="mailing-inline-icon" />
          <input className={input} type="search" aria-label="Пошук у стані акаунтів" placeholder="Пошук акаунта" maxLength={120} value={query}
            onChange={event => setQuery(event.target.value)} /></div>
        <select className={input} aria-label="Стан акаунта" value={card} onChange={event => setCard(event.target.value)}>
          {cards.map(([key, label]) => <option key={key} value={key}>{key === 'all' ? 'Будь-який стан' : label}</option>)}</select>
        <select className={input} aria-label="Участь у кампанії" value={scope} onChange={event => setScope(event.target.value)}>
          <option value="all">Усі акаунти</option><option value="campaign">Акаунти кампанії</option><option value="other">Поза кампанією</option></select>
        <select className={input} aria-label="Дія та помилки" value={activity} onChange={event => setActivity(event.target.value)}>
          {activities.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select>
      </div>
      <Feedback result={accountsResult} /><Feedback result={overview} />
      {directory.error && <p role="alert" className="text-sm text-red-300">{directory.error}</p>}
      {job && <div className="mailing-list-tools" role="status"><span>{checking ? 'Оновлення стану' : 'Останнє оновлення стану'}: {job.done} із {job.total}
        {jobSummary(job)}{job.finished_at ? ` · завершено ${dateTime(job.finished_at)}` : ''}</span>
        {checking && <button type="button" className="mailing-text-action" onClick={() => accountRequest('account-status/check/stop', 'POST').catch(() => {})}>Зупинити перевірку</button>}</div>}
      {visible.length > 0 && <div className="mailing-scroll mailing-scroll-tall"><table className="mailing-stats-table mailing-state-table">
        <thead><tr>{columns.map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{visible.map(account => {
          const status = statuses.get(account.id)
          const row = overview.data?.[account.id]
          const updated = stateUpdatedAt(status)
          return <tr key={account.id} data-account-row={account.id} data-opened={openId === account.id || undefined} onClick={() => open(account.id)}>
            <td><button type="button" className="mailing-account-open" aria-expanded={openId === account.id}
              onClick={event => { event.stopPropagation(); open(account.id) }}>{account.name}</button>
              {chosen.has(account.id) && <small className="mailing-state block">у кампанії</small>}</td>
            <td>{status ? <Badge tone={status.connection === 'connected' ? 'clear' : 'error'}>{connections[status.connection] ?? 'Невідомо'}</Badge> : <Badge tone="unknown">Невідомо</Badge>}
              {account.enabled === false && <small className="mailing-bad block">вимкнено</small>}</td>
            <td><Restriction status={status} /></td>
            <td>{untilText(status)}</td>
            <td title={row?.synced_at ? `Список груп оновлено ${dateTime(row.synced_at)}` : 'Список груп ще не отримано з Telegram'}>
              {row && (row.synced_at || row.groups) ? row.groups : '—'}</td>
            <td title={chosen.has(account.id) ? 'Групи кампанії, у яких перебуває акаунт' : 'Акаунт не вибрано в кампанії'}>
              {row && chosen.has(account.id) ? row.selected : '—'}</td>
            <td>{row?.published_today ?? '—'}</td>
            <td>{row?.published ?? '—'}</td>
            <td><span className={row?.failed ? 'mailing-bad' : undefined}>{row?.failed ?? '—'}</span>
              {row?.review > 0 && <small className="mailing-reason block">на звірці: {row.review}</small>}</td>
            <td><Action row={row} checking={checking && job.current === account.id} /></td>
            <td title={checkedText(status)}>{updated ? dateTime(updated) : 'Ще не оновлювався'}</td>
          </tr>
        })}</tbody>
      </table></div>}
      {!visible.length && !accountsResult.error && <p className="mailing-state">{accounts.length ? 'Акаунтів за цими умовами немає.'
        : accountsResult.data ? 'Акаунтів ще немає.' : 'Завантаження акаунтів…'}</p>}
      <StatusLiveNote directory={directory} />
    </Block>
    {opened && <Details key={opened.id} account={opened} status={statuses.get(opened.id)} selected={chats} request={request} revision={revision}
      onClose={() => setOpenId(null)} />}
  </>
}
