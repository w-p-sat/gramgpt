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
    {saveStates[state]}{state === 'saved' && savedAt ? ` · ${timeLabel(savedAt)}` : ''}{state === 'error' && error ? `: ${error}` : ''}
  </span>
}
