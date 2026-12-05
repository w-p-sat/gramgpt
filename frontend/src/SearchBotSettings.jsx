import ActionButton, { ActionForm } from './ActionButton'
import { useState } from 'react'

export default function SearchBotSettings({ settings, busy, onSave }) {
  const [confirmed, setConfirmed] = useState(settings.user_confirmed)
  const [pages, setPages] = useState(settings.pages)

  function save(event) {
    event.preventDefault()
    return onSave({ user_confirmed: confirmed, pages: Number(pages), grant: settings.grant })
  }

  return <ActionForm onSubmit={save} className="group-search-card">
    <label className="group-search-check"><input type="checkbox" checked={confirmed}
      onChange={event => setConfirmed(event.target.checked)} />Я підтверджую дозвіл на автоматизацію Search Bot</label>
    <p>{settings.user_confirmed ? 'Підтвердження користувача збережено.' : 'Підтвердження користувача ще не збережено.'}</p>
    <label className="group-search-field">Ліміт сторінок на запит у новому запуску
      <input type="number" min="1" max="50" required value={pages} onChange={event => setPages(event.target.value)} />
    </label>
    <ActionButton className="group-search-primary" type="submit" disabled={busy}>Зберегти налаштування бота</ActionButton>
  </ActionForm>
}
