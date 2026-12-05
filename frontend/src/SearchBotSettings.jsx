import { useState } from 'react'

function localInput(value) {
  if (!value) return ''
  const date = new Date(value)
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

export default function SearchBotSettings({ settings, actions, busy, onSave }) {
  const [confirmed, setConfirmed] = useState(settings.user_confirmed)
  const [pages, setPages] = useState(settings.pages)
  const [evidence, setEvidence] = useState(settings.grant?.evidence ?? '')
  const [until, setUntil] = useState(localInput(settings.grant?.valid_until))
  const [cost, setCost] = useState(settings.grant?.page_cost ?? {})
  const [searchCost, setSearchCost] = useState(settings.grant?.search_cost ?? {})
  const [initialize, setInitialize] = useState(settings.grant?.free_initialization ?? false)
  const [refresh, setRefresh] = useState(settings.grant?.free_quota_refresh ?? false)
  const hasGrant = Boolean(evidence.trim() || until || initialize || refresh
    || [...Object.values(cost), ...Object.values(searchCost)].some(value => value !== ''))

  function save(event) {
    event.preventDefault()
    onSave({
      user_confirmed: confirmed, pages: Number(pages),
      grant: hasGrant ? {
        evidence: evidence.trim(), valid_until: new Date(until).toISOString(), free_initialization: initialize,
        free_quota_refresh: refresh,
        page_cost: Object.fromEntries(Object.entries(cost).filter(([, value]) => value !== '')
          .map(([key, value]) => [key, Number(value)])),
        search_cost: Object.fromEntries(Object.entries(searchCost).filter(([, value]) => value !== '')
          .map(([key, value]) => [key, Number(value)])),
      } : null,
    })
  }

  return <form onSubmit={save} className="group-search-card">
    <label className="group-search-check"><input type="checkbox" checked={confirmed}
      onChange={event => setConfirmed(event.target.checked)} />Я підтверджую дозвіл на автоматизацію Search Bot</label>
    <p>{settings.user_confirmed ? 'Підтвердження користувача збережено.' : 'Підтвердження користувача ще не збережено.'}</p>
    <label className="group-search-field">Ліміт сторінок на запит у новому запуску
      <input type="number" min="1" max="50" required value={pages} onChange={event => setPages(event.target.value)} />
    </label>
    <fieldset>
      <legend>Умови сервісу для поточного запуску</legend>
      <p>Для пагінації програма автоматично читає залишок із кнопки My. Для пошуку й фільтра вкажіть підтверджені витрати.</p>
      <div className="group-search-row">
        <label className="group-search-field">HTTPS-джерело умов сервісу
          <input type="url" pattern="https://.+" value={evidence} required={hasGrant} onChange={event => setEvidence(event.target.value)} />
        </label>
        <label className="group-search-field">Умови чинні до
          <input type="datetime-local" value={until} required={hasGrant} onChange={event => setUntil(event.target.value)} />
        </label>
      </div>
      <div className="group-search-row">
        {Object.keys(actions).filter(key => key === 'query' || key === 'filter').map(key => <label key={key} className="group-search-field">
          {actions[key]} · максимум пошуків
          <input type="number" min="0" max="10" value={searchCost[key] ?? ''}
            onChange={event => setSearchCost(previous => ({ ...previous, [key]: event.target.value }))} />
        </label>)}
      </div>
      <div className="group-search-row">
        {Object.keys(actions).filter(key => key === 'query' || key === 'filter').map(key => <label key={key} className="group-search-field">
          {actions[key]} · максимум переглядів
          <input type="number" min="0" max="100" value={cost[key] ?? ''}
            onChange={event => setCost(previous => ({ ...previous, [key]: event.target.value }))} />
        </label>)}
      </div>
      <label className="group-search-check"><input type="checkbox" checked={initialize}
        onChange={event => setInitialize(event.target.checked)} />
        Умови дозволяють автоматичний Start без витрат і без попередньої відповіді My
      </label>
      <label className="group-search-check"><input type="checkbox" checked={refresh}
        onChange={event => setRefresh(event.target.checked)} />
        Умови дозволяють запитувати My для пошуку й фільтра без витрати квоти
      </label>
    </fieldset>
    <button className="group-search-primary" type="submit" disabled={busy}>Зберегти налаштування бота</button>
  </form>
}
