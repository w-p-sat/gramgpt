import { useEffect, useId, useRef, useState } from 'react'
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
