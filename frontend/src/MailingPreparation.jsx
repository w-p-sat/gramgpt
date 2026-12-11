import ActionButton from './ActionButton'
import { useState } from 'react'
import { RefreshCw, Search, UserPlus } from 'lucide-react'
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
    <span>{row.account ?? `#${row.account_id}`}:</span>
    <span className={`mailing-prep-${row.membership}`}>{membershipStates[row.membership] ?? row.membership}</span>
    {row.posting && <small className={row.posting === 'allowed' ? 'mailing-ok' : 'mailing-bad'}>
      {row.posting === 'allowed' ? 'публікації дозволені' : 'публікації заборонені'}</small>}
    {row.checking && <small className="text-gray-400">перевірка після {dateLabel(row.verify_after)}</small>}
    {row.reason && <small className="text-gray-400">{reason(row.reason)}</small>}
    {row.account_issue && <small className="mailing-bad">{reason(row.account_issue)}</small>}
    {row.retry_at && <small className="text-gray-400">до {dateLabel(row.retry_at)}</small>}
    {actions?.(row)}
  </li>)}</ul>
}

export default function MailingPreparation({ profile, dirty, request, perform, busy, revision, onProfile }) {
  const [text, setText] = useState('')
  const [status, setStatus] = useState('')
  const [selected, setSelected] = useState([])
  const path = profile ? `${root}/profiles/${profile.id}/preparation` : null
  const result = useData(request, path, revision, 15000)
  if (!profile) return <p className="mailing-state">Збережіть кампанію, щоб імпортувати посилання на групи або синхронізувати членство. Для чернетки достатньо назви. Для синхронізації виберіть акаунти й збережіть їх у чернетці.</p>
  const view = result.data
  const groups = view?.groups ?? []
  const visible = status ? groups.filter(group => group.status === status) : groups
  const joinable = groups.filter(group => group.joinable)
  const chosen = selected.filter(id => joinable.some(group => group.chat_id === id))
  const names = Object.fromEntries((view?.accounts ?? []).map(item => [item.account_id, item.name ?? `#${item.account_id}`]))
  const pending = (view?.references ?? []).filter(item => item.status === 'pending' || item.status === 'rate_limited')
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
  function join() {
    const plan = joinable.filter(group => chosen.includes(group.chat_id))
    const byAccount = Object.entries(plan.reduce((total, group) => ({ ...total, [group.join_account_id]: (total[group.join_account_id] ?? 0) + 1 }), {}))
      .map(([account, count]) => `${names[account] ?? account}: ${count}`).join(', ')
    const limits = view.limits
    if (!window.confirm(`Вступити до ${plan.length} погоджених груп? Розподіл: ${byAccount}.\n\nВступи виконуються по одному з паузою ${Math.round(limits.join_interval_seconds / 60)} хв на акаунт, не більше ${limits.join_daily_limit} на добу. Після вступу публікації заборонені до перевірки нового учасника. CAPTCHA проходите вручну. Під час обмежень Telegram вступ призупиняється й не передається іншим акаунтам.`)) return
    return perform(async () => {
      const outcome = await request(`${path}/join`, json('POST', { confirm: true, chat_ids: plan.map(group => group.chat_id) }))
      setSelected([])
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
  const actions = group => row => <>
    {['captcha_required', 'join_pending', 'joined', 'member', 'not_member'].includes(row.membership) &&
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} onClick={() => membershipAction(group, row, 'check')}>
        <RefreshCw aria-hidden="true" className="mailing-inline-icon" />Оновити статус</ActionButton>}
    {['member', 'joined'].includes(row.membership) && !row.checking &&
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} onClick={() => membershipAction(group, row, 'captcha')}>Потрібна CAPTCHA</ActionButton>}
    {['join_queued', 'join_failed'].includes(row.membership) &&
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} onClick={() => membershipAction(group, row, 'cancel')}>Скасувати вступ</ActionButton>}
  </>
  return <div className="space-y-3">
    <div className="mailing-import">
      <textarea className={input} rows={3} value={text} onChange={e => setText(e.target.value)} aria-label="Посилання на групи для імпорту в кампанію"
        placeholder={'@group_username або https://t.me/group_username\nпо одному в рядку'} />
      <ActionButton type="button" className={button} disabled={busy} onClick={importLinks}>Додати до кампанії</ActionButton>
    </div>
    <div className="mailing-prep-actions">
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy || !profile.account_ids?.length} onClick={sync}>
        <RefreshCw aria-hidden="true" className="mailing-inline-icon" />Синхронізувати членство акаунтів</ActionButton>
      {pending.length > 0 && <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} onClick={resolve}>
        <Search aria-hidden="true" className="mailing-inline-icon" />Знайти нові групи в Telegram ({pending.length})</ActionButton>}
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy || !chosen.length} onClick={join}>
        <UserPlus aria-hidden="true" className="mailing-inline-icon" />Вступити до вибраних ({chosen.length})</ActionButton>
      {joinable.length > 0 && <button type="button" className="mailing-text-action" onClick={() => setSelected(joinable.map(group => group.chat_id))}>
        Вибрати всі доступні для вступу ({joinable.length})</button>}
    </div>
    <Feedback result={result} />
    {view && !view.automation && <p className="mailing-state">Спільну автоматизацію вимкнено: вступи й перевірки нових учасників очікують її ввімкнення.</p>}
    <PreparationMetrics summary={view?.summary} />
    {view?.accounts?.some(item => item.issue || item.join_blocked) && <ul className="text-sm">
      {view.accounts.filter(item => item.issue || item.join_blocked).map(item => <li key={item.account_id} className="mailing-bad">
        {item.name}: {reason(item.issue) ?? ''}{item.join_blocked ? ` · вступ обмежено (${reason(item.join_blocked)}) до ${dateLabel(item.join_until)}` : ''}</li>)}
    </ul>}
    <Field label="Статус підготовки"><select className={input} value={status} onChange={e => setStatus(e.target.value)}>
      <option value="">Усі статуси</option>
      {Object.entries(preparationStates).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
    </select></Field>
    <div className="overflow-x-auto">
      <table className="mailing-stats-table">
        <thead><tr><th>Вступ</th><th>Група</th><th>Статус</th><th>Членство акаунтів</th><th>Акаунт для вступу</th></tr></thead>
        <tbody>{visible.map(group => <tr key={group.chat_id}>
          <td>{group.joinable && <input type="checkbox" aria-label={`Вступити до ${group.title ?? group.chat_id}`}
            checked={chosen.includes(group.chat_id)} onChange={e => setSelected(current => e.target.checked
              ? [...new Set([...current, group.chat_id])] : current.filter(id => id !== group.chat_id))} />}</td>
          <td><strong>{group.title ?? group.chat_id}</strong>
            {group.link ? <a className="mailing-link" href={group.link} target="_blank" rel="noreferrer">{group.link}</a>
              : <small className="block text-gray-400">{group.chat_id}</small>}</td>
          <td className={`mailing-prep-${group.status}`}>{preparationStates[group.status] ?? group.status}
            {group.reason && <small className="block text-gray-400">{reason(group.reason)}</small>}
            {manual.includes(group.status) && <small className="block text-amber-300">Потрібна дія оператора</small>}</td>
          <td><MembershipList group={group} actions={actions(group)} /></td>
          <td>{group.join_account_id ? names[group.join_account_id] : group.join_reason ? <small className="text-gray-400">{reason(group.join_reason)}</small> : '—'}</td>
        </tr>)}</tbody>
      </table>
      {view && !visible.length && <p className="py-3 text-sm text-gray-400">Груп за цим статусом немає.</p>}
    </div>
    {view?.references?.length > 0 && <details className="mailing-subpanel">
      <summary>Імпортовані посилання поза каталогом ({view.references.length})</summary>
      <ul className="text-sm">{view.references.map(item => <li key={item.reference}>{item.reference} — {referenceStates[item.status] ?? item.status}
        {item.reason && item.reason !== item.status ? ` · ${reason(item.reason)}` : ''}</li>)}</ul>
    </details>}
    <p className="mailing-state">Групи без членства, погодження або потрібних дозволів залишаються в резерві й не блокують кампанію.
      Вступ виконується лише до погоджених груп і лише після вашого підтвердження. Групи, до яких ви вже вступили вручну, повторного вступу не потребують: синхронізуйте членство.
      CAPTCHA та інші перевірки проходьте вручну в Telegram, потім натисніть «Оновити статус».</p>
  </div>
}
