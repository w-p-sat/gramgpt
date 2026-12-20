import { useCallback, useState } from 'react'
import ActionButton from './ActionButton'
import { dateLabel, json, useData } from './mailingData'
import { useStoredState } from './accountStatus'

const pageSize = 25
const unknown = '__unknown__'
const categoryLabels = {
  confirmed: 'Підтверджені', manual_access: 'Ручна перевірка доступу', candidate: 'Кандидати',
  review: 'На розгляді', irrelevant: 'Нерелевантні', rejected: 'Відхилені',
}
const reasons = {
  target_match: 'Відповідає критеріям', target_kind: 'Інший тип спільноти',
  target_not_group: 'Бот або профіль', target_unavailable: 'Група недоступна', target_stop_word: 'Стоп-слово',
  target_language: 'Інша мова', target_country: 'Інша країна', target_members: 'Кількість поза діапазоном',
  target_keywords: 'Замало збігів', target_missing_evidence: 'Недостатньо даних',
  target_country_unknown: 'Країну не визначено', target_activity: 'Поза межами активності',
  target_rights: 'Типові права забороняють публікацію', target_rights_unknown: 'Типові права групи невідомі',
  target_account_rights: 'Акаунту перевірки заборонено публікувати', target_account_rights_unknown: 'Права акаунта невідомі: він не учасник групи',
  target_abroad_unconfirmed: 'Немає підтвердження роботи за кордоном',
  target_access_required: 'Потрібна ручна перевірка умов доступу',
  web_evidence_conflict: 'Вебджерела суперечать одне одному', web_evidence_insufficient: 'Недостатньо вебданих',
  telegram_bot: 'Бот', telegram_profile: 'Особистий профіль', telegram_broadcast_channel: 'Канал',
  legacy_no_verdict: 'Причина історичної перевірки невідома',
}
const quickFilters = [['Усі', Object.keys(categoryLabels)], ['Підтверджені', ['confirmed']], ['Ручна перевірка', ['manual_access']],
  ['Очікують', ['candidate', 'review']], ['Відхилені', ['irrelevant', 'rejected']]]
const sameValues = (left, right) => left.length === right.length && right.every(value => left.includes(value))
const facetLabels = { countries: 'Країна', cities: 'Місто', topics: 'Тематика', languages: 'Мова', sources: 'Джерело' }
const flagLabels = {
  public_access: 'Публічність', history_readable: 'Читання історії', text: 'Надсилання тексту',
  join_to_send: 'Вступ для надсилання', join_request: 'Заявка на вступ',
}
const states = { yes: 'Так', no: 'Ні', unknown: 'Невідомо' }
const defaults = { filters: { categories: ['confirmed'] }, sort: 'checked', direction: 'desc' }
const regionNames = new Intl.DisplayNames('uk', { type: 'region', fallback: 'code' })
const languageNames = new Intl.DisplayNames('uk', { type: 'language', fallback: 'code' })
const intervals = {
  members: ['Учасників від', 'Учасників до'],
  found: ['Знайдено від (UTC)', 'Знайдено до (UTC)'],
  checked: ['Перевірено від (UTC)', 'Перевірено до (UTC)'],
}

function facetLabel(key, value) {
  if (value === unknown) return 'Невідомо'
  if (key === 'countries' && /^[A-Z]{2}$/.test(value)) return regionNames.of(value)
  if (key === 'languages' && /^[a-z]{2,3}$/.test(value)) return languageNames.of(value)
  return value
}

function Field({ label, children }) {
  return <label className="group-search-field">{label}{children}</label>
}

function MultiSelect({ label, values = [], options, onChange, custom = false }) {
  const [customValue, setCustomValue] = useState('')
  function addValue() {
    const value = customValue.trim()
    if (value && !values.includes(value)) onChange([...values, value])
    setCustomValue('')
  }
  return <details className="group-target-picker">
    <summary>{label} · {values.length || 'Усі'}</summary>
    <div className="group-target-options">{Object.entries(options).map(([key, text]) =>
      <label key={key} className="group-search-check">
        <input type="checkbox" checked={values.includes(key)} onChange={event => {
          onChange(event.target.checked ? [...values, key] : values.filter(value => value !== key))
        }} />{text}
      </label>)}</div>
    {custom && <div className="group-search-row">
      <input aria-label="Інша назва міста" placeholder="Інше місто" value={customValue} maxLength={160}
        onChange={event => setCustomValue(event.target.value)} onKeyDown={event => {
          if (event.key === 'Enter') { event.preventDefault(); addValue() }
        }} />
      <ActionButton type="button" disabled={!customValue.trim()} onClick={addValue}>Додати місто</ActionButton>
    </div>}
  </details>
}

function readPresets(key) {
  try {
    const stored = JSON.parse(localStorage.getItem(key) || '[]')
    return Array.isArray(stored) ? stored : []
  } catch {
    return []
  }
}

function flag(value) { return value === true ? states.yes : value === false ? states.no : states.unknown }
function wordList(value) { return [...new Set(value.split(/[\n,]+/).map(word => word.trim()).filter(Boolean))] }

export default function GroupTargetCatalog({ presetId, presetName, request, rawRequest, perform, revision, busy, active, visible = true, onVerify }) {
  // Фільтри каталогу зберігаються для пресету: перехід між розділами й оновлення їх не скидають.
  const [query, setQuery] = useStoredState(`groupSearch.catalogQuery.${presetId}`, defaults)
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState([])
  const [scope, setScope] = useState('filtered')
  const [words, setWords] = useState(() => ({
    keywords: (query.filters.keywords ?? []).join('\n'), stop_words: (query.filters.stop_words ?? []).join('\n') }))
  const storageKey = `gramgpt.groupSearch.catalogFilters.${presetId}`
  const [presets, setPresets] = useState(() => readPresets(storageKey))
  const [presetNameInput, setPresetNameInput] = useState('')
  const [loaded, setLoaded] = useState('')
  const [storageError, setStorageError] = useState('')
  const base = `group-search/presets/${presetId}/catalog`
  const loadCatalog = useCallback((key, { signal }) => request(base + '/query', {
    ...json('POST', JSON.parse(key)), signal,
  }), [request, base])
  // Каталог поповнюють і вебпошук, і перевірка, тому відкрита вкладка оновлюється незалежно від пошуку Telegram.
  const { data, error } = useData(loadCatalog, visible ? JSON.stringify({ ...query, offset, limit: pageSize }) : null, revision, 20000)
  const [knownFacets, setKnownFacets] = useState({})
  const facets = data?.facets ?? knownFacets
  if (data?.facets && data.facets !== knownFacets) setKnownFacets(data.facets)

  function applyFilters(key, value) {
    setQuery(current => ({ ...current, filters: { ...current.filters, [key]: value } }))
    setOffset(0)
    setSelected([])
  }

  function replaceQuery(next) {
    setQuery(next)
    setWords({ keywords: (next.filters.keywords ?? []).join('\n'), stop_words: (next.filters.stop_words ?? []).join('\n') })
    setOffset(0)
    setSelected([])
  }

  function savePresets(next) {
    try {
      localStorage.setItem(storageKey, JSON.stringify(next))
      setPresets(next)
      setStorageError('')
      return true
    } catch {
      setStorageError('Не вдалося зберегти пресети фільтрів у цьому браузері.')
      return false
    }
  }

  function savePreset() {
    const name = presetNameInput.trim()
    if (!name) return
    const next = [...presets.filter(item => item.name !== name), { name, query }]
    if (savePresets(next)) setLoaded(name)
  }

  function download(format) {
    return perform(async () => {
      const response = await rawRequest(`${base}/export/${format}`, json('POST', { ...query, scope, selected }))
      if (response.status === 204) return 'За цими умовами немає груп для експорту.'
      const url = URL.createObjectURL(await response.blob())
      const link = document.createElement('a')
      link.href = url
      link.download = `telegram-groups.${format}`
      document.body.appendChild(link)
      link.click()
      link.remove()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
      return `Готово до завантаження ${format.toUpperCase()}.`
    })
  }

  return <div className="group-target-catalog">
    <div className="group-search-row"><h3>{presetName}</h3>{data && <span>Усього записів: {Object.values(data.counts).reduce((sum, value) => sum + value, 0)}</span>}</div>
    <div className="group-target-controls">
      <Field label="Пошук за назвою, username або посиланням"><input value={query.filters.search ?? ''} maxLength={160}
        placeholder="Назва, @username або https://t.me/…" onChange={event => applyFilters('search', event.target.value)} /></Field>
      <div className="group-search-row" role="group" aria-label="Швидкі фільтри каталогу">
        {quickFilters.map(([label, values]) => <ActionButton key={label} type="button" aria-pressed={sameValues(query.filters.categories, values)}
          onClick={() => applyFilters('categories', values)}>{label}{data && ` · ${values.reduce((sum, key) => sum + (data.counts[key] ?? 0), 0)}`}</ActionButton>)}
      </div>
    </div>
    <div className="group-target-controls">
      <MultiSelect label="Категорія записів" values={query.filters.categories} options={categoryLabels}
        onChange={value => applyFilters('categories', value.length ? value : ['confirmed'])} />
      <Field label="Сортування"><select value={query.sort} onChange={event => {
        setQuery({ ...query, sort: event.target.value })
        setOffset(0)
      }}>
        <option value="checked">Дата перевірки</option><option value="found">Дата знаходження</option>
        <option value="title">Назва</option><option value="members">Кількість учасників</option>
      </select></Field>
      <Field label="Напрям"><select value={query.direction} onChange={event => {
        setQuery({ ...query, direction: event.target.value })
        setOffset(0)
      }}>
        <option value="desc">За спаданням</option><option value="asc">За зростанням</option>
      </select></Field>
      <ActionButton type="button" onClick={() => { replaceQuery(defaults); setLoaded(''); setPresetNameInput('') }}>
        Скинути фільтри
      </ActionButton>
    </div>
    <details><summary>Розширені фільтри</summary>
      <div className="group-target-controls">
        {Object.entries(facetLabels).map(([key, label]) => {
          const options = [...new Set([...(facets[key] ?? []), ...(query.filters[key] ?? []), unknown])]
          return <MultiSelect key={key} label={label} custom={key === 'cities'}
            values={query.filters[key]} onChange={value => applyFilters(key, value)}
            options={Object.fromEntries(options.map(value => [value, facetLabel(key, value)]))} />
        })}
        {Object.entries(flagLabels).map(([key, label]) => <MultiSelect key={key} label={label} options={states}
          values={query.filters[key]} onChange={value => applyFilters(key, value)} />)}
        {Object.entries(intervals).map(([key, labels]) => labels.map((label, index) => {
          const field = key === 'members' ? (index ? 'max_members' : 'min_members') : `${key}_${index ? 'to' : 'from'}`
          return <Field key={field} label={label}><input type={key === 'members' ? 'number' : 'date'}
            min={key === 'members' ? 0 : undefined} value={query.filters[field] ?? ''}
            onChange={event => applyFilters(field, event.target.value === '' ? null
              : key === 'members' ? Number(event.target.value) : event.target.value)} /></Field>
        }))}
        {[['keywords', 'Ключові слова (будь-який збіг)'], ['stop_words', 'Стоп-слова (виключити збіги)']].map(([key, label]) =>
          <Field key={key} label={label}><textarea rows={2} placeholder="Через кому або з нового рядка"
            value={words[key]} onChange={event => {
              const value = event.target.value
              setWords({ ...words, [key]: value })
              applyFilters(key, wordList(value))
            }} /></Field>)}
      </div>
      <div className="group-target-controls">
        <Field label="Збережені фільтри"><select value={loaded} onChange={event => {
          const item = presets.find(entry => entry.name === event.target.value)
          setLoaded(event.target.value)
          setPresetNameInput(event.target.value)
          if (item) replaceQuery(item.query)
        }}><option value="">Вибрати пресет</option>
          {presets.map(item => <option key={item.name} value={item.name}>{item.name}</option>)}
        </select></Field>
        <Field label="Назва пресета фільтрів"><input value={presetNameInput} maxLength={100}
          onChange={event => setPresetNameInput(event.target.value)} /></Field>
        <ActionButton type="button" onClick={savePreset} disabled={!presetNameInput.trim()}>Зберегти фільтри</ActionButton>
        <ActionButton type="button" disabled={!loaded} onClick={() => {
          if (savePresets(presets.filter(item => item.name !== loaded))) { setLoaded(''); setPresetNameInput('') }
        }}>Прибрати пресет фільтрів</ActionButton>
      </div>
      {storageError && <p role="alert">{storageError}</p>}
    </details>
    <div className="group-target-controls">
      <span role="status">{data ? `Результатів: ${data.total} · Вибрано: ${selected.length}` : error ? 'Результати недоступні' : 'Завантаження…'}</span>
      <Field label="Обсяг експорту"><select value={scope} onChange={event => setScope(event.target.value)}>
        <option value="filtered">Усі відфільтровані</option><option value="selected">Лише вибрані</option>
        <option value="confirmed">Лише підтверджені з видачі</option>
      </select></Field>
      {['txt', 'csv'].map(format => <ActionButton type="button" key={format}
        disabled={busy || !data?.total || (scope === 'selected' && !selected.length)} onClick={() => download(format)}>
        Експорт {format.toUpperCase()}
      </ActionButton>)}
    </div>
    {error && <p role="alert">{error}</p>}
    {data && <>
      <div className="group-search-table"><table>
        <thead><tr><th>Вибір</th><th>Група</th><th>Категорія</th><th>Країна / місто</th><th>Тематика / мова</th>
          <th>Учасники</th><th>Джерела</th><th>Знайдено</th><th>Перевірено</th>
          <th>Публічність / членство</th><th>Читання</th><th>Текст / дозвіл на вакансії</th>
          <th>Вступ / заявка</th><th>Результат</th></tr></thead>
        <tbody>{data.items.map(item => <tr key={item.key}>
          <td><input type="checkbox" aria-label={`Вибрати ${item.username ? '@' + item.username : item.title || item.key}`}
            checked={selected.includes(item.key)} onChange={event => setSelected(current => event.target.checked
              ? [...current, item.key] : current.filter(key => key !== item.key))} /></td>
          <td>{item.username ? <a href={`https://t.me/${encodeURIComponent(item.username)}`} target="_blank" rel="noreferrer">
            {item.title || '@' + item.username}</a> : item.title || 'Знеособлений запис'}
            {item.username && item.title && <><br /><small>@{item.username}</small></>}</td>
          <td>{categoryLabels[item.category]}</td>
          <td>{item.country ? facetLabel('countries', item.country) : 'Невідомо'} / {item.cities.join(', ') || '—'}</td>
          <td>{item.topics.join(', ') || '—'} / {item.language ? facetLabel('languages', item.language) : '—'}</td>
          <td>{item.members ?? '—'}</td><td>{item.sources.join(', ') || '—'}</td>
          <td>{dateLabel(item.first_seen_at)}</td><td>{dateLabel(item.checked_at)}</td>
          <td>{flag(item.public_access)} / {flag(item.is_member)}</td><td>{flag(item.history_readable)}</td>
          <td>{flag(item.text)} / {item.publication ? 'Погоджено' : 'Не погоджено'}</td>
          <td>{flag(item.join_to_send)} / {flag(item.join_request)}</td>
          <td>{reasons[item.reason] ?? 'Історичний результат'}
            {item.username && ['candidate', 'review'].includes(item.category) && <ActionButton type="button"
              disabled={busy || active} onClick={() => onVerify(item.username)}>Перевірити</ActionButton>}</td>
        </tr>)}</tbody>
      </table></div>
      {!data.total && <p>За цими фільтрами немає записів.</p>}
      {(data.total > pageSize || offset > 0) && <div className="group-search-row">
        <ActionButton type="button" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - pageSize))}>Назад</ActionButton>
        <span>{data.items.length ? `${offset + 1}–${offset + data.items.length} із ${data.total}` : `Результатів: ${data.total}`}</span>
        <ActionButton type="button" disabled={offset + pageSize >= data.total} onClick={() => setOffset(offset + pageSize)}>Далі</ActionButton>
      </div>}
    </>}
  </div>
}
