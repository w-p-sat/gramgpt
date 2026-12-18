import { useEffect, useMemo, useRef, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { Badge, Card, Check, Empty, Field, Segmented, Spinner, Stat, Switch } from './OpsUi'
import { ClockInput, HmsInput, Modal } from './PrimingUi'
import {
  MAX_RECIPIENTS, RECIPIENT_ERRORS, WEEKDAYS, availabilityText, cleanConfig, gapSeconds, gapValid, humanDuration,
  initials, modeText, parseRecipients, removeDuplicates, restrictionText, smartTime, zoneChoices,
} from './primingData'
import { requestKey } from './operationsData'

const MAX_TEXT = 20000
const PLACEHOLDER = '@username_one\n@username_two\n@username_three'

// ---------------------------------------------------------------- відправники

function AccountPicker({ request, mode, selected, onSave, onClose }) {
  const [rows, setRows] = useState(null)
  const [error, setError] = useState('')
  const [picked, setPicked] = useState(() => new Set(selected))
  const [query, setQuery] = useState('')
  const [onlyAvailable, setOnlyAvailable] = useState(mode === 'real')
  const [count, setCount] = useState('10')
  const [folder, setFolder] = useState('')
  useEffect(() => {
    request('priming/batch/accounts').then(setRows).catch(failure => setError(failure.message))
  }, [request])
  const folders = useMemo(() => [...new Map((rows ?? []).filter(row => row.folder_id)
    .map(row => [row.folder_id, row.folder])).entries()], [rows])
  const needle = query.trim().toLowerCase()
  // Для реальної перевірки недоступні акаунти (антиспам, FloodWait, не підключені) не вибираються.
  const selectable = row => mode !== 'real' || row.eligible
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
    <span className="ops-help">Вибрано: <strong>{picked.size}</strong>{mode === 'real' ? ' · для перевірки потрібні підключені акаунти без обмежень' : ' · симуляція не звертається до Telegram'}</span>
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
              title={selectable(row) ? undefined : 'Недоступний для перевірки власних акаунтів: акаунт обмежений або не підключений.'} /></td>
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

function SenderCard({ request, config, update, names }) {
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
    {open && <AccountPicker request={request} mode={config.mode} selected={ids} onClose={() => setOpen(false)}
      onSave={next => { update({ sender_ids: next }); setOpen(false) }} />}
  </Card>
}

// ---------------------------------------------------------------- отримувачі

function RecipientsCard({ config, update, parsed, plan }) {
  const file = useRef(null)
  const [note, setNote] = useState('')
  const text = config.recipients_text
  const append = extra => update({ recipients_text: (text.trim() ? `${text.replace(/\s+$/, '')}\n` : '') + extra.replace(/\ufeff/g, '') })
  const invalid = parsed.items.filter(item => item.error)
  const verified = config.mode === 'real' ? plan?.verified ?? '—' : '—'
  const waiting = config.mode === 'real' ? (plan ? plan.unverified.length : '—') : '—'
  return <Card title="Отримувачі" subtitle="Вставте username по одному в рядку."
    actions={<span className="pr-counter" data-over={parsed.unique > MAX_RECIPIENTS || undefined} aria-label="Унікальних отримувачів">{parsed.unique} / {MAX_RECIPIENTS}</span>}>
    <textarea className="ops-textarea pr-recipients" aria-label="Отримувачі" spellCheck={false} placeholder={PLACEHOLDER}
      value={text} maxLength={MAX_TEXT} aria-invalid={parsed.invalid > 0 || parsed.overLimit || undefined}
      onChange={event => update({ recipients_text: event.target.value })} />
    <div className="ops-row">
      <button type="button" className="ops-btn ops-btn-small" onClick={async () => {
        try { append(await navigator.clipboard.readText()); setNote('') }
        catch { setNote('Браузер не дозволив прочитати буфер обміну: вставте список у поле клавішами Ctrl+V.') }
      }}>Вставити</button>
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
      <Stat label="Всього рядків" value={parsed.total} />
      <Stat label="Унікальних" value={parsed.unique} tone="accent" />
      <Stat label="Дублікатів" value={parsed.duplicates} tone={parsed.duplicates ? 'warn' : undefined} />
      <Stat label="Некоректних" value={parsed.invalid} tone={parsed.invalid ? 'danger' : undefined} />
      <Stat label="Підтверджених" value={verified} tone="info" />
      <Stat label="Очікують підтвердження" value={waiting} tone={config.mode === 'real' && plan?.unverified.length ? 'warn' : undefined} />
    </div>
    {parsed.overLimit && <div className="ops-alert" data-tone="danger">Не більше {MAX_RECIPIENTS} унікальних отримувачів: зараз {parsed.unique}.</div>}
    {invalid.length > 0 && <div className="ops-field">
      <span className="ops-label">Некоректні рядки — виправте або видаліть їх:</span>
      <ul className="pr-invalid">{invalid.slice(0, 50).map(item => <li key={item.number}>
        <span>Рядок {item.number}:</span><code>{item.line.slice(0, 60)}</code><span>— {RECIPIENT_ERRORS[item.error]}</span></li>)}</ul>
    </div>}
    {config.mode === 'simulation' && <p className="ops-help">У симуляції username не перевіряються в Telegram і не вважаються підтвердженими.</p>}
  </Card>
}

// ---------------------------------------------------------------- підтвердження власності

function VerificationCard({ request, info, plan, accounts, onChanged }) {
  const [rows, setRows] = useState(null)
  const [username, setUsername] = useState('')
  const [link, setLink] = useState(null)
  const [picking, setPicking] = useState(false)
  const [chosen, setChosen] = useState(() => new Set())
  const [checkResult, setCheckResult] = useState('')
  const [version, setVersion] = useState(0)
  useEffect(() => {
    const run = { live: true }
    request('priming/batch/recipients').then(next => { if (run.live) setRows(next) }, () => { if (run.live) setRows([]) })
    return () => { run.live = false }
  }, [request, version])
  const refresh = async () => { setVersion(value => value + 1); onChanged() }
  const active = (rows ?? []).filter(row => row.active)
  const owned = (accounts ?? []).filter(row => row.connected && row.enabled)
  return <Card title="Підтвердження власності отримувачів"
    subtitle="Реальна перевірка можлива лише для отримувачів із чинним підтвердженням: Telegram ID прив’язується до запису й перевіряється перед кожною дією.">
    <div className="ops-row">
      <button type="button" className="ops-btn" onClick={() => setPicking(true)}>Додати власні акаунти GramGPT</button>
    </div>
    {info?.bot_configured ? <div className="ops-field">
      <span className="ops-label">Підтвердження через бота @{info.bot_username}</span>
      <div className="ops-row" style={{ flexWrap: 'nowrap' }}>
        <input className="ops-input" aria-label="Username для підтвердження" placeholder="@username" value={username}
          onChange={event => setUsername(event.target.value)} />
        <ActionButton type="button" className="ops-btn" disabled={!username.trim()} disabledReason="Вкажіть username."
          onClick={async () => {
            try { setLink(await request('priming/batch/recipients/tokens', 'POST', { username })); setUsername('') }
            catch (failure) { return failedAction(failure) }
          }}>Створити посилання</ActionButton>
      </div>
      {link && <div className="ops-alert" data-tone="ok"><p>
        Надішліть власнику @{link.username} посилання — він має відкрити його у своєму Telegram і натиснути «Start»:
        <br /><a className="pr-link" href={link.link} target="_blank" rel="noreferrer">{link.link}</a>
        <br /><span className="ops-help">Посилання одноразове й діє до {smartTime(link.expires_at)}.</span>
      </p></div>}
      <div className="ops-row">
        <ActionButton type="button" className="ops-btn ops-btn-small" onClick={async () => {
          try {
            const result = await request('priming/batch/recipients/tokens/check', 'POST')
            const labels = { verified: 'підтверджено', expired: 'посилання прострочене', username_mismatch: 'username не збігається' }
            setCheckResult(result.results.length ? result.results.map(row => `@${row.username}: ${labels[row.result] ?? row.result}`).join('; ')
              : 'Нових звернень до бота немає.')
            await refresh()
          } catch (failure) { return failedAction(failure) }
        }}>Перевірити звернення до бота</ActionButton>
        {checkResult && <span className="ops-help" role="status">{checkResult}</span>}
      </div>
    </div> : <div className="ops-alert" data-tone="warn"><p>
      Підтвердження через бота недоступне: не налаштовано бота перевірки. Щоб увімкнути його, задайте змінні середовища
      {' '}<code>PRIMING_VERIFY_BOT_TOKEN</code> і <code>PRIMING_VERIFY_BOT_USERNAME</code> перед запуском GramGPT.
      Без бота підтверджувати можна лише власні підключені акаунти GramGPT.
    </p></div>}
    {plan?.unverified?.length > 0 && <p className="ops-help" role="status">
      Без підтвердження ({plan.unverified.length}): {plan.unverified.slice(0, 12).map(name => `@${name}`).join(', ')}{plan.unverified.length > 12 ? '…' : ''}
    </p>}
    {rows === null ? <Spinner /> : active.length ? <div className="ops-table-wrap" style={{ maxHeight: 260 }}>
      <table className="ops-table" aria-label="Підтверджені отримувачі">
        <thead><tr><th>Username</th><th>Telegram ID</th><th>Спосіб</th><th>Підтверджено</th><th /></tr></thead>
        <tbody>{active.map(row => <tr key={row.id}>
          <td>@{row.username}</td><td className="ops-mono">{row.telegram_user_id}</td>
          <td>{row.method === 'account' ? `Власний акаунт${row.label ? ` · ${row.label}` : ''}` : 'Бот перевірки'}</td>
          <td>{smartTime(row.verified_at)}</td>
          <td><div className="ops-row">
            <ActionButton type="button" className="ops-btn ops-btn-small" onClick={async () => {
              try { await request(`priming/batch/recipients/${row.id}/revoke`, 'POST'); await refresh() } catch (failure) { return failedAction(failure) }
            }}>Відкликати</ActionButton>
            <ActionButton type="button" className="ops-btn ops-btn-small ops-btn-danger" onClick={async () => {
              if (!window.confirm(`Видалити підтвердження @${row.username}?`)) return null
              try { await request(`priming/batch/recipients/${row.id}`, 'DELETE'); await refresh() } catch (failure) { return failedAction(failure) }
            }}>Видалити</ActionButton>
          </div></td>
        </tr>)}</tbody>
      </table>
    </div> : <Empty title="Підтверджених отримувачів ще немає" />}
    {picking && <Modal title="Власні акаунти як отримувачі" size="small" onClose={() => setPicking(false)} footer={<>
      <span className="ops-help">Telegram ID і username читаються з сесії акаунта (лише читання).</span>
      <ActionButton type="button" className="ops-btn ops-btn-primary" disabled={!chosen.size} disabledReason="Виберіть акаунти."
        onClick={async () => {
          try {
            await request('priming/batch/recipients/accounts', 'POST', { account_ids: [...chosen] })
            setPicking(false); setChosen(new Set()); await refresh()
            return null
          } catch (failure) { return failedAction(failure) }
        }}>Підтвердити ({chosen.size})</ActionButton>
    </>}>
      {owned.length ? <div className="ops-stack">{owned.map(row => <Check key={row.id}
        label={`${row.name}${row.username ? ` · @${row.username}` : ' · без username'}`} checked={chosen.has(row.id)}
        onChange={on => setChosen(previous => { const next = new Set(previous); if (on) next.add(row.id); else next.delete(row.id); return next })} />)}
      </div> : <Empty title="Немає підключених акаунтів" />}
    </Modal>}
  </Card>
}

// ---------------------------------------------------------------- інтервали

function IntervalsCard({ config, update, info }) {
  const start = gapSeconds(config.start_gap)
  const action = gapSeconds(config.action_gap)
  const startText = humanDuration(start)
  const actionText = humanDuration(action)
  const realMin = info?.real_min_action_gap ?? 60
  const maxConcurrency = config.mode === 'real' ? info?.max_real_concurrency ?? 3 : info?.max_concurrency ?? 10
  return <Card title="Інтервали роботи" subtitle="Два незалежні інтервали: між стартами різних акаунтів і між діями одного акаунта.">
    <div className="pr-interval">
      <div className="pr-interval-head"><span className="pr-num">1</span>Пауза між стартами акаунтів</div>
      <HmsInput label="Пауза між стартами акаунтів" value={config.start_gap} onChange={value => update({ start_gap: value })} />
      <p className="pr-explain">{start ? <>Акаунт №1 стартує одразу, №2 — через <strong>{startText}</strong>, №3 — через <strong>{humanDuration(start * 2)}</strong> і так далі.</>
        : <span className="ops-error-text">Пауза не може бути нульовою: акаунти стартували б одночасно.</span>}</p>
    </div>
    <div className="pr-interval">
      <div className="pr-interval-head"><span className="pr-num" data-tone="blue">2</span>Пауза між діями одного акаунта</div>
      <HmsInput label="Пауза між діями одного акаунта" value={config.action_gap} onChange={value => update({ action_gap: value })} />
      <p className="pr-explain">{action ? <>Кожен акаунт виконує наступну дію не раніше ніж через <strong>{actionText}</strong> після початку попередньої.
        {config.mode === 'real' && action < realMin && <span className="ops-error-text"> Для перевірки власних акаунтів — щонайменше {humanDuration(realMin)}.</span>}</>
        : <span className="ops-error-text">Пауза не може бути нульовою.</span>}</p>
    </div>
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
    <div className="ops-grid-2">
      <Field label="Часовий пояс">
        <select aria-label="Часовий пояс" className="ops-select" value={config.timezone} onChange={event => update({ timezone: event.target.value })}>
          {[...new Set([config.timezone, ...zoneChoices])].map(zone => <option key={zone} value={zone}>{zone}</option>)}
        </select>
      </Field>
      <Field label="Максимум одночасних операцій" help={`Від 1 до ${maxConcurrency}${config.mode === 'real' ? ' для перевірки власних акаунтів' : ''}.`}
        error={config.concurrency > maxConcurrency ? `Не більше ${maxConcurrency}.` : null}>
        <input aria-label="Максимум одночасних операцій" className="ops-input" type="number" min={1} max={maxConcurrency} value={config.concurrency}
          onChange={event => update({ concurrency: Math.max(1, Math.min(10, Math.round(Number(event.target.value) || 1))) })} />
      </Field>
    </div>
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
  if (!gapValid(config.start_gap) || !gapSeconds(config.start_gap)) reasons.push('Пауза між стартами акаунтів не може бути нульовою.')
  if (!gapValid(config.action_gap) || !gapSeconds(config.action_gap)) reasons.push('Пауза між діями одного акаунта не може бути нульовою.')
  if (!config.all_day && (config.work_start === config.work_end || !config.days.length)) reasons.push('Перевірте робочі години та дні.')
  return reasons
}

export default function PrimingNewTask({ request, info, config, update, onStarted, accounts }) {
  const parsed = useMemo(() => parseRecipients(config.recipients_text), [config.recipients_text])
  const [plan, setPlan] = useState(null)
  const [planState, setPlanState] = useState('idle')
  const [planError, setPlanError] = useState('')
  const [revision, setRevision] = useState(0)
  const [review, setReview] = useState(false)
  const [confirm, setConfirm] = useState({ run: false, records: false })
  const pendingKey = useRef(null)
  const names = useMemo(() => Object.fromEntries((accounts ?? []).map(row => [row.id, row.name])), [accounts])
  const body = useMemo(() => cleanConfig(config), [config])
  const serialized = JSON.stringify(body)

  // Розклад перераховується сервером після паузи у введенні (без звернень до Telegram).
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

  const real = config.mode === 'real'
  const local = localBlockers(config, parsed)
  const server = (plan?.errors ?? []).map(error => error.text)
  const reasons = [...new Set([...local, ...server, ...(planError ? [planError] : [])])]
  const blocked = reasons.length > 0 || planState !== 'ready'
  const blockedReason = reasons[0] ?? (planState === 'loading' ? 'Зачекайте: розклад перераховується.' : 'Розклад ще не перевірено.')
  const preview = plan?.preview

  const launch = async () => {
    pendingKey.current ??= requestKey()
    try {
      const task = await request('priming/tasks', 'POST', {
        config: body, confirm: real ? confirm.run : false, acknowledge_service_records: real ? confirm.records : false,
        request_key: pendingKey.current,
      })
      pendingKey.current = null
      setReview(false)
      setConfirm({ run: false, records: false })
      onStarted(task)
      return null
    } catch (failure) {
      pendingKey.current = null
      setRevision(value => value + 1)
      return failedAction(failure)
    }
  }

  return <>
    <div className="pr-columns">
      <div className="ops-stack">
        <Card title="Завдання">
          <Field label="Назва завдання" error={!config.name.trim() ? 'Вкажіть назву.' : null}>
            <input aria-label="Назва завдання" className="ops-input" value={config.name} maxLength={120} onChange={event => update({ name: event.target.value })} />
          </Field>
          <Field label="Режим виконання" help={real
            ? 'Реальні дії лише між підключеними власними акаунтами й отримувачами з підтвердженою власністю. Текст не надсилається, історія не видаляється.'
            : 'Локальна симуляція: довільні username, жодних звернень до Telegram. Результати позначаються як симуляція.'}>
            <Segmented label="Режим виконання" full value={config.mode} onChange={mode => update({ mode })}
              options={[['simulation', 'Симуляція'], ['real', 'Перевірка власних акаунтів']]} />
          </Field>
        </Card>
        <SenderCard request={request} config={config} update={update} names={names} />
        {real && <VerificationCard request={request} info={info} plan={plan} accounts={accounts} onChanged={() => setRevision(value => value + 1)} />}
      </div>
      <div className="ops-stack">
        <RecipientsCard config={config} update={update} parsed={parsed} plan={plan} />
        <IntervalsCard config={config} update={update} info={info} />
      </div>
    </div>
    <PreviewCard plan={plan} planState={planState} config={config} parsed={parsed} />
    <div className="pr-actionbar" role="region" aria-label="Запуск">
      <div className="pr-actionbar-info">
        <strong>{config.sender_ids.length} акаунт(ів) · {parsed.unique} отримувач(ів) · {preview?.operations ?? 0} операцій
          {preview?.start ? ` · ≈ ${preview.duration}` : ''}</strong>
        <p>Режим: {modeText[config.mode]}{real ? ' · реальні службові записи в діалогах' : ' · без Telegram'}</p>
        {reasons.length > 0 && <p data-tone="danger" role="status">{reasons[0]}{reasons.length > 1 ? ` (ще ${reasons.length - 1})` : ''}</p>}
      </div>
      {real ? <button type="button" className="ops-btn ops-btn-primary pr-launch" disabled={blocked} title={blocked ? blockedReason : undefined}
        onClick={() => setReview(true)}>Запустити перевірку</button>
        : <ActionButton type="button" className="ops-btn ops-btn-primary pr-launch" disabled={blocked} disabledReason={blockedReason}
          onClick={launch}>Запустити симуляцію</ActionButton>}
    </div>
    {review && <Modal title="Остаточна перевірка запуску" size="small" onClose={() => setReview(false)} footer={<>
      <button type="button" className="ops-btn ops-btn-ghost" onClick={() => setReview(false)}>Скасувати</button>
      <ActionButton type="button" className="ops-btn ops-btn-primary" disabled={!confirm.run || !confirm.records || blocked}
        disabledReason={blocked ? blockedReason : 'Підтвердьте обидва пункти.'} onClick={launch}>Запустити перевірку</ActionButton>
    </>}>
      <dl className="pr-review">
        <dt>Завдання</dt><dd>{config.name}</dd>
        <dt>Режим</dt><dd>{modeText.real}</dd>
        <dt>Відправників</dt><dd>{config.sender_ids.length}</dd>
        <dt>Отримувачів</dt><dd>{parsed.unique} (усі підтверджені)</dd>
        <dt>Інтервали</dt><dd>старти: {humanDuration(gapSeconds(config.start_gap))} · дії: {humanDuration(gapSeconds(config.action_gap))}</dd>
        <dt>Робочий час</dt><dd>{config.all_day ? 'цілодобово' : `${config.work_start}–${config.work_end}, ${config.days.map(day => WEEKDAYS[day]).join(', ')}`} · {config.timezone}</dd>
        <dt>Початок / завершення</dt><dd>{smartTime(preview?.start, config.timezone)} → {smartTime(preview?.end, config.timezone)}</dd>
      </dl>
      <div className="ops-alert" data-tone="warn">Для кожного отримувача таймер автовидалення в особистому діалозі буде ввімкнено й одразу вимкнено.
        У діалозі обох сторін з’являться службові записи. Текст не надсилається, історія не видаляється, загальні налаштування Telegram не змінюються.
        Отримання push-сповіщення програмно не перевіряється.</div>
      <Check label="Розумію, що в діалогах з’являться службові записи" checked={confirm.records} onChange={value => setConfirm({ ...confirm, records: value })} />
      <Check label="Підтверджую запуск перевірки власних акаунтів" checked={confirm.run} onChange={value => setConfirm({ ...confirm, run: value })} />
    </Modal>}
  </>
}
