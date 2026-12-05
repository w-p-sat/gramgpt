import ActionButton from './ActionButton'
import { useState } from 'react'
import { button, input, route, useData } from './mailingData'

export function CatalogPicker({ request, revision, path, params, label, placeholder, value, selected, onChange, describe, accept }) {
  const [page, setPage] = useState(0)
  const size = 25
  const result = useData(request, route(path, { ...params, limit: size + 1, offset: page * size }), revision)
  const rows = (result.data ?? []).slice(0, size).filter(row => !accept || accept(row))
  return <div className="space-y-2">
    <Field label={label}><select className={input} value={value || ''} onChange={event => {
      const id = event.target.value
      onChange(id, rows.find(row => String(row.id) === id) ?? (String(selected?.id) === id ? selected : undefined))
    }}>
      <option value="">{placeholder}</option>
      {value && !rows.some(row => row.id === value) && <option value={value}>{selected ? describe(selected) : value}</option>}
      {rows.map(row => <option key={row.id} value={row.id}>{describe(row)}</option>)}
    </select></Field>
    <Feedback result={result} />
    <div className="flex flex-wrap items-center gap-2 text-sm">
      <ActionButton type="button" className={button} aria-label={`Попередня сторінка — ${label}`} disabled={!page}
        onClick={() => setPage(page - 1)}>Попередня</ActionButton>
      <span>Сторінка {page + 1}</span>
      <ActionButton type="button" className={button} aria-label={`Наступна сторінка — ${label}`} disabled={(result.data?.length ?? 0) <= size}
        onClick={() => setPage(page + 1)}>Наступна</ActionButton>
    </div>
  </div>
}

export function Feedback({ result }) {
  return result?.error ? <p role="alert" className="text-sm text-red-300">{result.error}</p>
    : result?.message ? <p role="status" className="text-sm text-[#a3ff12]">{result.message}</p> : null
}
export function Field({ label, children }) {
  return <label className="grid gap-1 text-sm text-gray-300">{label}{children}</label>
}
export function Check({ label, checked, onChange, disabled }) {
  return <label className="flex items-center gap-2 text-sm text-gray-300">
    <input type="checkbox" className="accent-[#a3ff12]" checked={checked} disabled={disabled}
      onChange={event => onChange(event.target.checked)} />{label}
  </label>
}
export function PanePages({ page, size, length, onPage }) {
  return <div className="flex items-center gap-3 text-sm text-gray-400">
    <ActionButton type="button" className={button} disabled={!page} onClick={() => onPage(page - 1)}>Попередня</ActionButton>
    <span>Сторінка {page + 1}</span>
    <ActionButton type="button" className={button} disabled={length < size} onClick={() => onPage(page + 1)}>Наступна</ActionButton>
  </div>
}
const days = ['Понеділок', 'Вівторок', 'Середа', 'Четвер', 'П’ятниця', 'Субота', 'Неділя']
export function Hours({ title, value, onChange }) {
  function edit(index, field, next) {
    onChange({ ...value, windows: value.windows.map((entry, i) => i === index ? { ...entry, [field]: next } : entry) })
  }
  return <fieldset className="space-y-2">
    <legend className="text-sm text-gray-300">{title}</legend>
    <Check label="Власні робочі години" checked={Boolean(value)}
      onChange={checked => onChange(checked ? { timezone: 'Europe/Kyiv', windows: [] } : null)} />
    {value && <>
      <Field label="Часовий пояс графіка"><input className={input} required value={value.timezone}
        onChange={event => onChange({ ...value, timezone: event.target.value })} /></Field>
      {!value.windows.length && <p className="text-xs text-amber-300">Порожній графік блокує публікації.</p>}
      {value.windows.map((entry, index) => <div className="flex flex-wrap gap-2" key={index}>
        <select aria-label="День тижня" className={input} value={entry.weekday} onChange={event => edit(index, 'weekday', Number(event.target.value))}>
          {days.map((day, weekday) => <option key={day} value={weekday}>{day}</option>)}
        </select>
        {['start', 'end'].map((field, i) => <input key={field} type="time" aria-label={i ? 'Кінець' : 'Початок'} required
          className={input} value={entry[field]} onChange={event => edit(index, field, event.target.value)} />)}
        <ActionButton type="button" className={button} onClick={() => onChange({ ...value, windows: value.windows.filter((_, i) => i !== index) })}>Видалити проміжок</ActionButton>
      </div>)}
      <ActionButton type="button" className={button} disabled={value.windows.length >= 28} onClick={() => onChange({
        ...value, windows: [...value.windows, { weekday: 0, start: '09:00', end: '18:00' }],
      })}>Додати проміжок</ActionButton>
    </>}
  </fieldset>
}
