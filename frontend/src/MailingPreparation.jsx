import ActionButton from './ActionButton'
import { useState } from 'react'
import { ListChecks, MoreHorizontal, RefreshCw, Search, Square, UserPlus } from 'lucide-react'
import { button, input, root, json, useData, errors, dateLabel, preparationStates, membershipStates, referenceStates } from './mailingData'
import { Feedback, Field } from './MailingControls'

const reason = value => value ? errors[value] ?? value : null
const manual = ['captcha_required', 'join_pending', 'posting_forbidden', 'telegram_restricted', 'join_failed']

function Metric({ label, value, tone }) {
  return <div className={tone ? `mailing-metric-${tone}` : undefined}><dt>{label}</dt><dd>{value ?? '—'}</dd></div>
}

export function PreparationMetrics({ summary }) {
  if (!summary) return null
  const states = summary.by_status
  const members = summary.memberships
  return <dl className="mailing-metrics mailing-stats-metrics">
    <Metric label="Готові до розсилки" value={summary.ready} tone="ok" />
    <Metric label="Уже є учасником (членств)" value={members.member} tone="ok" />
    <Metric label="Вступ виконано (членств)" value={members.joined} tone="ok" />
    <Metric label="Не є учасником (груп)" value={states.not_member} tone="warn" />
    <Metric label="У черзі на вступ" value={summary.join_queue} />
    <Metric label="Заявки на вступ" value={summary.join_requests} tone="warn" />
    <Metric label="Потрібна CAPTCHA" value={states.captcha_required} tone="warn" />
    <Metric label="Публікації дозволені, без погодження" value={states.posting_allowed} />
    <Metric label="Публікації заборонені" value={states.posting_forbidden} tone="bad" />
    <Metric label="Обмеження Telegram" value={states.telegram_restricted} tone="bad" />
    <Metric label="Потребують ручного втручання" value={summary.manual} tone="warn" />
  </dl>
}

export function MembershipList({ group, actions }) {
  const rows = group.accounts.filter(row => row.visible)
  if (!rows.length) return <span className="mailing-state">Жоден вибраний акаунт не є учасником</span>
  return <ul className="mailing-prep-accounts">{rows.map(row => <li key={row.account_id}>
    <span className="mailing-prep-account">{row.account ?? `#${row.account_id}`}:</span>
    <span className={`mailing-badge mailing-prep-${row.membership}`}>{membershipStates[row.membership] ?? row.membership}</span>
    {row.posting && <span className={`mailing-badge ${row.posting === 'allowed' ? 'mailing-ok' : 'mailing-bad'}`}>
      {row.posting === 'allowed' ? 'публікації дозволені' : 'публікації заборонені'}</span>}
    {row.checking && <small className="text-gray-400">перевірка після {dateLabel(row.verify_after)}</small>}
    {row.reason && <small className="text-gray-400">{reason(row.reason)}</small>}
    {row.account_issue && <small className="mailing-bad">{reason(row.account_issue)}</small>}
    {row.retry_at && <small className="text-gray-400">до {dateLabel(row.retry_at)}</small>}
    {actions?.(row)}
  </li>)}</ul>
}

const refreshStates = {
  running: 'Перевірка триває', stopping: 'Зупинення після поточного запиту', stopped: 'Перевірку зупинено',
  finished: 'Перевірку завершено', failed: 'Перевірку перервано через помилку',
}
const emptyFilters = { status: '', account: '', membership: '', posting: '', manual: '' }

// Рядки акаунтів, за якими фільтрується група: вибраний акаунт або всі акаунти кампанії.
const accountRows = (group, account) => account ? group.accounts.filter(row => String(row.account_id) === account) : group.accounts
const needsOperator = (group, rows) => manual.includes(group.status) ||
  rows.some(row => row.account_issue || ['captcha_required', 'join_pending', 'telegram_restricted', 'join_failed'].includes(row.membership))

function matches(group, filters) {
  const rows = accountRows(group, filters.account)
  if (filters.status && group.status !== filters.status) return false
  if (filters.account && !rows.some(row => row.visible)) return false
  if (filters.membership && !rows.some(row => row.membership === filters.membership)) return false
  if (filters.posting === 'unknown' ? rows.some(row => row.posting) : filters.posting && !rows.some(row => row.posting === filters.posting)) return false
  if (filters.manual && needsOperator(group, rows) !== (filters.manual === 'yes')) return false
  return true
}

function RefreshProgress({ job, busy, onStop }) {
  if (!job || job.status === 'idle') return null
  const running = job.status === 'running' || job.status === 'stopping'
  const failed = [...job.errors].reverse()
  return <section className="mailing-subpanel mailing-refresh" aria-label="Перевірка статусів груп">
    <div className="mailing-refresh-head">
      <strong>{refreshStates[job.status] ?? job.status}</strong>
      <span>Перевірено груп: {job.checked} з {job.total}</span>
      <span>Запитів до Telegram: {job.reads}</span>
      <span>Оновлено членств: {job.updated}</span>
      <span className={job.error_count ? 'mailing-bad' : undefined}>Помилок: {job.error_count}</span>
      {job.skipped_count > 0 && <span>Пропущено: {job.skipped_count}</span>}
      {job.status === 'running' && <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} onClick={onStop}>
        <Square aria-hidden="true" className="mailing-inline-icon" />Зупинити перевірку</ActionButton>}
    </div>
    <progress className="mailing-progress" max={job.total || 1} value={job.checked}
      aria-label={`Перевірено груп ${job.checked} з ${job.total}`} />
    {running && <p className="mailing-state">Лише читання груп з паузою між запитами: без вступу й без повідомлень. Акаунт з обмеженням Telegram пропускається до кінця перевірки.</p>}
    {failed.length > 0 && <details><summary>Помилки перевірки ({job.error_count})</summary>
      <ul className="text-sm">{failed.map((item, index) => <li key={index}>
        {item.title ?? item.chat_id} · {item.account ?? `#${item.account_id}`}: <span className="mailing-bad">{reason(item.reason)}</span></li>)}</ul>
    </details>}
    {job.skipped.length > 0 && <details><summary>Пропущено без запиту ({job.skipped_count})</summary>
      <ul className="text-sm">{job.skipped.map((item, index) => <li key={index}>
        {item.title ?? item.chat_id} · {item.account ?? `#${item.account_id}`}: {reason(item.reason)}</li>)}</ul>
    </details>}
  </section>
}

function RowMenu({ label, items }) {
  const available = items.filter(Boolean)
  if (!available.length) return null
  return <details className="mailing-row-menu">
    <summary aria-label={label} title="Дії"><MoreHorizontal aria-hidden="true" className="mailing-inline-icon" /></summary>
    <div role="menu">{available}</div>
  </details>
}

export default function MailingPreparation({ profile, dirty, request, perform, busy, revision, onProfile }) {
  const [text, setText] = useState('')
  const [filters, setFilters] = useState(emptyFilters)
  const [selected, setSelected] = useState([])
  const [started, setStarted] = useState(0)
  const path = profile ? `${root}/profiles/${profile.id}/preparation` : null
  // Стан перевірки — легкий запит до пам'яті сервера без звернень до Telegram; прихована вкладка його не опитує.
  const refresh = useData(request, path && `${path}/refresh`, `${revision}:${started}`, 2000)
  const job = refresh.data
  const running = job?.status === 'running' || job?.status === 'stopping'
  const result = useData(request, path, `${revision}:${running ? 'running' : job?.finished_at ?? ''}`, running ? 5000 : 15000)
  if (!profile) return <p className="mailing-state">Збережіть кампанію, щоб імпортувати посилання на групи або синхронізувати членство. Для чернетки достатньо назви. Для синхронізації виберіть акаунти й збережіть їх у чернетці.</p>
  const view = result.data
  const groups = view?.groups ?? []
  const visible = groups.filter(group => matches(group, filters))
  const joinable = groups.filter(group => group.joinable)
  const ids = new Set(groups.map(group => group.chat_id))
  const chosen = selected.filter(id => ids.has(id))
  const joinPlan = joinable.filter(group => chosen.includes(group.chat_id))
  const names = Object.fromEntries((view?.accounts ?? []).map(item => [item.account_id, item.name ?? `#${item.account_id}`]))
  const pending = (view?.references ?? []).filter(item => item.status === 'pending' || item.status === 'rate_limited')
  const filtered = Object.values(filters).some(Boolean)
  const filter = (key, value) => setFilters(current => ({ ...current, [key]: value }))
  function guard() {
    if (dirty) throw new Error('Спочатку збережіть зміни профілю кампанії.')
  }
  function importLinks() {
    return perform(async () => {
      guard()
      if (!text.trim()) throw new Error('Вставте @username або t.me-посилання груп.')
      const outcome = await request(`${path}/import`, json('POST', { entries: text.split('\n') }))
      onProfile(outcome.profile)
      setText('')
      return [`Додано до кампанії: ${outcome.added}`, outcome.already && `уже в кампанії: ${outcome.already}`,
        outcome.pending.length && `потребують пошуку в Telegram: ${outcome.pending.length}`,
        outcome.invalid.length && `не додано: ${outcome.invalid.length} (${[...new Set(outcome.invalid.map(item => reason(item.reason)))].join('; ')})`,
        outcome.overflow && `не вмістилося через ліміт 100 груп: ${outcome.overflow}`].filter(Boolean).join(' · ')
    })
  }
  function sync() {
    return perform(async () => {
      guard()
      const outcome = await request(`${path}/sync`, { method: 'POST' })
      const failed = outcome.sync.filter(item => !item.synced)
      return `Членство синхронізовано для акаунтів: ${outcome.sync.length - failed.length}` +
        (failed.length ? ` · пропущено: ${failed.map(item => `${item.name} — ${reason(item.reason)}`).join(', ')}` : '')
    })
  }
  function resolve() {
    if (!window.confirm(`Знайти в Telegram групи за ${pending.length} імпортованими @username? Буде виконано лише читання з паузами між запитами, без вступу до груп.`)) return
    return perform(async () => {
      guard()
      const outcome = await request(`${path}/resolve`, json('POST', { confirm: true }))
      onProfile(outcome.profile)
      return `Знайдено груп: ${outcome.resolved}, додано до кампанії: ${outcome.added}` +
        (outcome.stopped ? ` · пошук зупинено: ${reason(outcome.stopped)}` : '')
    })
  }
  function startRefresh(all) {
    const count = all ? groups.length : chosen.length
    if (!window.confirm(`Перевірити в Telegram членство й права акаунтів у ${count} ${all ? 'групах кампанії' : 'вибраних групах'}?\n\n` +
      'Буде виконано лише читання груп по одній з паузою між запитами: без вступу до груп і без надсилання повідомлень. ' +
      'Погодження груп не змінюються. Акаунт з обмеженням Telegram (FloodWait) пропускається до кінця перевірки, його групи не передаються іншим акаунтам. ' +
      'CAPTCHA, позначена вручну, і перевірка нового учасника залишаються без змін.')) return
    return perform(async () => {
      guard()
      const outcome = await request(`${path}/refresh`, json('POST', all ? { confirm: true } : { confirm: true, chat_ids: chosen }))
      setStarted(value => value + 1)
      return `Перевірку статусів запущено: груп ${outcome.total}.`
    })
  }
  function stopRefresh() {
    return perform(async () => {
      await request(`${path}/refresh/stop`, { method: 'POST' })
      setStarted(value => value + 1)
      return 'Перевірку буде зупинено після поточного запиту.'
    })
  }
  function join() {
    const byAccount = Object.entries(joinPlan.reduce((total, group) => ({ ...total, [group.join_account_id]: (total[group.join_account_id] ?? 0) + 1 }), {}))
      .map(([account, count]) => `${names[account] ?? account}: ${count}`).join(', ')
    const limits = view.limits
    if (!window.confirm(`Вступити до ${joinPlan.length} погоджених груп? Розподіл: ${byAccount}.\n\nВступи виконуються по одному з паузою ${Math.round(limits.join_interval_seconds / 60)} хв на акаунт, не більше ${limits.join_daily_limit} на добу. Після вступу публікації заборонені до перевірки нового учасника. CAPTCHA проходите вручну. Під час обмежень Telegram вступ призупиняється й не передається іншим акаунтам.`)) return
    return perform(async () => {
      const outcome = await request(`${path}/join`, json('POST', { confirm: true, chat_ids: joinPlan.map(group => group.chat_id) }))
      setSelected(current => current.filter(id => !joinPlan.some(group => group.chat_id === id)))
      return `Поставлено в чергу на вступ: ${outcome.queued.length}` + (outcome.skipped.length ? ` · пропущено: ${outcome.skipped.length}` : '') +
        (outcome.automation ? '' : ' · Вступ почнеться після ввімкнення спільної автоматизації.')
    })
  }
  function membershipAction(group, row, action) {
    const target = `${root}/preparation/memberships/${row.account_id}/${group.chat_id}/${action}`
    if (action === 'check' && !window.confirm('Перевірити в Telegram членство й права акаунта в цій групі? Робіть це після ручного проходження CAPTCHA або схвалення заявки.')) return
    if (action === 'captcha' && !window.confirm('Позначити, що група вимагає CAPTCHA? Публікації акаунта в групі буде заборонено до повторної перевірки.')) return
    return perform(async () => {
      if (action === 'check') {
        const outcome = await request(target, json('POST', { confirm: true }))
        return `Статус оновлено: ${membershipStates[outcome.membership] ?? outcome.membership}.`
      }
      await request(target, { method: 'POST' })
      return action === 'captcha' ? 'Позначено: потрібно пройти CAPTCHA вручну.' : 'Вступ скасовано.'
    })
  }
  const item = (key, label, onClick) => <ActionButton key={key} type="button" role="menuitem" disabled={busy || running}
    onClick={event => { event.currentTarget.closest('details').open = false; onClick() }}>{label}</ActionButton>
  const actions = group => row => <RowMenu label={`Дії: ${row.account ?? row.account_id} у ${group.title ?? group.chat_id}`} items={[
    ['captcha_required', 'join_pending', 'joined', 'member', 'not_member'].includes(row.membership) &&
      item('check', 'Оновити статус', () => membershipAction(group, row, 'check')),
    ['member', 'joined'].includes(row.membership) && !row.checking &&
      item('captcha', 'Потрібна CAPTCHA', () => membershipAction(group, row, 'captcha')),
    ['join_queued', 'join_failed'].includes(row.membership) &&
      item('cancel', 'Скасувати вступ', () => membershipAction(group, row, 'cancel')),
  ]} />
  const toggle = (id, checked) => setSelected(current => checked ? [...new Set([...current, id])] : current.filter(value => value !== id))
  return <div className="space-y-3">
    <div className="mailing-import">
      <textarea className={input} rows={3} value={text} onChange={e => setText(e.target.value)} aria-label="Посилання на групи для імпорту в кампанію"
        placeholder={'@group_username або https://t.me/group_username\nпо одному в рядку'} />
      <ActionButton type="button" className={button} disabled={busy} onClick={importLinks}>Додати до кампанії</ActionButton>
    </div>
    <div className="mailing-prep-actions">
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy || running || !profile.account_ids?.length} onClick={sync}>
        <RefreshCw aria-hidden="true" className="mailing-inline-icon" />Синхронізувати членство акаунтів</ActionButton>
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy || running || !groups.length} onClick={() => startRefresh(true)}>
        <ListChecks aria-hidden="true" className="mailing-inline-icon" />Оновити статуси всіх груп</ActionButton>
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy || running || !chosen.length} onClick={() => startRefresh(false)}>
        <RefreshCw aria-hidden="true" className="mailing-inline-icon" />Оновити статуси вибраних груп ({chosen.length})</ActionButton>
      {pending.length > 0 && <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy || running} onClick={resolve}>
        <Search aria-hidden="true" className="mailing-inline-icon" />Знайти нові групи в Telegram ({pending.length})</ActionButton>}
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy || running || !joinPlan.length} onClick={join}>
        <UserPlus aria-hidden="true" className="mailing-inline-icon" />Вступити до вибраних ({joinPlan.length})</ActionButton>
    </div>
    <RefreshProgress job={job} busy={busy} onStop={stopRefresh} />
    <Feedback result={result} /><Feedback result={refresh} />
    {view && !view.automation && <p className="mailing-state">Спільну автоматизацію вимкнено: вступи й перевірки нових учасників очікують її ввімкнення. Оновлення статусів працює без неї, бо лише читає групи.</p>}
    <PreparationMetrics summary={view?.summary} />
    {view?.accounts?.some(item => item.issue || item.join_blocked) && <ul className="text-sm">
      {view.accounts.filter(item => item.issue || item.join_blocked).map(item => <li key={item.account_id} className="mailing-bad">
        {item.name}: {reason(item.issue) ?? ''}{item.join_blocked ? ` · вступ обмежено (${reason(item.join_blocked)}) до ${dateLabel(item.join_until)}` : ''}</li>)}
    </ul>}
    <div className="mailing-prep-filters">
      <Field label="Статус підготовки"><select className={input} value={filters.status} onChange={e => filter('status', e.target.value)}>
        <option value="">Усі статуси</option>
        {Object.entries(preparationStates).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></Field>
      <Field label="Акаунт"><select className={input} value={filters.account} onChange={e => filter('account', e.target.value)}>
        <option value="">Усі акаунти</option>
        {(view?.accounts ?? []).map(item => <option key={item.account_id} value={item.account_id}>{names[item.account_id]}</option>)}
      </select></Field>
      <Field label="Членство"><select className={input} value={filters.membership} onChange={e => filter('membership', e.target.value)}>
        <option value="">Будь-яке</option>
        {Object.entries(membershipStates).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></Field>
      <Field label="Права публікації"><select className={input} value={filters.posting} onChange={e => filter('posting', e.target.value)}>
        <option value="">Будь-які</option><option value="allowed">Публікації дозволені</option>
        <option value="forbidden">Публікації заборонені</option><option value="unknown">Невідомо (немає членства)</option>
      </select></Field>
      <Field label="Ручне втручання"><select className={input} value={filters.manual} onChange={e => filter('manual', e.target.value)}>
        <option value="">Усі групи</option><option value="yes">Потрібне</option><option value="no">Не потрібне</option>
      </select></Field>
      {filtered && <ActionButton type="button" className="mailing-text-action" onClick={() => setFilters(emptyFilters)}>Скинути фільтри</ActionButton>}
    </div>
    <div className="mailing-prep-selection">
      <span>Вибрано груп {chosen.length} / {groups.length}{filtered ? ` · за фільтром ${visible.length}` : ''}</span>
      <ActionButton type="button" className="mailing-text-action" aria-label="Вибрати всі групи підготовки" disabled={!groups.length}
        onClick={() => setSelected(groups.map(group => group.chat_id))}>Вибрати всі</ActionButton>
      <ActionButton type="button" className="mailing-text-action" aria-label="Вибрати всі групи підготовки за фільтром" disabled={!visible.length}
        onClick={() => setSelected(current => [...new Set([...current, ...visible.map(group => group.chat_id)])])}>Вибрати всі за фільтром</ActionButton>
      <ActionButton type="button" className="mailing-text-action" aria-label="Зняти вибір груп підготовки" disabled={!chosen.length}
        onClick={() => setSelected([])}>Зняти весь вибір</ActionButton>
    </div>
    <div className="mailing-prep-scroll">
      <table className="mailing-stats-table mailing-prep-table">
        <thead><tr><th><span className="sr-only">Вибір</span></th><th>Група</th><th>Статус</th><th>Членство акаунтів</th><th>Акаунт для вступу</th></tr></thead>
        <tbody>{visible.map(group => <tr key={group.chat_id} aria-selected={chosen.includes(group.chat_id)}>
          <td><input type="checkbox" aria-label={`Вибрати ${group.title ?? group.chat_id}`}
            checked={chosen.includes(group.chat_id)} onChange={e => toggle(group.chat_id, e.target.checked)} /></td>
          <td className="mailing-prep-group"><strong title={group.title ?? String(group.chat_id)}>{group.title ?? group.chat_id}</strong>
            {group.link ? <a className="mailing-link" href={group.link} target="_blank" rel="noreferrer">{group.link}</a>
              : <small className="block text-gray-400">{group.chat_id}</small>}</td>
          <td><span className={`mailing-badge mailing-prep-${group.status}`}>{preparationStates[group.status] ?? group.status}</span>
            {group.reason && <small className="block text-gray-400">{reason(group.reason)}</small>}
            {needsOperator(group, group.accounts) && <small className="block text-amber-300">Потрібна дія оператора</small>}</td>
          <td><MembershipList group={group} actions={actions(group)} /></td>
          <td>{group.join_account_id ? names[group.join_account_id] : group.join_reason ? <small className="text-gray-400">{reason(group.join_reason)}</small> : '—'}</td>
        </tr>)}</tbody>
      </table>
      {view && !visible.length && <p className="py-3 text-sm text-gray-400">Груп за цими фільтрами немає.</p>}
    </div>
    {view?.references?.length > 0 && <details className="mailing-subpanel">
      <summary>Імпортовані посилання поза каталогом ({view.references.length})</summary>
      <ul className="text-sm">{view.references.map(item => <li key={item.reference}>{item.reference} — {referenceStates[item.status] ?? item.status}
        {item.reason && item.reason !== item.status ? ` · ${reason(item.reason)}` : ''}</li>)}</ul>
    </details>}
    <p className="mailing-state">Групи без членства, погодження або потрібних дозволів залишаються в резерві й не блокують кампанію.
      Вступ виконується лише до погоджених груп і лише після вашого підтвердження. Групи, до яких ви вже вступили вручну, повторного вступу не потребують: синхронізуйте членство.
      «Оновити статуси» лише читає групи, де акаунт уже є учасником або має заявку чи вступ через GramGPT; погодження груп не змінюються.
      CAPTCHA та інші перевірки проходьте вручну в Telegram, потім виберіть «Оновити статус» у меню дій акаунта.</p>
  </div>
}
