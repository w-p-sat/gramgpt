import { useId } from 'react'
import './opsTheme.css'

// Спільні елементи інтерфейсу модулів «Автори повідомлень» і «Оформлення профілів».

export function Card({ title, subtitle, actions, children, className = '', ...props }) {
  return <section className={`ops-card ${className}`} {...props}>
    {(title || actions) && <div className="ops-card-head">
      <div>{title && <h3>{title}</h3>}{subtitle && <p className="ops-sub">{subtitle}</p>}</div>
      {actions && <div className="ops-row">{actions}</div>}
    </div>}
    {children}
  </section>
}

/** Поле з окремими рядками для назви, елемента введення, підказки й помилки (без накладання). */
export function Field({ label, help, error, children, htmlFor, className = '' }) {
  return <div className={`ops-field ${className}`}>
    {label && <label className="ops-label" htmlFor={htmlFor}>{label}</label>}
    {children}
    {error ? <p className="ops-error-text" role="alert">{error}</p> : help ? <p className="ops-help">{help}</p> : null}
  </div>
}

export function Switch({ label, hint, checked, onChange, locked = false, disabled = false }) {
  const id = useId()
  return <label className="ops-switch" htmlFor={id} data-locked={locked || undefined}>
    <span className="ops-switch-text"><span>{label}</span>{hint && <span className="ops-help">{hint}</span>}</span>
    <input id={id} type="checkbox" role="switch" checked={checked} disabled={disabled || locked}
      onChange={event => onChange?.(event.target.checked)} />
    <span className="ops-switch-track" aria-hidden="true" />
  </label>
}

export function Check({ label, checked, onChange, indeterminate = false, ...props }) {
  return <label className="ops-check">
    <input type="checkbox" checked={checked} ref={node => { if (node) node.indeterminate = indeterminate }}
      onChange={event => onChange(event.target.checked)} {...props} />
    {label && <span>{label}</span>}
  </label>
}

/** Сегментований перемикач замість нестилізованих радіокнопок. */
export function Segmented({ label, options, value, onChange, full = false }) {
  return <div role="radiogroup" aria-label={label} className={`ops-seg ${full ? 'ops-seg-full' : ''}`}>
    {options.map(([key, text]) => <button key={key} type="button" role="radio" aria-checked={value === key}
      title={text} onClick={() => onChange(key)}>{text}</button>)}
  </div>
}

export function Tabs({ label, tabs, value, onChange }) {
  return <div role="tablist" aria-label={label} className="ops-tabs">
    {tabs.map(([key, text, count, tone]) => <button key={key} type="button" role="tab" aria-selected={value === key}
      onClick={() => onChange(key)}>{text}{count ? <span className="ops-count" data-tone={tone}>{count}</span> : null}</button>)}
  </div>
}

export function Stat({ label, value, tone }) {
  return <div className="ops-stat" data-tone={tone}><span>{label}</span><strong>{value}</strong></div>
}

export function Progress({ value, total, label }) {
  const share = total ? Math.min(100, Math.round(value / total * 100)) : 0
  return <div className="ops-progress" role="progressbar" aria-label={label} aria-valuemin={0} aria-valuemax={total || 0}
    aria-valuenow={value}><span style={{ width: `${share}%` }} /></div>
}

export function Badge({ tone, children, dot = false }) {
  return <span className="ops-badge" data-tone={tone}>{dot && <span className="ops-dot" />}{children}</span>
}

export function Empty({ title, children }) {
  return <div className="ops-empty"><strong>{title}</strong>{children && <span>{children}</span>}</div>
}

export function Spinner({ label = 'Завантаження' }) {
  return <span className="ops-spinner" role="status" aria-label={label} />
}
