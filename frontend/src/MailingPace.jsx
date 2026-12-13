import { why } from './uiState'
import ActionButton from './ActionButton'
import { useState } from 'react'
import { button, grid, input } from './mailingData'
import { Check, Field, Hours } from './MailingControls'
import { connectionLabel, matchAccount, technicalLabels, technicalState } from './accountStates'
import { MAX_INTERVAL, emptyPace, formatDuration, hoursSummary, intervalSeconds, paceFields } from './mailingPaceUtils'

const modes = [['all', 'Для всіх акаунтів'], ['selected', 'Для вибраних акаунтів'], ['single', 'Індивідуально']]
const modeKey = 'gramgpt-mailing-pace-mode'
const pageSize = 25

export function Duration({ label, value, onChange, min = 0 }) {
  const total = Number(value) || 0
  const parts = [Math.floor(total / 3600), Math.floor(total % 3600 / 60), total % 60]
  function set(index, raw) {
    const next = [...parts]
    next[index] = Math.max(0, Math.floor(Number(raw) || 0))
    // Backend зберігає секунди; хвилини понад 59 автоматично переходять у години.
    onChange(Math.min(MAX_INTERVAL, next[0] * 3600 + next[1] * 60 + next[2]))
  }
  return <fieldset className="mailing-duration">
    <legend className="text-sm text-gray-300">{label}</legend>
    {['Години', 'Хвилини', 'Секунди'].map((unit, index) => <label key={unit} className="mailing-duration-part">
      <span>{unit}</span>
      <input className={input} type="number" min="0" max={index ? undefined : 168} inputMode="numeric"
        aria-label={`${label}: ${unit.toLocaleLowerCase('uk')}`} value={parts[index]}
        onChange={event => set(index, event.target.value)} />
    </label>)}
    {total < min && <p className="mailing-duration-note text-xs text-amber-300">Мінімум — {formatDuration(min)}.</p>}
  </fieldset>
}

function LimitField({ label, value, inherited, onChange }) {
  return <Field label={label}><input className={input} type="number" min="1" max="100"
    placeholder={`Як у кампанії${inherited == null ? '' : ` (${inherited})`}`} value={value ?? ''}
    onChange={event => onChange(event.target.value === '' ? null : Math.min(100, Math.max(1, Number(event.target.value) || 1)))} /></Field>
}

function PaceEditor({ value, campaign, onChange }) {
  const set = (field, next) => onChange({ ...value, [field]: next })
  return <div className="space-y-3">
    <Check label="Власний інтервал між групами" checked={value.interval_seconds != null}
      onChange={on => set('interval_seconds', on ? campaign.interval_seconds : null)} />
    {value.interval_seconds != null
      ? <Duration label="Власний інтервал акаунта" value={value.interval_seconds} onChange={next => set('interval_seconds', next)} />
      : <p className="text-sm text-gray-400">Інтервал як у кампанії: {formatDuration(campaign.interval_seconds)}.</p>}
    <Hours title="Робочий графік акаунта" value={value.hours} onChange={next => set('hours', next)} quick
      label="Власний робочий графік" />
    {value.hours == null && <p className="text-sm text-gray-400">Графік як у кампанії: {hoursSummary(campaign.hours)}.</p>}
    <div className={grid}>
      <LimitField label="Власний максимум груп" value={value.max_groups} inherited={campaign.max_groups}
        onChange={next => set('max_groups', next)} />
      <LimitField label="Власний добовий ліміт публікацій" value={value.daily_posts} inherited={campaign.daily_posts}
        onChange={next => set('daily_posts', next)} />
    </div>
    <p className="text-xs text-gray-400">Власні значення замінюють лише налаштування кампанії. Правила груп, графік акаунта
      в координаторі, квоти груп, SpamBlock, FloodWait і Slow Mode діють як і раніше.</p>
  </div>
}

export default function MailingPace({ form, edit, accounts, campaignFields }) {
  const [mode, setModeState] = useState(() => {
    try { return modes.some(([key]) => key === localStorage.getItem(modeKey)) ? localStorage.getItem(modeKey) : 'all' } catch { return 'all' }
  })
  const [query, setQuery] = useState('')
  const [page, setPage] = useState(0)
  const [checked, setChecked] = useState([])
  const [editing, setEditing] = useState(null)
  const [draft, setDraft] = useState(emptyPace)
  const [copySource, setCopySource] = useState('')
  const ids = form.account_ids
  const pace = form.account_pace ?? {}
  const byId = new Map(accounts.map(account => [account.id, account]))
  const campaign = {
    interval_seconds: intervalSeconds(form, 'account_min_interval'), hours: form.hours,
    max_groups: form.max_groups_per_account === '' ? null : form.max_groups_per_account ?? null,
    daily_posts: form.daily_posts_per_account === '' ? null : form.daily_posts_per_account ?? null,
  }
  const own = id => pace[id] ?? pace[String(id)]
  const custom = ids.filter(id => own(id))
  const filtered = ids.filter(id => !query.trim() || (byId.get(id) ? matchAccount(byId.get(id), query) : String(id).includes(query.trim())))
  const pages = Math.max(1, Math.ceil(filtered.length / pageSize))
  const pageIndex = Math.min(page, pages - 1)
  const visible = filtered.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize)
  const marked = new Set(checked.filter(id => ids.includes(id)))
  const name = id => byId.get(id)?.name ?? `Акаунт ${id}`

  function setMode(next) {
    setModeState(next)
    try { localStorage.setItem(modeKey, next) } catch { /* Режим лише зручність інтерфейсу. */ }
  }
  function store(updates) {
    const next = { ...pace }
    for (const [id, value] of updates) {
      delete next[String(id)]
      delete next[id]
      if (value && paceFields.some(field => value[field] != null)) next[id] = { ...emptyPace, ...value }
    }
    edit('account_pace', next)
  }
  function effective(id) {
    const value = own(id) ?? {}
    return Object.fromEntries(paceFields.map(field => [field, value[field] ?? campaign[field]]))
  }
  function openEditor(id) {
    setEditing(id)
    setMode('single')
  }

  const table = <div className="mailing-pace-scroll">
    <table className="mailing-stats-table mailing-pace-table">
      <thead><tr>
        {mode === 'selected' && <th><span className="sr-only">Вибір</span></th>}
        <th>Акаунт</th><th>Технічний статус</th><th>Налаштування</th><th>Робочий графік</th><th>Інтервал</th>
        <th>Груп</th><th>Добовий ліміт</th><th>Дії</th>
      </tr></thead>
      <tbody>{visible.map(id => {
        const account = byId.get(id)
        const values = effective(id)
        const mine = own(id) ?? {}
        const mark = field => mine[field] != null ? 'mailing-pace-own' : undefined
        return <tr key={id} aria-selected={editing === id || undefined}>
          {mode === 'selected' && <td><input type="checkbox" className="accent-[#a3ff12]" aria-label={`Вибрати ${name(id)}`}
            checked={marked.has(id)} onChange={event => setChecked(current => event.target.checked
              ? [...new Set([...current, id])] : current.filter(item => item !== id))} /></td>}
          <td><strong>{name(id)}</strong></td>
          <td>{account ? `${connectionLabel(account)} · ${technicalLabels[technicalState(account)] ?? technicalLabels.unknown}${account.enabled === false ? ' · вимкнено' : ''}` : '—'}</td>
          <td>{own(id) ? <span className="mailing-pace-own">Індивідуальні</span> : 'Загальні'}</td>
          <td className={mark('hours')}>{hoursSummary(values.hours)}</td>
          <td className={mark('interval_seconds')}>{formatDuration(values.interval_seconds)}</td>
          <td className={mark('max_groups')}>{values.max_groups ?? '—'}</td>
          <td className={mark('daily_posts')}>{values.daily_posts ?? '—'}</td>
          <td><div className="flex gap-1">
            <ActionButton type="button" className={button} aria-label={`Редагувати темп ${name(id)}`} onClick={() => openEditor(id)}>Редагувати</ActionButton>
            <ActionButton type="button" className={button} aria-label={`Повернути ${name(id)} до загальних налаштувань`}
              disabled={!own(id)} onClick={() => store([[id, null]])}>До загальних</ActionButton>
          </div></td>
        </tr>
      })}</tbody>
    </table>
    {!visible.length && <p className="text-sm text-gray-400">{ids.length ? 'За пошуком акаунтів не знайдено.' : 'Спершу виберіть акаунти кампанії.'}</p>}
    {pages > 1 && <div className="flex items-center gap-3 text-sm text-gray-400">
      <ActionButton type="button" className={button} aria-label="Попередня сторінка акаунтів" disabled={!pageIndex}
        onClick={() => setPage(pageIndex - 1)}>Попередня</ActionButton>
      <span>Сторінка {pageIndex + 1} з {pages}</span>
      <ActionButton type="button" className={button} aria-label="Наступна сторінка акаунтів" disabled={pageIndex >= pages - 1}
        onClick={() => setPage(pageIndex + 1)}>Наступна</ActionButton>
    </div>}
  </div>

  return <div className="space-y-3">
    <div className="mailing-segments" role="group" aria-label="Режим налаштування темпу">
      {modes.map(([key, label]) => <ActionButton key={key} type="button" className={button} aria-pressed={mode === key}
        onClick={() => setMode(key)}>{label}</ActionButton>)}
    </div>
    <p className="text-sm text-gray-400">Індивідуальні налаштування мають {custom.length} з {ids.length} акаунтів. Інші використовують загальні налаштування кампанії.</p>

    {mode === 'all' && <>
      {campaignFields}
      <ActionButton type="button" className={button} disabled={!custom.length} disabledReason={why([[!custom.length, 'Недоступно: жоден акаунт не має власних налаштувань.']])} onClick={() => {
        if (window.confirm(`Повернути всі акаунти (${custom.length}) до загальних налаштувань кампанії?`)) edit('account_pace', {})
      }}>Повернути всі акаунти до загальних</ActionButton>
    </>}

    {mode !== 'all' && <>
      <div className="flex flex-wrap items-end gap-2">
        <Field label="Пошук акаунта"><input className={input} maxLength={120} value={query}
          onChange={event => { setQuery(event.target.value); setPage(0) }} /></Field>
        {mode === 'selected' && <>
          <ActionButton type="button" className={button} disabled={!filtered.length} aria-label="Вибрати всі акаунти"
            onClick={() => setChecked(current => [...new Set([...current, ...filtered])])}>Вибрати всі</ActionButton>
          <ActionButton type="button" className={button} disabled={!marked.size} aria-label="Зняти вибір акаунтів"
            onClick={() => setChecked([])}>Зняти весь вибір</ActionButton>
          <span className="text-sm text-gray-300" aria-live="polite">Вибрано акаунтів {marked.size}</span>
        </>}
      </div>
      {table}
    </>}

    {mode === 'selected' && <details className="mailing-subpanel" open={marked.size > 0 || undefined}>
      <summary>Налаштування для вибраних акаунтів</summary>
      <PaceEditor value={draft} campaign={campaign} onChange={setDraft} />
      <div className="flex flex-wrap gap-2">
        <ActionButton type="button" className={button} disabled={!marked.size}
          onClick={() => store([...marked].map(id => [id, draft]))}>Застосувати до вибраних ({marked.size})</ActionButton>
        <ActionButton type="button" className={button} disabled={![...marked].some(id => own(id))}
          onClick={() => store([...marked].map(id => [id, null]))}>Повернути вибрані до загальних</ActionButton>
      </div>
      <div className="flex flex-wrap items-end gap-2">
        <Field label="Скопіювати налаштування акаунта"><select className={input} value={copySource}
          onChange={event => setCopySource(event.target.value)}>
          <option value="">Виберіть акаунт</option>
          {ids.map(id => <option key={id} value={id}>{name(id)}{own(id) ? ' · індивідуальні' : ' · загальні'}</option>)}
        </select></Field>
        <ActionButton type="button" className={button} disabled={!copySource || !marked.size} onClick={() => {
          const source = Number(copySource)
          store([...marked].filter(id => id !== source).map(id => [id, own(source) ?? null]))
        }}>Копіювати до вибраних</ActionButton>
      </div>
    </details>}

    {mode === 'single' && <>
      <Field label="Акаунт для налаштування"><select className={input} value={editing ?? ''}
        onChange={event => setEditing(event.target.value ? Number(event.target.value) : null)}>
        <option value="">Виберіть акаунт</option>
        {ids.map(id => <option key={id} value={id}>{name(id)}</option>)}
      </select></Field>
      {editing != null && ids.includes(editing) && <section className="mailing-subpanel" aria-label={`Темп акаунта ${name(editing)}`}>
        <p className="text-sm text-gray-300"><strong>{name(editing)}</strong> · {own(editing) ? 'індивідуальні налаштування' : 'загальні налаштування кампанії'}</p>
        <PaceEditor value={{ ...emptyPace, ...own(editing) }} campaign={campaign} onChange={value => store([[editing, value]])} />
        <ActionButton type="button" className={button} disabled={!own(editing)}
          onClick={() => store([[editing, null]])}>Повернути до загальних налаштувань</ActionButton>
      </section>}
    </>}
  </div>
}
