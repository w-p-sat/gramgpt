import ActionButton, { ActionForm } from './ActionButton'
import { failedAction, isFailedAction } from './buttonActions'
import { useState } from 'react'
import { FieldError, SaveState } from './StatusBadge'
import { useAutosave, useUnsavedWarning } from './uiHooks'
import { why } from './uiState'
import { fieldProps, isPositiveInteger } from './validation'

export default function SearchBotSettings({ settings, busy, onSave }) {
  const [confirmed, setConfirmed] = useState(settings.user_confirmed)
  const [pages, setPages] = useState(settings.pages)
  const status = useAutosave({ confirmed, pages }, null, { blocked: 'дозвіл і ліміт сторінок Search Bot зберігаються лише кнопкою.' })
  useUnsavedWarning(status.state === 'manual')
  const errors = isPositiveInteger(pages, { max: 50 }) ? {} : { pages: 'Ліміт сторінок — ціле число від 1 до 50.' }

  async function save(event) {
    event.preventDefault()
    if (errors.pages) return failedAction(errors.pages)
    const result = await onSave({ user_confirmed: confirmed, pages: Number(pages), grant: settings.grant })
    if (!isFailedAction(result)) status.markSaved({ confirmed, pages })
    return result
  }

  return <ActionForm onSubmit={save} className="group-search-card" noValidate>
    <SaveState state={status.state} savedAt={status.savedAt} error={status.error} />
    <label className="group-search-check"><input type="checkbox" checked={confirmed}
      onChange={event => setConfirmed(event.target.checked)} />Я підтверджую дозвіл на автоматизацію Search Bot</label>
    <p>{settings.user_confirmed ? 'Підтвердження користувача збережено.' : 'Підтвердження користувача ще не збережено.'}</p>
    <label className="group-search-field">Ліміт сторінок на запит у новому запуску
      <input type="number" min="1" max="50" required value={pages} {...fieldProps(errors, 'pages', 'bot')}
        onChange={event => setPages(event.target.value)} />
      <FieldError errors={errors} field="pages" prefix="bot" />
    </label>
    <ActionButton className="group-search-primary" type="submit" disabled={busy}
      disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.']])}>Зберегти налаштування бота</ActionButton>
  </ActionForm>
}
