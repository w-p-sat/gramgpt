import { useState } from 'react'
import ActionButton from './ActionButton'
import { dateLabel, route, useData } from './mailingData'
import { Card, Field } from './parserUi'
import { useStoredState } from './accountStatus'

const sources = { telegram: 'Telegram', web: 'Вебпошук', bot: 'SearchBot', catalogs: 'Каталоги', verification: 'Перевірка' }
const kinds = { launch: 'Запуски й зупинки', limit: 'Обмеження', quota: 'Квоти', error: 'Помилки', warning: 'Попередження', work: 'Робота' }
const categories = {
  started: 'Пошук створено', running: 'Запущено', paused: 'Призупинено', stopped: 'Зупинено', completed: 'Завершено',
  query_completed: 'Запит завершено', queries_dropped: 'Нерезультативні фрази прибрано з черги', queries_refilled: 'Додано нові фрази',
  account_unavailable: 'Акаунт недоступний', account_deselected: 'Акаунт прибрано з вибору парсера',
  account_reassigned: 'Запуск передано вибраному доступному акаунту', preset_changed: 'Пресет змінено, запуск завершено',
  rate_limit: 'Telegram обмежив запити', flood_wait: 'FloodWait', slow_mode: 'Повільний режим чату', web_resolved: 'Перевірено через веб',
  catalog_not_found: 'Публічне ім’я групи не знайдено', failed: 'Помилка', permanent: 'Невідновлювана помилка', timeout: 'Час очікування вичерпано',
  unauthorized: 'Потрібна авторизація', bot_page_limit: 'Досягнуто ліміту сторінок', bot_keyword_skipped: 'Слово пропущено',
  ok: 'Запит виконано', reserved: 'Запит зарезервовано', error: 'Помилка API', auth_error: 'API відхилив ключ', quota: 'Квоту вичерпано',
  rate_limited: 'Обмеження частоти запитів', gateway_timeout: 'Сервер не відповів вчасно', network_error: 'Помилка мережі',
  interrupted: 'Перервано під час перезапуску', configured: 'Налаштування збережено', found: 'Джерело знайдено', approve: 'Джерело погоджено',
  reject: 'Джерело відхилено', imported: 'Імпорт виконано', license_changed: 'Ліцензія змінилася', verification_queued: 'Перевірку поставлено в чергу',
  screened: 'Відсіяно посилання без файлу каталогу', unavailable: 'Джерело недоступне',
  bot_quota_refresh_required: 'Потрібна свіжа квота SearchBot', bot_reply_unrecognized: 'Відповідь SearchBot не розпізнано', bot_quota_exhausted: 'Квоту SearchBot вичерпано', service_limit: 'SearchBot обмежив доступ',
}
const scopes = { individual: 'лише цей акаунт', shared: 'кілька акаунтів', unknown: 'поширення не підтверджено' }

export default function ParserJournal({ request, active, revision, accounts }) {
  const [source, setSource] = useStoredState('groupSearch.journalSource', '')
  const [kind, setKind] = useStoredState('groupSearch.journalKind', '')
  const [offset, setOffset] = useState(0)
  const { data, error } = useData(request, active ? route('group-search/journal', { source, kind, offset }) : null, revision, 10000)
  const name = id => accounts.find(item => item.id === id)?.name ?? `№${id}`
  const change = setter => event => { setter(event.target.value); setOffset(0) }
  return <Card title="Журнал подій">
    <div className="group-search-filters">
      <Field label="Джерело подій"><select value={source} onChange={change(setSource)}><option value="">Усі джерела</option>
        {Object.entries(sources).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></Field>
      <Field label="Тип подій"><select value={kind} onChange={change(setKind)}><option value="">Усі типи</option>
        {Object.entries(kinds).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></Field>
    </div>
    {error && <p role="alert">{error}</p>}
    {data && !data.items.length && <p>Подій за цими умовами немає.</p>}
    {!!data?.items.length && <div className="group-search-table"><table>
      <thead><tr><th>Час</th><th>Джерело</th><th>Тип</th><th>Подія</th><th>Подробиці</th></tr></thead>
      <tbody>{data.items.map(row => <tr key={row.key}><td>{dateLabel(row.at)}</td><td>{sources[row.source]}</td>
        <td>{kinds[row.kind]}</td><td>{categories[row.category] ?? row.category}</td>
        <td>{[row.provider, row.account_id && `акаунт ${name(row.account_id)}`, row.run_id && `запуск №${row.run_id}`,
          row.position != null && row.category === 'query_completed' && `запит №${row.position + 1}`, row.detail,
          row.count != null && `посилань ${row.count}`, scopes[row.scope], row.until && `до ${dateLabel(row.until)}`]
          .filter(Boolean).join(' · ') || '—'}</td></tr>)}</tbody>
    </table></div>}
    <div className="group-search-row">
      <ActionButton type="button" disabled={!offset} disabledReason="Це найновіші події." onClick={() => setOffset(offset - 50)}>Новіші</ActionButton>
      <ActionButton type="button" disabled={!data?.more} disabledReason="Старіших подій немає." onClick={() => setOffset(offset + 50)}>Старіші</ActionButton>
    </div>
  </Card>
}
