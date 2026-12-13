import { processStates, saveStates, timeLabel } from './uiState'
import './ui.css'

/** Стан процесу або функції: значок + текст. state — ключ processStates; label перевизначає текст. */
export function StatusBadge({ state, label, title }) {
  const item = processStates[state] ?? processStates.unavailable
  return <span className="ui-status" data-tone={item.tone} data-state={state} title={title}>
    <span className="ui-status-icon" aria-hidden="true">{item.icon}</span>{label ?? item.label}
  </span>
}

/** Індикатор автозбереження: незбережені зміни, збереження, збережено (з часом), помилка. */
export function SaveState({ state, savedAt, error }) {
  if (!state) return null
  return <span className="ui-save-state" data-state={state} role="status" aria-live="polite" title={error ?? undefined}>
    {saveStates[state]}{['saved', 'draft', 'restored'].includes(state) && savedAt ? ` · ${timeLabel(savedAt)}` : ''}
    {['error', 'manual'].includes(state) && error ? `: ${error}` : ''}
  </span>
}

/** Повідомлення про помилку біля конкретного поля; id зв’язується з полем через aria-describedby. */
export function FieldError({ errors, field, prefix = 'field' }) {
  const error = errors?.[field]
  if (!error) return null
  return <span id={`${prefix}-${field}-error`} className="ui-field-error" role="alert">{error}</span>
}
