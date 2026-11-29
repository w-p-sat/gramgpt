import { useState } from 'react'
import { dateLabel, json, route, useData } from './mailingData'

const root = 'group-search/web'
const labels = { running: 'Працює', stopped: 'Зупинено', paused: 'На паузі', ready: 'Готово',
  ok: 'Виконано', error: 'Помилка API', quota: 'Безкоштовна квота недоступна', reserved: 'Запит зарезервовано',
  rate_limited: 'Обмеження частоти запитів', interrupted: 'Перервано під час перезапуску' }
const fields = { topics: 'Теми', countries: 'Країни', cities: 'Міста', professions: 'Професії', keywords: 'Ключові слова' }

function EngineForm({ engine, save, busy, accountRequired, progress, checkUsage }) {
  const [enabled, setEnabled] = useState(engine.enabled)
  const [cap, setCap] = useState(engine.cap)
  const [key, setKey] = useState('')
  const [freeAccount, setFreeAccount] = useState(false)
  return <form onSubmit={event => {
    event.preventDefault()
    save(engine.id, { enabled, cap: Number(cap), key: key.trim() || null, free_account: freeAccount }, () => setKey(''))
  }}>
    <h3><a href={engine.terms} target="_blank" rel="noreferrer">{engine.name}</a></h3>
    <p>{labels[engine.status]} · Використано тут: {engine.used} · Залишок ліміту: {engine.remaining}
      {' · '}Вперше додано в каталог: {engine.new_groups} · {engine.period === 'month' ? 'місячний ліміт' : 'загальний ліміт'}</p>
    {progress && <p>Опрацьовано: {progress.processed} · Уже виконані раніше: {progress.cached}
      {' · '}Залишилося: {progress.remaining}
      {progress.interrupted > 0 && ' · Перервано: ' + progress.interrupted}
      {progress.current && <><br />Поточне або наступне слово: {progress.current}</>}
      {progress.remaining > 0 && engine.retry_after && engine.retry_after.slice(0, 4) !== '9999' &&
        <><br />Наступна спроба джерела: {dateLabel(engine.retry_after)}</>}</p>}
    <div className="group-search-row">
      <label><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} /> Увімкнути</label>
      <label className="group-search-field">Ліміт запитів<input type="number" required min={1} max={engine.maximum}
        value={cap} onChange={event => setCap(event.target.value)} /></label>
      {accountRequired && <>
        <label className="group-search-field">{engine.has_key ? 'Замінити збережений ключ' : 'API-ключ'}
          <input type="password" autoComplete="new-password" maxLength={512} value={key}
            onChange={event => setKey(event.target.value)} /></label>
        <label><input type="checkbox" checked={freeAccount} onChange={event => setFreeAccount(event.target.checked)} />
          {' '}Безкоштовний акаунт без платного балансу, способу оплати й автоматичних поповнень</label>
      </>}
      <button disabled={busy}>Зберегти джерело</button>
      {engine.id === 'tavily' && engine.has_key && <button type="button" disabled={busy} onClick={checkUsage}>
        Перевірити квоту
      </button>}
      {engine.has_key && <button type="button" disabled={busy} onClick={() => {
        save(engine.id, { enabled: false, cap: Number(cap), remove: true }, () => { setKey(''); setEnabled(false) })
      }}>Видалити ключ</button>}
    </div>
  </form>
}

export default function ParserWebSearch({ request, accounts }) {
  const [open, setOpen] = useState(false)
  const [edit, setEdit] = useState(null)
  const [revision, setRevision] = useState(0)
  const [offset, setOffset] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const settings = useData(request, open ? root + '/settings' : null, revision, 5000)
  const history = useData(request, open ? route(root + '/history', { offset }) : null, revision, 5000)
  const config = settings.data
  const form = edit ?? config?.options
  const update = (name, value) => setEdit(current => ({ ...(current ?? config.options), [name]: value }))

  async function send(path, method, data, after) {
    setBusy(true); setError('')
    try {
      await request(root + path, json(method, data))
      after?.()
      setRevision(value => value + 1)
    } catch (failure) { setError(failure.message) }
    finally { setBusy(false) }
  }

  return <details onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Вебпошук Telegram-груп</summary>
    {(error || settings.error || history.error) && <p role="alert">{error || settings.error || history.error}</p>}
    {config && form && <>
      <strong>{labels[config.state]}</strong>
      <p>Наступний цикл: {config.next_at ? dateLabel(config.next_at) : config.cycle_active
        ? 'після завершення поточного циклу' : 'ще не заплановано'}</p>
      <div className="group-search-row">
        <button type="button" disabled={busy || config.state === 'running' || !config.engines.some(engine => engine.enabled)}
          onClick={() => send('/control/start', 'POST', {})}>Запустити</button>
        <button type="button" disabled={busy || config.state !== 'running'}
          onClick={() => send('/control/pause', 'POST', {})}>Пауза</button>
        <button type="button" disabled={busy || config.state === 'stopped'}
          onClick={() => send('/control/stop', 'POST', {})}>Зупинити</button>
      </div>
      <form onSubmit={event => {
        event.preventDefault()
        send('/settings', 'PUT', { ...form, minutes: Number(form.minutes),
          verification_account: Number(form.verification_account) || null }, () => setEdit(null))
      }}>
        <div className="group-search-filters">
          {Object.entries(fields).map(([key, label]) => <label key={key} className="group-search-field">{label}
            <textarea maxLength={key === 'keywords' ? 500000 : 12000} rows={2} placeholder="Одне значення на рядок" value={form[key]}
              onChange={event => update(key, event.target.value)} /></label>)}
          <label className="group-search-field">Список ключових слів TXT або CSV<input type="file" accept=".txt,.csv,text/plain,text/csv"
            onChange={async event => {
              const file = event.target.files[0]
              if (!file) return
              if (file.size > 1000000) { setError('Розмір файлу ключових слів обмежений 1 МБ.'); return }
              try {
                const data = await file.text()
                if (data.length > 500000) { setError('Список ключових слів перевищує 500 000 символів.'); return }
                setError(''); update('keywords', data)
              } catch { setError('Не вдалося прочитати файл ключових слів.') }
            }} /></label>
          <label className="group-search-field">Інтервал у хвилинах<input type="number" min={15} max={43200} required
            value={form.minutes} onChange={event => update('minutes', event.target.value)} /></label>
          <label className="group-search-field">Акаунт для підтвердження груп<select value={form.verification_account ?? ''}
            onChange={event => update('verification_account', event.target.value)}>
            <option value="">Перевірку вимкнено</option>
            {accounts.filter(account => account.enabled).map(account => <option key={account.id} value={account.id}>
              {account.name || '#' + account.id}</option>)}
          </select></label>
        </div>
        <button disabled={busy || !edit}>Зберегти розклад і запити</button>
      </form>
      <p>Common Crawl шукає точні URL у вебархіві. Для додавання груп потрібен акаунт і дозвіл на перевірку через координатор.
        {' · '}Очікують підтвердження: {config.pending}</p>
      {config.engines.map(engine => <EngineForm key={engine.id} engine={engine} busy={busy} accountRequired={!config.keyless.includes(engine.id)}
        progress={config.progress?.[engine.id]} checkUsage={() => send('/engine/tavily/usage', 'POST', {})}
        save={(id, data, after) => send('/engine/' + id, 'PUT', data, after)} />)}
      <ul>{Object.entries(config.unavailable).map(([name, reason]) => <li key={name}>{name} · {reason}</li>)}</ul>
    </>}
    <h3>Історія вебпошуку</h3>
    <div className="group-search-table"><table>
      <thead><tr><th>Час</th><th>Джерело</th><th>Запит або випуск архіву</th><th>Результат</th><th>Кандидати</th><th>Нові групи</th></tr></thead>
      <tbody>{history.data?.items.map(item => <tr key={item.id}><td>{dateLabel(item.at)}</td>
        <td>{config?.engines.find(engine => engine.id === item.provider)?.name ?? item.provider}</td>
        <td>{item.query}</td><td>{labels[item.status]}</td><td>{item.count}</td><td>{item.new_groups}</td></tr>)}</tbody>
    </table></div>
    <div className="group-search-row">
      <button type="button" disabled={!offset} onClick={() => setOffset(value => value - 25)}>Назад</button>
      <button type="button" disabled={history.data?.items.length !== 25} onClick={() => setOffset(value => value + 25)}>Далі</button>
    </div>
  </details>
}
