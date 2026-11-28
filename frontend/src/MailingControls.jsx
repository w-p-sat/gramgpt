import { button, input } from './mailingData'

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
    <button type="button" className={button} disabled={!page} onClick={() => onPage(page - 1)}>Попередня</button>
    <span>Сторінка {page + 1}</span>
    <button type="button" className={button} disabled={length < size} onClick={() => onPage(page + 1)}>Наступна</button>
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
        <button type="button" className={button} onClick={() => onChange({ ...value, windows: value.windows.filter((_, i) => i !== index) })}>Видалити проміжок</button>
      </div>)}
      <button type="button" className={button} disabled={value.windows.length >= 28} onClick={() => onChange({
        ...value, windows: [...value.windows, { weekday: 0, start: '09:00', end: '18:00' }],
      })}>Додати проміжок</button>
    </>}
  </fieldset>
}
