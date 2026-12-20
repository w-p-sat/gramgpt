import { useEffect, useMemo, useRef, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { Badge, Card, Check, Empty, Field, Spinner, Stat, Switch } from './OpsUi'
import { ClockInput, HmsInput, Modal, ProfileSync } from './PrimingUi'
import {
  MAX_RECIPIENTS, PRIMING_CONTRACT, RECIPIENT_ERRORS, STALE_SERVER, WEEKDAYS, availabilityText, gapSeconds, gapValid, humanDuration,
  initials, launchConfig, normalizeUsername, parseRecipients, removeDuplicates, restrictionText, smartTime, staleServer, zoneChoices,
} from './primingData'
import { requestKey } from './operationsData'

const MAX_TEXT = 20000
const PLACEHOLDER = '@username_one\n@username_two\n@username_three'

// ---------------------------------------------------------------- відправники

function AccountPicker({ request, selected, onSave, onClose, onSynced }) {
  const [rows, setRows] = useState(null)
  const [error, setError] = useState('')
  const [picked, setPicked] = useState(() => new Set(selected))
  const [query, setQuery] = useState('')
  const [onlyAvailable, setOnlyAvailable] = useState(true)
  const [count, setCount] = useState('10')
  const [folder, setFolder] = useState('')
  const [version, setVersion] = useState(0)
  useEffect(() => {
    request('priming/batch/accounts').then(setRows).catch(failure => setError(failure.message))
  }, [request, version])
  const folders = useMemo(() => [...new Map((rows ?? []).filter(row => row.folder_id)
    .map(row => [row.folder_id, row.folder])).entries()], [rows])
  const needle = query.trim().toLowerCase()
  // Недоступні акаунти (антиспам, FloodWait, не підключені) не вибираються.
  const selectable = row => row.eligible
  const noUsername = (rows ?? []).filter(row => row.connected && row.enabled && !row.username).length
  const visible = (rows ?? []).filter(row => (!onlyAvailable || row.eligible)
    && (!needle || `${row.name} ${row.username ?? ''} ${row.id}`.toLowerCase().includes(needle)))
  const toggle = (id, on) => setPicked(previous => {
    const next = new Set(previous)
    if (on) next.add(id); else next.delete(id)
    return next
  })
  const select = async body => {
    try {
      const result = await request('priming/batch/accounts/select', 'POST', { query, only_available: onlyAvailable, ...body })
      setPicked(new Set(result.ids))
      return null
    } catch (failure) { return failedAction(failure) }
  }
  const allVisible = visible.some(selectable) && visible.filter(selectable).every(row => picked.has(row.id))
  const footer = <>
    <span className="ops-help">Вибрано: <strong>{picked.size}</strong> · потрібні підключені акаунти без обмежень</span>
    <div className="ops-row">
      <button type="button" className="ops-btn ops-btn-ghost" onClick={onClose}>Скасувати</button>
      <button type="button" className="ops-btn ops-btn-primary" onClick={() => {
        onSave((rows ?? []).filter(row => picked.has(row.id)).map(row => row.id))
      }}>Зберегти вибір ({picked.size})</button>
    </div>
  </>
  return <Modal title="Вибрати акаунти-відправники" onClose={onClose} footer={footer}>
    {error && <div className="ops-alert" data-tone="danger">{error}</div>}
    <div className="pr-filters">
      <Field label="Пошук"><input aria-label="Пошук" className="ops-input" type="search" placeholder="Назва, ID або username" value={query}
        onChange={event => setQuery(event.target.value)} /></Field>
      <Field label="Вибрати перші N">
        <div className="ops-row" style={{ flexWrap: 'nowrap' }}>
          <input className="ops-input" inputMode="numeric" aria-label="Кількість акаунтів" style={{ width: 80 }} value={count}
            onChange={event => setCount(event.target.value.replace(/\D/g, '').slice(0, 3))} />
          <ActionButton type="button" className="ops-btn" disabled={!Number(count)} disabledReason="Вкажіть кількість."
            onClick={() => select({ mode: 'first', count: Number(count), only_available: true })}>Вибрати перші {Number(count) || 'N'}</ActionButton>
        </div>
      </Field>
      <Field label="Вибрати за папкою">
        <div className="ops-row" style={{ flexWrap: 'nowrap' }}>
          <select className="ops-select" aria-label="Папка" value={folder} onChange={event => setFolder(event.target.value)}>
            <option value="">Папка…</option>
            {folders.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select>
          <ActionButton type="button" className="ops-btn" disabled={!folder} disabledReason="Виберіть папку."
            onClick={() => select({ mode: 'folder', folder_id: Number(folder) })}>Вибрати</ActionButton>
        </div>
      </Field>
    </div>
    <div className="ops-row ops-row-between">
      <div className="ops-row">
        <button type="button" className="ops-btn ops-btn-small" disabled={!visible.length}
          onClick={() => setPicked(previous => new Set([...previous, ...visible.filter(selectable).map(row => row.id)]))}>Вибрати всі ({visible.filter(selectable).length})</button>
        <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" disabled={!picked.size} onClick={() => setPicked(new Set())}>Зняти вибір</button>
      </div>
      <div style={{ minWidth: 220 }}><Switch label="Лише доступні" checked={onlyAvailable} onChange={setOnlyAvailable} /></div>
    </div>
    {noUsername > 0 && <div className="pr-note">
      <span className="ops-help">Без username: {noUsername}. Акаунти без публічного username теж можна вибрати — вони показані за назвою та ID.</span>
      <ProfileSync request={request} small onDone={() => { setVersion(value => value + 1); onSynced?.() }} />
    </div>}
    {rows === null && !error ? <Spinner /> : <div className="ops-table-wrap pr-picker-table">
      <table className="ops-table" aria-label="Акаунти">
        <thead><tr>
          <th><Check label="" aria-label="Вибрати всі видимі" checked={allVisible} indeterminate={!allVisible && visible.some(row => picked.has(row.id))}
            onChange={on => setPicked(previous => {
              const next = new Set(previous)
              visible.forEach(row => { if (on && selectable(row)) next.add(row.id); else if (!on) next.delete(row.id) })
              return next
            })} /></th>
          <th>Акаунт</th><th className="ops-num">ID</th><th>Username</th><th>Папка</th><th>Підключення</th>
          <th className="ops-num">Завантаження</th><th>Доступність</th><th>Обмеження</th>
        </tr></thead>
        <tbody>
          {visible.map(row => <tr key={row.id} data-off={!row.eligible || undefined} data-selected={picked.has(row.id) || undefined}>
            <td><Check label="" aria-label={`Вибрати ${row.name}`} checked={picked.has(row.id)} onChange={on => toggle(row.id, on)}
              disabled={!selectable(row) && !picked.has(row.id)}
              title={selectable(row) ? undefined : 'Недоступний: акаунт обмежений або не підключений.'} /></td>
            <td><span className="ops-row" style={{ flexWrap: 'nowrap' }}><span className="pr-avatar" data-off={!row.eligible}>{initials(row.name)}</span>
              <span className="ops-clip">{row.name}</span></span></td>
            <td className="ops-num">{row.id}</td>
            <td>{row.username ? `@${row.username}` : <span className="ops-help">—</span>}</td>
            <td>{row.folder ?? '—'}</td>
            <td>{row.connected && row.enabled ? <Badge tone="ok">Підключений</Badge> : <Badge tone="danger">{row.enabled ? 'Не підключений' : 'Вимкнений'}</Badge>}</td>
            <td className="ops-num">{row.workload}</td>
            <td>{availabilityText[row.availability] ?? row.availability}</td>
            <td>{row.restriction ? <Badge tone="danger">{restrictionText[row.restriction] ?? row.restriction}</Badge> : '—'}</td>
          </tr>)}
        </tbody>
      </table>
      {!visible.length && <Empty title="Акаунтів не знайдено">Змініть пошук або вимкніть «Лише доступні».</Empty>}
    </div>}
  </Modal>
}

function SenderCard({ request, config, update, names, onSynced }) {
  const [open, setOpen] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const ids = config.sender_ids
  const shown = expanded ? ids : ids.slice(0, 8)
  return <Card title="Акаунти-відправники" subtitle="Кожен отримувач призначається рівно одному відправнику (по колу)."
    actions={<button type="button" className="ops-btn ops-btn-primary" onClick={() => setOpen(true)}>Вибрати акаунти</button>}>
    {ids.length ? <div className="pr-chips" aria-label="Вибрані відправники">
      {shown.map((id, index) => <span key={id} className="pr-chip" title={names[id] ?? `#${id}`}>
        <span className="pr-avatar">{String(index + 1).padStart(2, '0')}</span><span>{names[id] ?? `Акаунт #${id}`}</span></span>)}
      {ids.length > 8 && <button type="button" className="pr-chip pr-chip-more" onClick={() => setExpanded(!expanded)}>
        {expanded ? 'Згорнути' : `+ ще ${ids.length - 8}`}</button>}
    </div> : <Empty title="Відправників не вибрано">Натисніть «Вибрати акаунти».</Empty>}
    {ids.length > 0 && <div className="ops-row ops-row-between">
      <span className="ops-help">Вибрано акаунтів: <strong>{ids.length}</strong></span>
      <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" onClick={() => update({ sender_ids: [] })}>Очистити вибір</button>
    </div>}
    {open && <AccountPicker request={request} selected={ids} onClose={() => setOpen(false)} onSynced={onSynced}
      onSave={next => { update({ sender_ids: next }); setOpen(false) }} />}
  </Card>
}

// ---------------------------------------------------------------- отримувачі

const CONSENT_RESULTS = { verified: 'підтверджено', username_mismatch: 'username не збігається', expired: 'посилання прострочене' }

/** Пакетні посилання згоди: отримувач один раз підтверджує у боті, згода зберігається для наступних запусків. */
function ConsentLinks({ request, names, onChecked }) {
  const [result, setResult] = useState(null)
  const [status, setStatus] = useState('')
  const text = (result?.links ?? []).map(row => `@${row.username} — ${row.link}`).join('\n')
  return <>
    <ActionButton type="button" className="ops-btn ops-btn-small" onClick={async () => {
      try { setResult(await request('priming/batch/recipients/tokens/batch', 'POST', { usernames: names })); setStatus(''); return null }
      catch (failure) { return failedAction(failure) }
    }}>Посилання згоди ({names.length})</ActionButton>
    {result && <div className="pr-note" style={{ flexBasis: '100%' }}>
      <span className="ops-help">Створено посилань: {result.links.length}{result.skipped.length ? ` · пропущено: ${result.skipped.length}` : ''}.
        {' '}Надішліть кожному отримувачу його посилання; вони одноразові й діють до {smartTime(result.expires_at)}.</span>
      {result.links.length > 0 && <textarea className="ops-input" aria-label="Посилання згоди" readOnly rows={Math.min(6, result.links.length)} value={text} />}
      <div className="ops-row">
        {result.links.length > 0 && <button type="button" className="ops-btn ops-btn-small ops-btn-ghost"
          onClick={() => navigator.clipboard?.writeText(text).then(() => setStatus('Скопійовано.'), () => setStatus('Не вдалося скопіювати.'))}>Копіювати всі</button>}
        <ActionButton type="button" className="ops-btn ops-btn-small" onClick={async () => {
          try {
            const checked = await request('priming/batch/recipients/tokens/check', 'POST')
            setStatus(checked.results.length ? checked.results.map(row => `@${row.username}: ${CONSENT_RESULTS[row.result] ?? row.result}`).join('; ')
              : 'Нових підтверджень немає.')
            onChecked?.()
            return null
          } catch (failure) { return failedAction(failure) }
        }}>Перевірити підтвердження</ActionButton>
        {status && <span className="ops-help" role="status">{status}</span>}
      </div>
    </div>}
  </>
}

/** Прибрати рядки з указаними username (інші рядки, зокрема некоректні, лишаються для виправлення). */
function withoutUsernames(text, names) {
  const drop = new Set(names)
  return (text ?? '').split(/\r\n|\r|\n/).filter(line => !drop.has(normalizeUsername(line)[0])).join('\n')
}

function RecipientsCard({ request, config, update, parsed, plan, accounts, onSynced }) {
  const file = useRef(null)
  const [note, setNote] = useState('')
  const text = config.recipients_text
  const append = extra => update({ recipients_text: (text.trim() ? `${text.replace(/\s+$/, '')}\n` : '') + extra.replace(/\ufeff/g, '') })
  const invalid = parsed.items.filter(item => item.error)
  const unverified = plan?.unverified ?? []
  const noUsername = (accounts ?? []).filter(row => row.connected && row.enabled && !row.username).length
  return <Card title="Отримувачі" subtitle="Username по одному в рядку. Власні підключені акаунти GramGPT розпізнаються автоматично."
    actions={<span className="pr-counter" data-over={parsed.unique > MAX_RECIPIENTS || undefined} aria-label="Унікальних отримувачів">{parsed.unique} / {MAX_RECIPIENTS}</span>}>
    <textarea className="ops-textarea pr-recipients" aria-label="Отримувачі" spellCheck={false} placeholder={PLACEHOLDER}
      value={text} maxLength={MAX_TEXT} aria-invalid={parsed.invalid > 0 || parsed.overLimit || undefined}
      aria-describedby={unverified.length ? 'pr-unverified' : undefined}
      onChange={event => update({ recipients_text: event.target.value })} />
    <div className="ops-row">
      <button type="button" className="ops-btn ops-btn-small" onClick={() => file.current?.click()}>Імпорт TXT</button>
      <input ref={file} type="file" accept=".txt,text/plain" hidden aria-label="Файл TXT з отримувачами" onChange={event => {
        const chosen = event.target.files?.[0]
        event.target.value = ''
        if (!chosen) return
        if (chosen.size > 200_000) { setNote('Файл завеликий: до 200 КБ.'); return }
        const reader = new FileReader()
        reader.onload = () => { append(String(reader.result ?? '')); setNote(`Імпортовано з «${chosen.name}».`) }
        reader.onerror = () => setNote('Не вдалося прочитати файл.')
        reader.readAsText(chosen, 'utf-8')
      }} />
      <button type="button" className="ops-btn ops-btn-small" disabled={!parsed.duplicates}
        title={parsed.duplicates ? undefined : 'Дублікатів немає.'}
        onClick={() => update({ recipients_text: removeDuplicates(text) })}>Прибрати дублікати{parsed.duplicates ? ` (${parsed.duplicates})` : ''}</button>
      <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" disabled={!text}
        onClick={() => update({ recipients_text: '' })}>Очистити</button>
    </div>
    {note && <p className="ops-help" role="status">{note}</p>}
    <div className="pr-stats" aria-label="Статистика отримувачів">
      <Stat label="Унікальних" value={parsed.unique} tone="accent" />
      <Stat label="Дублікатів" value={parsed.duplicates} tone={parsed.duplicates ? 'warn' : undefined} />
      <Stat label="Некоректних" value={parsed.invalid} tone={parsed.invalid ? 'danger' : undefined} />
      <Stat label="Власні акаунти" value={plan ? plan.own_accounts ?? 0 : '—'} tone="info" />
      <Stat label="Підтверджені" value={plan ? plan.verified : '—'} tone="info" />
      <Stat label="Не підтверджені" value={plan ? unverified.length : '—'} tone={unverified.length ? 'warn' : undefined} />
    </div>
    {parsed.overLimit && <div className="ops-alert" data-tone="danger">Не більше {MAX_RECIPIENTS} унікальних отримувачів: зараз {parsed.unique}.</div>}
    {invalid.length > 0 && <div className="ops-field">
      <span className="ops-label">Некоректні рядки — виправте або видаліть їх:</span>
      <ul className="pr-invalid">{invalid.slice(0, 50).map(item => <li key={item.number}>
        <span>Рядок {item.number}:</span><code>{item.line.slice(0, 60)}</code><span>— {RECIPIENT_ERRORS[item.error]}</span></li>)}</ul>
    </div>}
    {/* Компактний інформаційний рядок: отримувачі без зафіксованої згоди пропускаються під час запуску. */}
    {unverified.length > 0 && <div id="pr-unverified" className="pr-unverified" role="status"
      title={unverified.slice(0, 50).map(name => `@${name}`).join(', ')}>
      <span className="ops-help">Без зафіксованої згоди: {unverified.length} — буде пропущено, запис у журналі.
        {noUsername > 0 && ` Username ${noUsername} акаунтів не завантажено.`}</span>
      <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" onClick={() => update({ recipients_text: withoutUsernames(text, unverified) })}>
        Прибрати ({unverified.length})</button>
      <ConsentLinks request={request} names={unverified} onChecked={onSynced} />
      {noUsername > 0 && <ProfileSync request={request} small onDone={onSynced} />}
    </div>}
  </Card>
}

// ---------------------------------------------------------------- інтервали

function IntervalsCard({ config, update, info }) {
  const start = gapSeconds(config.start_gap)
  const action = gapSeconds(config.action_gap)
  const realMin = info?.real_min_action_gap ?? 60
  const maxConcurrency = info?.max_real_concurrency ?? 3
  return <Card title="Інтервали" subtitle="Між стартами різних акаунтів і між діями одного акаунта.">
    <div className="pr-interval">
      <div className="pr-interval-head"><span className="pr-num">1</span>Інтервал між стартами акаунтів</div>
      <HmsInput label="Інтервал між стартами акаунтів" value={config.start_gap} onChange={value => update({ start_gap: value })} />
      <p className="pr-explain">{start ? <>Акаунт №1 стартує одразу, №2 — через <strong>{humanDuration(start)}</strong>, №3 — через <strong>{humanDuration(start * 2)}</strong> і так далі.</>
        : <span className="ops-error-text">Інтервал не може бути нульовим: акаунти стартували б одночасно.</span>}</p>
    </div>
    <div className="pr-interval">
      <div className="pr-interval-head"><span className="pr-num" data-tone="blue">2</span>Інтервал між діями одного акаунта</div>
      <HmsInput label="Інтервал між діями одного акаунта" value={config.action_gap} onChange={value => update({ action_gap: value })} />
      <p className="pr-explain">{action ? <>Кожен акаунт виконує наступну дію не раніше ніж через <strong>{humanDuration(action)}</strong> після початку попередньої.
        {action < realMin && <span className="ops-error-text"> Щонайменше {humanDuration(realMin)}.</span>}</>
        : <span className="ops-error-text">Інтервал не може бути нульовим.</span>}</p>
    </div>
    <details className="pr-more">
      <summary>Одночасні операції: {config.concurrency}</summary>
      <Field label="Максимум одночасних операцій" help={`Від 1 до ${maxConcurrency}.`}
        error={config.concurrency > maxConcurrency ? `Не більше ${maxConcurrency}.` : null}>
        <input aria-label="Максимум одночасних операцій" className="ops-input" type="number" min={1} max={maxConcurrency} value={config.concurrency}
          onChange={event => update({ concurrency: Math.max(1, Math.min(maxConcurrency, Math.round(Number(event.target.value) || 1))) })} />
      </Field>
    </details>
  </Card>
}

function HoursCard({ config, update }) {
  return <Card title="Робочі години">
    <Switch label="Цілодобово" hint="Без обмеження робочими годинами й днями." checked={config.all_day} onChange={value => update({ all_day: value })} />
    {!config.all_day && <>
      <div className="ops-grid-2">
        <ClockInput label="Початок роботи" value={config.work_start} onChange={value => update({ work_start: value })} />
        <ClockInput label="Завершення роботи" value={config.work_end} onChange={value => update({ work_end: value })} />
      </div>
      {config.work_start === config.work_end && <p className="ops-error-text">Початок і завершення не можуть збігатися — увімкніть «Цілодобово».</p>}
      {config.work_end < config.work_start && <p className="ops-help">Нічне вікно: робота триває після півночі до {config.work_end}.</p>}
      <Field label="Робочі дні">
        <div className="pr-days" role="group" aria-label="Робочі дні">{WEEKDAYS.map((day, index) => {
          const on = config.days.includes(index)
          return <button key={day} type="button" className="pr-day" aria-pressed={on}
            onClick={() => update({ days: on ? config.days.filter(value => value !== index) : [...config.days, index].sort() })}>{day}</button>
        })}</div>
      </Field>
      {!config.days.length && <p className="ops-error-text">Виберіть хоча б один робочий день.</p>}
    </>}
    <Field label="Часовий пояс">
      <select aria-label="Часовий пояс" className="ops-select" value={config.timezone} onChange={event => update({ timezone: event.target.value })}>
        {[...new Set([config.timezone, ...zoneChoices])].map(zone => <option key={zone} value={zone}>{zone}</option>)}
      </select>
    </Field>
  </Card>
}

// ---------------------------------------------------------------- попередній розклад

function PreviewCard({ plan, planState, config, parsed }) {
  const [all, setAll] = useState(false)
  const preview = plan?.preview
  const zone = config.timezone
  const rows = preview?.rows ?? []
  const shown = all ? rows : rows.slice(0, 8)
  const cell = (action, kind) => action ? <span className="pr-time" data-kind={kind} title={`@${action.recipient}`}>
    {smartTime(action.at, zone)}<br /><small>@{action.recipient}</small></span> : <span className="ops-help">—</span>
  return <Card title="Попередній розклад" subtitle={`Оновлюється автоматично. Час — ${zone}. Мережа Telegram не використовується.`}
    actions={planState === 'loading' ? <Spinner label="Оновлення розкладу" /> : null}>
    <div className="pr-summary">
      <Stat label="Відправників" value={config.sender_ids.length} />
      <Stat label="Унікальних отримувачів" value={parsed.unique} />
      <Stat label="Операцій" value={preview?.operations ?? 0} tone="accent" />
      <Stat label="Початок" value={preview?.start ? smartTime(preview.start, zone) : '—'} />
      <Stat label="Завершення" value={preview?.end ? smartTime(preview.end, zone) : '—'} />
      <Stat label="Тривалість" value={preview?.start ? preview.duration : '—'} />
    </div>
    {preview?.warnings?.map(warning => <div key={warning.code} className="ops-alert" data-tone="warn">{warning.text}</div>)}
    {rows.length ? <div className="ops-table-wrap">
      <table className="ops-table" aria-label="Попередній розклад">
        <thead><tr><th>Відправник</th><th>Перший старт</th><th>Друга дія</th><th>Третя дія</th>
          <th className="ops-num">Отримувачів</th><th>Орієнтовне завершення</th></tr></thead>
        <tbody>{shown.map(row => <tr key={row.sender_id}>
          <td>{row.sender}</td>
          <td>{cell(row.actions[0], 'first')}</td>
          <td>{cell(row.actions[1], 'next')}</td>
          <td>{cell(row.actions[2], 'next')}{row.actions.length > 3 && <span className="ops-help"> +{row.actions.length - 3}</span>}</td>
          <td className="ops-num">{row.count}</td>
          <td><span className="pr-time">{smartTime(row.end, zone)}</span></td>
        </tr>)}</tbody>
      </table>
    </div> : <Empty title="Розклад з’явиться тут">{planState === 'error' ? 'Виправте помилки налаштувань.' : 'Виберіть відправників і додайте отримувачів.'}</Empty>}
    {rows.length > 8 && <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" onClick={() => setAll(!all)}>
      {all ? 'Згорнути' : `Показати всі акаунти (${rows.length})`}</button>}
    {preview?.unused?.length > 0 && <p className="ops-help">Без отримувачів (отримувачів менше, ніж відправників): {preview.unused.map(row => row.sender).join(', ')}.</p>}
  </Card>
}

// ---------------------------------------------------------------- головний компонент

function localBlockers(config, parsed) {
  const reasons = []
  if (!config.name.trim()) reasons.push('Вкажіть назву завдання.')
  if (!config.sender_ids.length) reasons.push('Виберіть хоча б одного відправника.')
  if (!parsed.unique) reasons.push('Додайте хоча б одного отримувача.')
  if (parsed.invalid) reasons.push(`Виправте некоректні рядки отримувачів (${parsed.invalid}).`)
  if (parsed.overLimit) reasons.push(`Не більше ${MAX_RECIPIENTS} унікальних отримувачів.`)
  if (!gapValid(config.start_gap) || !gapSeconds(config.start_gap)) reasons.push('Інтервал між стартами акаунтів не може бути нульовим.')
  if (!gapValid(config.action_gap) || !gapSeconds(config.action_gap)) reasons.push('Інтервал між діями одного акаунта не може бути нульовим.')
  if (!config.all_day && (config.work_start === config.work_end || !config.days.length)) reasons.push('Перевірте робочі години та дні.')
  return reasons
}

export default function PrimingNewTask({ request, info, config, update, onStarted, accounts, onAccountsChanged }) {
  const parsed = useMemo(() => parseRecipients(config.recipients_text), [config.recipients_text])
  const [plan, setPlan] = useState(null)
  const [planState, setPlanState] = useState('idle')
  const [planError, setPlanError] = useState('')
  const [revision, setRevision] = useState(0)
  const pendingKey = useRef(null)
  const names = useMemo(() => Object.fromEntries((accounts ?? []).map(row => [row.id, row.name])), [accounts])
  const body = useMemo(() => launchConfig(config), [config])
  const serialized = JSON.stringify(body)

  // Розклад і перевірка перераховуються сервером після паузи у введенні (без звернень до Telegram).
  useEffect(() => {
    const run = { live: true }
    const timer = setTimeout(async () => {
      setPlanState('loading')
      try {
        const result = await request('priming/plan', 'POST', JSON.parse(serialized))
        if (run.live) { setPlan(result); setPlanError(''); setPlanState('ready') }
      } catch (failure) {
        if (run.live) { setPlan(null); setPlanError(failure.message); setPlanState('error') }
      }
    }, 450)
    return () => { run.live = false; clearTimeout(timer) }
  }, [request, serialized, revision])
  const replan = () => { setRevision(value => value + 1); onAccountsChanged?.() }

  const local = localBlockers(config, parsed)
  const server = (plan?.errors ?? []).map(error => error.text)
  const reasons = [...new Set([...(staleServer(info) ? [STALE_SERVER] : []), ...local, ...server, ...(planError ? [planError] : [])])]
  const blocked = reasons.length > 0 || planState !== 'ready' || !info
  const blockedReason = reasons[0] ?? (planState === 'loading' ? 'Зачекайте: розклад перераховується.' : 'Розклад ще не перевірено.')
  const preview = plan?.preview

  // Один явний клік: сервер сам перевіряє налаштування, відправників, власність отримувачів і розклад.
  const launch = async () => {
    pendingKey.current ??= requestKey()
    try {
      const task = await request('priming/tasks', 'POST', { config: body, request_key: pendingKey.current, contract: PRIMING_CONTRACT })
      pendingKey.current = null
      // Погоджений список (без непідтверджених) лишається у формі для наступних запусків.
      onStarted(task, withoutUsernames(config.recipients_text, plan?.unverified ?? []))
      return null
    } catch (failure) {
      pendingKey.current = null
      replan()
      return failedAction(failure)
    }
  }

  return <>
    <div className="pr-columns">
      <div className="ops-stack">
        <Card title="Назва завдання">
          <Field label="Назва завдання" error={!config.name.trim() ? 'Вкажіть назву.' : null}>
            <input aria-label="Назва завдання" className="ops-input" value={config.name} maxLength={120} onChange={event => update({ name: event.target.value })} />
          </Field>
        </Card>
        <SenderCard request={request} config={config} update={update} names={names} onSynced={replan} />
        <IntervalsCard config={config} update={update} info={info} />
      </div>
      <div className="ops-stack">
        <RecipientsCard request={request} config={config} update={update} parsed={parsed} plan={plan} accounts={accounts} onSynced={replan} />
        <HoursCard config={config} update={update} />
      </div>
    </div>
    <PreviewCard plan={plan} planState={planState} config={config} parsed={parsed} />
    <div className="pr-actionbar" role="region" aria-label="Запуск">
      <div className="pr-actionbar-info">
        <strong>{config.sender_ids.length} акаунт(ів) · {parsed.unique} отримувач(ів) · {preview?.operations ?? 0} операцій
          {preview?.start ? ` · ≈ ${preview.duration}` : ''}</strong>
        {reasons.length > 0 ? <p data-tone="danger" role="status">{reasons[0]}{reasons.length > 1 ? ` (ще ${reasons.length - 1})` : ''}</p>
          : <p>Для кожного отримувача таймер автовидалення вмикається й одразу вимикається: у діалогах з’являться службові записи, текст не надсилається.</p>}
      </div>
      <ActionButton type="button" className="ops-btn ops-btn-primary pr-launch" disabled={blocked} disabledReason={blockedReason}
        onClick={launch}>Запустити</ActionButton>
    </div>
  </>
}
