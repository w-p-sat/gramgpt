import ActionButton from './ActionButton'

// Спільні дрібні елементи екранів парсера груп.
export const pageSize = 25

export function Field({ label, children }) { return <label className="group-search-field">{label}{children}</label> }

export function Check({ label, checked, onChange, disabled, title }) {
  return <label className="group-search-check" title={title}><input type="checkbox" checked={checked} disabled={disabled}
    onChange={event => onChange(event.target.checked)} />{label}</label>
}

export function Card({ title, children }) { return <section><h2>{title}</h2>{children}</section> }

export function Modal({ title, children, onClose }) {
  return <dialog ref={element => { if (element && !element.open) element.showModal() }} onClose={onClose} aria-label={title}>
    <div className="group-search-row"><h2>{title}</h2><ActionButton type="button"
      onClick={event => event.currentTarget.closest('dialog').close()}>Закрити</ActionButton></div>
    {children}
  </dialog>
}

export function Pager({ offset, total, setOffset }) {
  return (offset > 0 || total > pageSize) && <div className="group-search-row">
    <ActionButton type="button" disabled={!offset} disabledReason="Це перша сторінка."
      onClick={() => setOffset(offset - pageSize)}>Попередня</ActionButton>
    <span>{offset + 1}–{Math.min(offset + pageSize, total)} із {total}</span>
    <ActionButton type="button" disabled={offset + pageSize >= total} disabledReason="Це остання сторінка."
      onClick={() => setOffset(offset + pageSize)}>Наступна</ActionButton>
  </div>
}

export function StatusPill({ status, tone }) {
  return <span className="group-search-pill" data-tone={tone}>{status}</span>
}

export function HealthList({ items, checkedAt }) {
  const levels = { error: 'Несправність', warning: 'Попередження', info: 'Інформація' }
  const kinds = { technical: 'технічна причина', natural: 'природне вичерпання', external: 'зовнішнє обмеження',
    manual: 'ручне налаштування' }
  return <ul className="group-search-health">
    {items.length ? items.map((item, index) => <li key={`${item.code}:${item.source ?? item.account ?? ''}:${index}`} data-level={item.level}>
      <strong>{levels[item.level]}</strong> · {item.message} <small>({kinds[item.kind] ?? item.kind})</small>
      {item.until && <small> · до {new Date(item.until).toLocaleString('uk-UA')}</small>}
      {item.action && <div><small>Дія: {item.action}</small></div>}
    </li>) : <li data-level="ok">Проблем не виявлено{checkedAt && ` · перевірено ${new Date(checkedAt).toLocaleString('uk-UA')}`}</li>}
  </ul>
}
