import { useEffect, useId, useRef, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { Badge } from './OpsUi'
import { gapLimits } from './primingData'

// Спільні елементи модуля «Праймінг»: модальне вікно, поле тривалості год/хв/сек і поле часу 24 год.

export function Modal({ title, onClose, children, footer, size, label }) {
  const ref = useRef(null)
  const closing = useRef(onClose)
  useEffect(() => { closing.current = onClose })
  // Без закриття в очищенні ефекту: у StrictMode (сервер розробки) ефект виконується двічі,
  // і close() з очищення ставив у чергу подію close, яка одразу знімала щойно відкрите вікно.
  // Після розмонтування елемент dialog видаляється з DOM і верхнього шару сам.
  useEffect(() => {
    const node = ref.current
    if (node && !node.open) node.showModal()
  }, [])
  return <dialog ref={ref} className="ops pr pr-dialog" data-size={size} aria-label={label ?? title}
    onClose={event => { if (!event.currentTarget.open) closing.current?.() }}>
    <header className="pr-dialog-head">
      <h3>{title}</h3>
      <button type="button" className="ops-btn ops-btn-ghost ops-btn-small" onClick={() => ref.current?.close()}>✕ Закрити</button>
    </header>
    <div className="pr-dialog-body">{children}</div>
    {footer && <footer className="pr-dialog-foot">{footer}</footer>}
  </dialog>
}

const syncStops = { rate_limit: 'Telegram попросив зачекати (FloodWait) — решту акаунтів буде оновлено пізніше.', error: 'Синхронізацію перервано помилкою.' }

/** Оновлення username підключених акаунтів з їхніх власних сесій (лише читання профілю, по одному акаунту). */
export function ProfileSync({ request, onDone, label = 'Оновити username з Telegram', small = false }) {
  const [state, setState] = useState(null)
  const done = useRef(onDone)
  useEffect(() => { done.current = onDone })
  useEffect(() => {
    const run = { live: true }
    request('accounts/profiles/sync').then(next => { if (run.live) setState(next) }, () => {})
    return () => { run.live = false }
  }, [request])
  const running = Boolean(state?.running)
  useEffect(() => {
    if (!running) return undefined
    const timer = setTimeout(async () => {
      try {
        const next = await request('accounts/profiles/sync')
        setState(next)
        if (!next.running) done.current?.(next)
      } catch { /* наступне опитування повторить запит */ }
    }, 1000)
    return () => clearTimeout(timer)
  }, [running, state, request])
  return <div className="pr-sync" role="group" aria-label="Синхронізація профілів">
    <ActionButton type="button" className={`ops-btn${small ? ' ops-btn-small' : ''}`} disabled={running}
      disabledReason="Синхронізація вже виконується." onClick={async () => {
        try { setState(await request('accounts/profiles/sync', 'POST')); return null } catch (failure) { return failedAction(failure) }
      }}>{label}</ActionButton>
    {state?.started_at && <span className="ops-help" role="status">{running
      ? `Оновлення профілів: ${state.done} з ${state.total}…`
      : `Оновлено: ${state.done} з ${state.total} · з username: ${state.with_username} · без username: ${state.without_username}`
        + (state.failed ? ` · помилок: ${state.failed}` : '') + (state.skipped ? ` · пропущено через обмеження: ${state.skipped}` : '')}
      {state.stopped && !running && <> {syncStops[state.stopped] ?? ''}</>}</span>}
  </div>
}

export const Tone = ({ pair, fallback }) => pair ? <Badge tone={pair[1]}>{pair[0]}</Badge> : <Badge tone="muted">{fallback ?? '—'}</Badge>

const parts = [['hours', 'год'], ['minutes', 'хв'], ['seconds', 'сек']]

/** Три поля год/хв/сек з провідними нулями. Значення поза межами не приймається, а пояснюється. */
export function HmsInput({ label, value, onChange }) {
  const [text, setText] = useState(null)
  const shown = key => text?.[key] ?? String(value?.[key] ?? 0).padStart(2, '0')
  const commit = (key, raw) => {
    const digits = raw.replace(/\D/g, '').slice(0, 2)
    setText(previous => ({ ...previous, [key]: digits }))
    if (digits === '') return
    const number = Number(digits)
    if (number <= gapLimits[key]) onChange({ ...value, [key]: number })
  }
  const invalid = key => text?.[key] !== undefined && (text[key] === '' || Number(text[key]) > gapLimits[key])
  const error = parts.find(([key]) => invalid(key))
  return <div className="ops-field">
    <div className="pr-hms" role="group" aria-label={label}>
      {parts.map(([key, unit], index) => <div key={key} style={{ display: 'contents' }}>
        {index > 0 && <span className="pr-hms-sep" aria-hidden="true">:</span>}
        <label>{unit}
          <input className="ops-input" inputMode="numeric" maxLength={2} aria-label={`${label}: ${unit}`}
            aria-invalid={invalid(key) || undefined} value={shown(key)}
            onFocus={event => event.target.select()}
            onChange={event => commit(key, event.target.value)}
            onBlur={() => setText(previous => {
              if (!previous || !(key in previous)) return previous
              const { [key]: _, ...rest } = previous
              return Object.keys(rest).length ? rest : null
            })} />
        </label>
      </div>)}
    </div>
    {error && <p className="ops-error-text" role="alert">
      {error[0] === 'hours' ? 'Години: ціле число від 0 до 23.' : `${error[0] === 'minutes' ? 'Хвилини' : 'Секунди'}: ціле число від 0 до 59.`}</p>}
  </div>
}

const CLOCK = /^([01]?\d|2[0-3]):([0-5]\d)$/

/** Час у форматі 24 год (ГГ:ХХ) незалежно від мови браузера. */
export function ClockInput({ label, value, onChange, disabled }) {
  const id = useId()
  const [draft, setDraft] = useState(null)
  const text = draft ?? value
  const valid = CLOCK.test(text)
  return <div className="ops-field">
    <label className="ops-label" htmlFor={id}>{label}</label>
    <input id={id} className="ops-input pr-clock" inputMode="numeric" placeholder="ГГ:ХХ" maxLength={5} disabled={disabled}
      aria-invalid={!valid || undefined} value={text}
      onChange={event => {
        let next = event.target.value.replace(/[^\d:]/g, '')
        if (/^\d{3,4}$/.test(next)) next = `${next.slice(0, next.length - 2)}:${next.slice(-2)}`
        setDraft(next)
        const match = CLOCK.exec(next)
        if (match) onChange(`${match[1].padStart(2, '0')}:${match[2]}`)
      }}
      onBlur={() => setDraft(null)} />
    {!valid && <p className="ops-error-text" role="alert">Формат 24 год: від 00:00 до 23:59.</p>}
  </div>
}
