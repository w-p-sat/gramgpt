import { why } from './uiState'
import { FieldError, SaveState } from './StatusBadge'
import { readDraft, useDraftSnapshot } from './uiHooks'
import { undoableDelete } from './undo'
import { fieldProps, focusFirstInvalid, hasErrors, isPositiveInteger, summary as errorSummary, validate } from './validation'
import ActionButton from './ActionButton'
import { actionFetch as fetch, cancelledAction, failedAction } from './buttonActions'
import AccountPicker from './AccountPicker'
import GroupTargetCatalog from './GroupTargetCatalog'
import SearchBotSettings from './SearchBotSettings'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { dateLabel, json, route, useData } from './mailingData'
import './groupSearch.css'
import ParserJournal from './ParserJournal'
import ParserOverview from './ParserOverview'
import { Card, Check, Field, HealthList, Modal, Pager, StatusPill, pageSize } from './parserUi'
import { botErrorText, botStatus, catalogStatus, nativeStatus, overallStatus, verificationState, webStatus } from './parserStatus'
import { useStoredState } from './accountStatus'
import ParserSources from './ParserSources'
import ParserWebSearch, { CandidateVerification, WebHistory } from './ParserWebSearch'

const targetDefaults = { categories: '', keywords: '', stop_words: '', languages: '', countries: '', cities: '',
  professions: '', minimum_matches: 1, rights: [], account_rights: false, verify_writing: false, providers: {}, minutes: 60,
  telegram_search: 'contacts', catalog_search: false }
const targetLists = [['keywords', 'Ключові слова'], ['stop_words', 'Стоп-слова'], ['languages', 'Коди мов'],
  ['countries', 'Країни'], ['cities', 'Міста'], ['professions', 'Професії']]
const lines = text => text.split(/\r?\n/).map(value => value.trim()).filter(Boolean)

function editTarget(target) {
  if (!target) return targetDefaults
  return { ...targetDefaults, ...target,
    ...Object.fromEntries(targetLists.map(([key]) => [key, (target[key] ?? []).join('\n')])),
    categories: Object.entries(target.categories ?? {}).map(([name, values]) => [name, ...values].join(' | ')).join('\n'),
  }
}

function targetPayload(draft) {
  return { ...draft, minimum_matches: Number(draft.minimum_matches), minutes: Number(draft.minutes),
    ...Object.fromEntries(targetLists.map(([key]) => [key, lines(draft[key])])),
    categories: Object.fromEntries(lines(draft.categories).map(line => {
      const [name, ...terms] = line.split('|').map(value => value.trim()).filter(Boolean)
      return [name, terms.length ? terms : [name]]
    })),
    providers: Object.fromEntries(Object.entries(draft.providers).map(([name, cap]) => [name, Number(cap)])),
  }
}

const botActions = {
  start: 'Ініціалізація діалогу', query: 'Пошукова фраза', filter: 'Застосування фільтра груп', next: 'Наступна сторінка',
}
const root = 'group-search'

function TelegramLoad({ data }) {
  const [seconds, setSeconds] = useState(0)
  useEffect(() => {
    if (!data) return
    const deadline = Date.now() + data.cooldown_seconds * 1000
    const update = () => setSeconds(Math.max(0, Math.ceil((deadline - Date.now()) / 1000)))
    update()
    if (!data.cooldown_seconds) return
    const timer = setInterval(update, 1000)
    return () => clearInterval(timer)
  }, [data])
  if (!data) return null
  const time = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map(value => String(value).padStart(2, '0')).join(':')
  const lanes = { native: 'Пошук', verification: 'Перевірка', bot: 'Search Bot',
    parser_read: 'Читання джерел', recovery: 'Відновлення', group_search: 'Пошук' }
  return <dl className="group-search-metrics">
    <div><dt>Telegram · пошукових запитів/хв за останні 5 завершених хвилин</dt>
      <dd>{data.rpc_per_minute}</dd>
      {Object.entries(data.by_lane).map(([key, value]) => <small key={key}>{lanes[key] ?? key} · {value}{' '}</small>)}
      {data.session_calls_per_minute > 0 && <small>Службові виклики підключення · {data.session_calls_per_minute}</small>}
    </div>
    <div><dt>Мінімальний інтервал між запитами парсера</dt><dd>{data.global_interval_seconds} с</dd></div>
    {data.cooldown_until && <div><dt>Пауза Telegram для пошукових акаунтів</dt>
      <dd>{time} · до {dateLabel(data.cooldown_until)}</dd></div>}
  </dl>
}
const strategyLabels = { running: 'Виконується', waiting: 'Очікує нових даних', paused: 'На паузі', idle: 'Не запущено' }
const templateStates = { active: 'Активний', exploring: 'Тестується', retired: 'Вимкнено як нерезультативний',
  retest: 'Повторна перевірка' }
const sourceStates = { ready: 'Готове', running: 'Виконується', error: 'Помилка, пауза до повтору', local_quota: 'Ліміт вичерпано',
  low_yield: 'Низька результативність', disabled: 'Вимкнено', unavailable: 'Недоступне' }
const reasonLabels = { telegram_broadcast_channel: 'Канал, не група', target_country: 'Інша країна',
  target_keywords: 'Немає ключових слів', target_stop_word: 'Стоп-слово', telegram_username_unavailable: 'Ім’я недоступне',
  target_members: 'Кількість учасників', telegram_profile: 'Профіль, не група', target_country_unknown: 'Країну не визначено' }
const localInput = value => value ? new Date(value.getTime() - value.getTimezoneOffset() * 60000).toISOString().slice(0, 16) : ''

function ParserInsights({ request, revision, presetId, verification, active }) {
  const [since, setSince] = useState(() => localInput(new Date(Date.now() - 86400000)))
  const [until, setUntil] = useState('')
  const query = { since: since ? new Date(since).toISOString() : undefined, until: until ? new Date(until).toISOString() : undefined }
  const { data } = useData(request, active ? route(`${root}/presets/${presetId}/insights`, query) : null, revision, 30000)
  if (!data) return null
  const { growth, native, strategy, sources, health } = data
  const problems = health.filter(item => item.level !== 'info')
  return <Card title={`Самодіагностика й аналітика · ${problems.length ? `проблем: ${problems.length}` : 'проблем не виявлено'}`}>
    <HealthList items={health} checkedAt={data.checked_at} />
    <div className="group-search-row">
      <Field label="Період з"><input type="datetime-local" value={since} onChange={event => setSince(event.target.value)} /></Field>
      <Field label="по"><input type="datetime-local" value={until} onChange={event => setUntil(event.target.value)} /></Field>
    </div>
    <dl className="group-search-metrics">
      <div><dt>Нові цільові групи</dt><dd>{growth.m15} · {growth.h1} · {growth.h24}</dd><small>за 15 хв · 1 год · 24 год</small></div>
      <div><dt>За вибраний період</dt><dd>{growth.period ?? '—'}</dd><small>{growth.period_per_hour ?? '—'} груп/год</small></div>
      <div><dt>Цільовий каталог</dt><dd>{growth.total}</dd>
        <small>{growth.last_entered_at ? `останнє поповнення ${dateLabel(growth.last_entered_at)}` : 'нових поповнень ще немає'}</small></div>
      <div><dt>Пошукові фрази за годину</dt><dd>{native.h1.phrases}</dd>
        <small>{native.h1.productive} результативних · {native.h1.empty} без результату · {native.h1.confirmed_new} нових груп</small></div>
      <div><dt>Фрази за період</dt><dd>{native.period.phrases}</dd>
        <small>{native.period.productive} результативних · {native.period.empty} без результату · {native.period.confirmed_new} нових груп</small></div>
      <div><dt>Стратегія пошуку</dt><dd>{strategyLabels[strategy.state] ?? strategy.state}</dd>
        <small>{strategy.remaining} у черзі · {strategy.skipped_repeats} повторів пропущено · {strategy.dropped} нерезультативних прибрано</small></div>
      <div><dt>Шаблони</dt><dd>{strategy.active} · {strategy.exploring} · {strategy.retired}</dd>
        <small>активні · тестуються · вимкнені після {strategy.retire_after} спроб без нових груп</small></div>
      <div><dt>Запити Telegram/хв</dt><dd>{data.load.rpc_per_minute}</dd>
        <small>пошук {data.load.by_lane.native ?? 0} · перевірка {data.load.by_lane.verification ?? 0} · службові {data.load.session_calls_per_minute}</small></div>
      {verification && <div><dt>Черга перевірки</dt><dd>{verification.queued}</dd>
        <small>{verification.eligible_queued} готові · акаунти {verification.accounts?.active ?? 0} активні, {verification.accounts?.waiting ?? 0} очікують, {verification.accounts?.restricted ?? 0} обмежені</small></div>}
    </dl>
    {strategy.learned_terms.length > 0 && <p>Слова, вивчені з підтверджених груп: {strategy.learned_terms.join(', ')}</p>}
    <div className="group-search-table"><table>
      <thead><tr><th>Шаблон</th><th>Спроб</th><th>Нових груп</th><th>Оцінка</th><th>Стан</th></tr></thead>
      <tbody>{strategy.templates.map(row => <tr key={row.template}><td>{row.template}</td><td>{row.tries}</td>
        <td>{row.new_groups}</td><td>{row.score}</td><td>{templateStates[row.state] ?? row.state}</td></tr>)}</tbody>
    </table></div>
    <div className="group-search-table"><table>
      <thead><tr><th>Джерело</th><th>Стан</th><th>Залишок</th><th>Знайдено</th><th>Дублікати</th><th>Перевірено</th><th>Нові цільові</th><th>Помилки</th></tr></thead>
      <tbody>{sources.items.map(item => <tr key={item.id}><td>{item.name}</td>
        <td>{sourceStates[item.status] ?? item.status}{item.next_retry_at && item.status !== 'ready' ? ` · до ${dateLabel(item.next_retry_at)}` : ''}</td>
        <td>{item.remaining ?? '—'}</td><td>{item.found_candidates ?? 0}</td><td>{item.duplicates ?? 0}</td>
        <td>{item.verified_groups ?? 0}</td><td>{item.confirmed_new ?? 0}</td><td>{item.errors ?? 0}</td></tr>)}</tbody>
    </table></div>
    {verification?.reasons && <p>Чому групи не потрапляють до каталогу: {Object.entries(verification.reasons)
      .sort((left, right) => right[1] - left[1]).slice(0, 6)
      .map(([key, value]) => `${reasonLabels[key] ?? key} · ${value}`).join('; ')}
      {verification.unconfirmed ? `; потребують даних · ${verification.unconfirmed}` : ''}</p>}
  </Card>
}
const defaults = {
  kinds: ['group', 'supergroup'], limit: 20, open_only: true, available_only: true, check_rights: true,
  language: '', geography: '', title: '', description: '', stop_words: '', min_members: '', max_members: '', max_slow_mode: '', min_online: '',
}
const labels = {
  group: 'Група', supergroup: 'Супергрупа', channel: 'Канал', open: 'Типові права дозволяють текст', limited: 'Частково обмежений',
  closed: 'Публікацію обмежено', review: 'Потребує перевірки', unavailable: 'Недоступний', running: 'Виконується',
  paused: 'На паузі', stopped: 'Зупинено', disabled: 'Вимкнено', completed: 'Завершено', started: 'Пошук створено',
  ready: 'Готовий', waiting: 'Очікує виконання',
  query_completed: 'Запит завершено', queries_dropped: 'Нерезультативні фрази прибрано з черги', account_unavailable: 'Акаунт недоступний', account_deselected: 'Акаунт прибрано з вибору парсера', preset_changed: 'Пресет змінено: запуск завершено, наступний візьме нові налаштування', account_reassigned: 'Запуск передано вибраному доступному акаунту', rate_limit: 'Telegram обмежив запити',
  web_resolved: 'Перевірено через веб',
  catalog_not_found: 'Публічне ім’я групи не знайдено',
  failed: 'Помилка', timeout: 'Час очікування вичерпано', unauthorized: 'Потрібна авторизація',
  available: 'Доступний', connected: 'Підключено', uk: 'Українська', ru: 'Російська',
  found: 'Знайдено', new: 'Нові', duplicates: 'Дублікати', errors: 'Помилки',
  text: 'Текст', photo: 'Фото', video: 'Відео', document: 'Документи', link_previews: 'Прев’ю посилань',
}
const known = value => value == null ? 'Невідомо' : value
const right = value => value == null ? 'Невідомо' : value ? 'Дозволено' : 'Заборонено'
const displayStatus = key => labels[key] ?? 'Невідомо'
const telegramDeadline = until => until
  ? `${new Date(until).toLocaleString('uk-UA', { timeZone: 'Europe/Kyiv' })} за Києвом` : 'невідомого часу'
const botCooldown = until => `Telegram обмежив дії до ${telegramDeadline(until)}. Курсор бота збережено.`
const canUseAccount = account => account?.enabled && account.status === 'connected'
  && ['available', 'unknown', undefined].includes(account.availability?.state)
const counts = [['found', 'Знайдено'], ['new', 'Нові'], ['open', 'Типові права дозволяють текст'], ['closed', 'Публікацію обмежено'],
  ['review', 'Статус доступу невідомий'], ['duplicates', 'Дублікати'], ['errors', 'Помилки']]
const summaryCounts = [['completed', 'Виконано ключових запитів'], ['unique', 'Унікальні знайдені групи'],
  ['duplicates', 'Дублікати'], ['targets', 'Цільові групи'], ['rejected', 'Відхилено'], ['queued', 'Передано на перевірку']]
const numericFilters = ['min_members', 'max_members', 'max_slow_mode', 'min_online', 'limit']


const tabs = [['overview', 'Огляд'], ['presets', 'Пресети'], ['sources', 'Джерела'], ['verification', 'Перевірка'],
  ['catalog', 'Каталог груп'], ['journal', 'Журнал']]
const pickerTitles = { native_accounts: 'Акаунти для внутрішнього пошуку Telegram', verification_accounts: 'Акаунти для перевірки груп',
  bot_accounts: 'Акаунти для пошуку через SearchBot' }
const untouched = Symbol('untouched')

function Rights({ rights }) {
  return <dl className="group-search-metrics">{Object.entries(rights ?? {}).map(([key, value]) =>
    <div key={key}><dt>{displayStatus(key)}</dt><dd>{right(value)}</dd></div>)}</dl>
}

// Акаунти вкладки «Перевірка»: власний вибір, максимум одночасно активних і стан кожного акаунта перевірки.
function VerificationAccounts({ request, revision, period, options, accounts, active, onPick, onSaved }) {
  const [scope, setScope] = useState('selected')
  const [offset, setOffset] = useState(0)
  const [limit, setLimit] = useState(null)
  const [feedback, setFeedback] = useState(null)
  const [saving, setSaving] = useState(false)
  const stats = useData(request, active ? route(root + '/web/verification/accounts', scope === 'all'
    ? { period, all_accounts: true } : { period }) : null, revision, 5000)
  const [expanded, setExpanded] = useState(null)
  const saved = options?.verification_concurrency ?? null
  const draft = limit ?? (saved == null ? '' : String(saved))
  const chosen = options?.verification_accounts ?? (options?.verification_account ? [options.verification_account] : [])
  const rows = stats.data && (scope === 'all' ? stats.data : stats.data.filter(row => chosen.includes(row.id)))
  const page = Math.min(offset, Math.max(0, Math.ceil((rows?.length ?? 0) / pageSize) - 1) * pageSize)
  const value = draft === '' ? null : Number(draft)
  const invalid = value != null && (!Number.isInteger(value) || value < 1 || value > 100)
  const count = text => text == null ? '—' : text
  async function save() {
    setSaving(true); setFeedback(null)
    try {
      await request(root + '/web/settings', json('PUT', { verification_concurrency: value }))
      setLimit(null)
      setFeedback({ text: value == null ? 'Обмеження знято: працюють усі вибрані акаунти.'
        : `Збережено: не більше ${value} одночасно активних акаунтів. Черга не змінилася.` })
      onSaved()
    } catch (error) {
      setFeedback({ error: true, text: error.message })
      return failedAction(error)
    } finally { setSaving(false) }
  }
  return <Card title="Акаунти перевірки">
    <div className="group-search-row">
      <ActionButton type="button" disabled={!options} disabledReason="Налаштування ще завантажуються." onClick={onPick}>Вибрати акаунти для перевірки</ActionButton>
      <span>Вибрано {chosen.length} · Підключено {accounts.filter(item => item.status === 'connected').length}</span>
      {rows && <span>Активні зараз {rows.filter(row => row.selected && row.task_kind === 'verification').length}</span>}
    </div>
    <div className="group-search-row">
      <label>Максимальна кількість одночасно активних акаунтів
        <input type="number" min="1" max="100" value={draft} placeholder="Усі вибрані"
          aria-invalid={invalid} onChange={event => setLimit(event.target.value)} /></label>
      <ActionButton type="button" disabled={!options || saving || invalid || value === saved}
        disabledReason={invalid ? 'Вкажіть ціле число від 1 до 100 або залиште поле порожнім.' : 'Змін немає: значення вже збережено.'}
        onClick={save}>Зберегти максимум</ActionButton>
    </div>
    <p>Зміна максимуму або вибору не очищає чергу: незавершені кандидати знятих акаунтів повертаються до черги.
      Акаунт з обмеженням Telegram зберігає свої кандидати до завершення обмеження.</p>
    {feedback && <p role={feedback.error ? 'alert' : 'status'}>{feedback.text}</p>}
    <div className="group-search-row" role="group" aria-label="Акаунти перевірки в таблиці">
      {[['selected', 'Вибрані акаунти'], ['all', 'Усі акаунти']].map(([key, label]) =>
        <ActionButton key={key} type="button" aria-pressed={scope === key}
          onClick={() => { setScope(key); setOffset(0) }}>{label}</ActionButton>)}
    </div>
    {stats.error && <p role="alert">{stats.error}</p>}
    {rows && !rows.length && <p>{scope === 'all' ? 'Немає підключених акаунтів.'
      : 'Для перевірки не вибрано жодного акаунта. Натисніть «Вибрати акаунти для перевірки».'}</p>}
    {!!rows?.length && <div className="group-search-table"><table>
      <thead><tr><th>Акаунт</th><th>Стан</th><th>Призначено</th><th>Виконано перевірок</th><th>У черзі</th>
        <th>Підтверджено</th><th>Відхилено</th><th>Ручна перевірка</th><th>Помилки</th><th>Обмеження</th><th>Деталі</th></tr></thead>
      <tbody>{rows.slice(page, page + pageSize).flatMap(row => [<tr key={row.id} data-account={row.id}>
        <td>{row.name || accounts.find(item => item.id === row.id)?.name || `#${row.id}`}
          {scope === 'all' && <small className="block">{row.selected ? 'Вибрано для перевірки' : 'Не вибрано'}</small>}</td>
        <td>{displayStatus(row.state)}</td>
        <td>{row.assigned}</td><td>{row.completed}</td><td>{row.pending_tasks ?? 0}</td>
        <td>{count(row.confirmed_groups)}</td><td>{count(row.rejected_groups)}</td><td>{count(row.manual_groups)}</td>
        <td>{row.errors}</td>
        <td>{row.retry_at && !row.recovery_pending ? `до ${dateLabel(row.retry_at)}` : row.recovery_pending ? 'Очікує перевірки доступності'
          : row.limits ? `За період ${row.limits}` : '—'}</td>
        <td><ActionButton type="button" aria-expanded={expanded === row.id}
          onClick={() => setExpanded(expanded === row.id ? null : row.id)}>{expanded === row.id ? 'Згорнути' : 'Докладно'}</ActionButton></td>
      </tr>, expanded === row.id && <tr key={`${row.id}-details`}><td colSpan={11}>
        {[`Завдання: ${{ bot_history: 'історія бота', bot_search: 'пошук через бота', verification: 'перевірка кандидата',
          native_search: 'внутрішній пошук' }[row.task_kind] ?? 'немає активного'}`,
        `Причина очікування: ${row.idle_reason ?? { rate_limit: 'обмеження частоти Telegram', flood_wait: 'обмеження Telegram для акаунта',
          slow_mode: 'повільний режим чату' }[row.restriction_reason] ?? 'немає'}`,
        `Наступна дозволена операція: ${row.recovery_pending ? 'після перевірки доступності'
          : row.retry_at ? telegramDeadline(row.retry_at) : row.next_operation_at ? dateLabel(row.next_operation_at) : 'без обмежень'}`,
        row.last_limited_at && `Останнє обмеження: ${dateLabel(row.last_limited_at)}`].filter(Boolean).map(text => <div key={text}>{text}</div>)}
      </td></tr>])}</tbody>
    </table></div>}
    <Pager offset={page} total={rows?.length ?? 0} setOffset={setOffset} />
  </Card>
}

export default function GroupSearchPage({ apiUrl }) {
  const [legacyAccount, setLegacyAccount] = useState(() => Number(localStorage.getItem('gramgpt.groupSearch.account')) || 0)
  const [showAccounts, setShowAccounts] = useState(null)
  // Незбережені зміни редактора пресетів відновлюються з локальної чернетки.
  const [editorDraft] = useState(() => readDraft('groupSearch.editor')?.value ?? {})
  const [queries, setQueries] = useState(editorDraft.queries ?? '')
  const [filters, setFilters] = useState(() => ({ ...defaults, ...editorDraft.filters }))
  const [revision, setRevision] = useState(0)
  const [message, setMessage] = useState(null)
  // Відгук кнопок блоку «Керування пошуком» показується поруч із ними.
  const [controlMessage, setControlMessage] = useState(null)
  const [busy, setBusy] = useState(false)
  const [view, setView] = useState('open')
  const [search, setSearch] = useState('')
  const [sort, setSort] = useState('recent')
  const [offset, setOffset] = useState(0)
  const [historyOffset, setHistoryOffset] = useState(0)
  const [ids, setIds] = useState([])
  const [all, setAll] = useState(false)
  const [focus, setFocus] = useState(null)
  const [preset, setPreset] = useState(editorDraft.preset ?? 0)
  const [presetName, setPresetName] = useState(editorDraft.presetName ?? '')
  const [interval, setInterval] = useState(editorDraft.interval ?? '')
  const [presetTouched, setPresetTouched] = useState(false)
  const [hiddenPresets, setHiddenPresets] = useState([])
  const [catalogFilters, setCatalogFilters] = useState({ q: '', topic: '' })
  const [catalogOffset, setCatalogOffset] = useState(0)
  const [targetDraft, setTargetDraft] = useState(() => ({ ...targetDefaults, ...editorDraft.targetDraft }))
  const editor = useDraftSnapshot('groupSearch.editor', { preset, presetName, interval, queries, filters, targetDraft })
  // Вибір джерел наступного запуску й вкладка переживають перехід між розділами та перезавантаження.
  const [tab, setTab] = useStoredState('groupSearch.tab', 'overview')
  const shown = tabs.some(([key]) => key === tab) ? tab : 'overview'
  const [launch, setLaunch] = useStoredState('groupSearch.launch', { native: true, web: true, catalogs: true })
  const [botEnabled, setBotEnabled] = useStoredState('groupSearch.botEnabled', false)
  const [botHistoryAllowed, setBotHistoryAllowed] = useStoredState('groupSearch.botHistoryAllowed', false)
  const [botFeedback, setBotFeedback] = useState(null)
  const [botRepeat, setBotRepeat] = useState(null)
  const [botDetailsAccount, setBotDetailsAccount] = useState(null)
  const [botExportFeedback, setBotExportFeedback] = useState(null)
  const rawRequest = useCallback(async (path, options) => {
    const sourceRequest = path.startsWith(root + '/sources/') || path.startsWith(root + '/web/')
    let response
    try {
      response = await fetch(`${apiUrl}/api/${path}`, options)
    } catch (error) {
      if (sourceRequest && error.name !== 'AbortError') {
        throw new Error('Не вдалося підключитися до сервера GramGPT для пошуку джерел.')
      }
      throw error
    }
    if (!response.ok) {
      const data = await response.json().catch(() => null)
      if (sourceRequest && response.status === 404 && data?.detail === 'Not Found') {
        throw new Error('Запущений сервер GramGPT не обслуговує API пошуку джерел. Перезапустіть GramGPT.')
      }
      if (sourceRequest && response.status >= 500) {
        throw new Error(`Сервер GramGPT повернув помилку пошуку джерел (HTTP ${response.status}).`)
      }
      throw new Error(typeof data?.detail === 'string' ? data.detail : 'Сервер відхилив операцію. Перевірте поля й стан пошуку.')
    }
    return response
  }, [apiUrl])
  const request = useCallback(async (path, options) => {
    const response = await rawRequest(path, options)
    return response.status === 204 ? null : response.json()
  }, [rawRequest])
  const reload = () => setRevision(value => value + 1)
  const accounts = useData(request, 'accounts', revision)
  const coordinator = useData(request, 'coordinator/status', revision, 3000)
  const webSettings = useData(request, root + '/web/settings', revision, 5000)
  const sourceSettings = useData(request, root + '/sources/settings', revision, 15000)
  const [statisticsPeriod, setStatisticsPeriod] = useStoredState('groupSearch.period', '24h')
  const verificationStatus = useData(request, route(root + '/web/verification', { period: statisticsPeriod }), revision, 5000)
  const load = useData(request, root + '/telegram-load', revision, 5000)
  // За замовчуванням таблиця показує лише акаунти, вибрані для внутрішнього пошуку.
  const [accountScope, setAccountScope] = useState('selected')
  const accountStats = useData(request, shown === 'sources' ? route(root + '/web/verification/accounts', accountScope === 'all'
    ? { period: statisticsPeriod, all_accounts: true } : { period: statisticsPeriod, pool: 'native' }) : null, revision, 5000)
  const fallbackAccount = legacyAccount || webSettings.data?.options?.verification_account
  const selectedAccounts = webSettings.data?.options?.verification_accounts ?? (fallbackAccount ? [fallbackAccount] : [])
  const nativeAccounts = webSettings.data?.options?.native_accounts ?? selectedAccounts
  // Фільтр на клієнті прибирає зняті акаунти одразу, ще до наступної відповіді статистики.
  const accountRows = accountStats.data && (accountScope === 'all' ? accountStats.data
    : accountStats.data.filter(row => nativeAccounts.includes(row.id)))
  const [accountStatsOffset, setAccountStatsOffset] = useState(0)
  const accountPage = Math.min(accountStatsOffset, Math.max(0, Math.ceil((accountRows?.length ?? 0) / pageSize) - 1) * pageSize)
  const botAccount = webSettings.data?.options?.bot_account ?? webSettings.data?.options?.verification_account
  const botAccounts = webSettings.data?.options?.bot_accounts ?? (botAccount ? [botAccount] : [])
  const botDetail = botAccounts.includes(botDetailsAccount) ? botDetailsAccount : botAccounts[0]
  const account = nativeAccounts[0] ?? 0
  const activePreset = webSettings.data?.options?.preset_id
  const targetCatalog = useData(request, activePreset ? route(`${root}/presets/${activePreset}/catalog`, {
    view: 'confirmed', limit: 1,
  }) : null, revision, 15000)
  const latest = useData(request, activePreset ? route(root + '/runs', { preset_id: activePreset, limit: 1 })
    : root + '/runs?limit=1', revision, 5000)
  const summary = useData(request, activePreset ? `${root}/presets/${activePreset}/search-summary` : null, revision, 5000)
  const bot = useData(request, route(root + '/web/bot', { account_id: botDetail }), revision, 5000)
  const botPoolState = useData(request, botAccounts.length ? root + '/web/bot/accounts' : null, revision, 5000)
  const botSettingsPath = route('web/bot/settings', { account_id: botDetail })
  const botSettings = useData(request, root + '/' + botSettingsPath, revision)
  const botHistory = useData(request, route(root + '/web/bot/history', { account_id: botDetail }), revision, 5000)
  const run = latest.data?.[0]
  const progress = summary.data
  const searchStatus = activePreset ? progress?.status : run?.status
  const running = searchStatus === 'running'
  const active = running || searchStatus === 'paused'
  const datasetRevision = `${revision}:${run?.id}:${progress?.completed ?? run?.position}:${searchStatus}`
  const localCatalog = shown === 'catalog' && !activePreset
  const catalog = useData(request, localCatalog ? route(root + '/catalog', {
    ...catalogFilters, language: filters.language, country: filters.geography, min_members: filters.min_members,
    max_members: filters.max_members, offset: catalogOffset, limit: pageSize,
  }) : null, datasetRevision, 5000)
  const catalogStats = useData(request, localCatalog ? root + '/catalog/stats' : null, revision, 5000)
  const catalogUnfiltered = ![catalogFilters.q, catalogFilters.topic, filters.language, filters.geography,
    filters.min_members, filters.max_members].some(value => value != null && String(value).trim())
  const groups = useData(request, shown === 'catalog' ? route(root + '/groups', { view, q: search, sort, offset }) : null, datasetRevision)
  const history = useData(request, shown === 'journal' ? route(root + '/runs', { offset: historyOffset, limit: pageSize }) : null, datasetRevision)
  const events = useData(request, run ? `${root}/runs/${run.id}/events` : null, revision, active ? 5000 : 0)
  const presets = useData(request, root + '/presets', revision)
  const detail = useData(request, focus ? `${root}/groups/${focus}` : null, revision)
  const accountInfo = accounts.data?.find(item => item.id === account)
  const queryList = queries.split(/\r?\n/).map(value => value.trim()).filter(Boolean)
  const presetErrors = validate([
    ['presetName', !presetName.trim(), 'Введіть назву пресету.'],
    ['interval', interval !== '' && !isPositiveInteger(interval, { min: 60, max: 43200 }),
      'Розклад — ціле число від 60 до 43200 хвилин; залиште поле порожнім, щоб не запускати пошук за розкладом.'],
  ])
  const shownPresetErrors = presetTouched ? presetErrors : {}
  const serverReady = coordinator.data?.running && coordinator.data?.automation?.enabled && !coordinator.data?.paused
  const canStart = canUseAccount(accountInfo)
  const chosen = { ids, all_filtered: all, q: search, view }
  const [hiddenGroups, setHiddenGroups] = useState([])
  const shownGroups = hiddenGroups === 'all' ? [] : (groups.data?.items ?? []).filter(row => !hiddenGroups.includes(row.id))
  const selected = all ? groups.data?.total ?? 0 : ids.length
  const updateFilter = (key, value) => {
    setFilters(current => ({ ...current, [key]: value }))
    setCatalogOffset(0)
  }
  const resetSelection = () => { setIds([]); setAll(false); setOffset(0) }
  const chooseAccounts = async ids => {
    await request(root + '/web/settings', json('PUT', {
      [showAccounts]: ids,
    }))
    if (showAccounts === 'native_accounts') {
      const primary = ids[0] ?? 0
      setLegacyAccount(primary)
      localStorage.setItem('gramgpt.groupSearch.account', String(primary))
    }
    reload()
  }

  function options() {
    return { account_id: account, queries: queryList, filters: {
      ...filters, ...Object.fromEntries(numericFilters
        .map(key => [key, filters[key] === '' || filters[key] == null ? null : Number(filters[key])])),
    } }
  }
  async function perform(operation, setFeedback = setMessage) {
    if (busy) return cancelledAction
    setBusy(true); setFeedback(null)
    try { setFeedback({ text: await operation() }) }
    catch (error) { setFeedback({ error: true, text: error.message }); return failedAction(error) }
    finally { setBusy(false); reload() }
  }
  function send(path, data = {}, method = 'POST') {
    return request(root + '/' + path, json(method, data))
  }
  async function launchPreset() {
    const result = await send(`presets/${activePreset}/run?coordinated=true&continuous=true`)
    if (result?.waiting_reason === 'no_new_queries') {
      throw new Error('Пошук не запущено: для активного пресету не залишилося нових пошукових фраз — усі допустимі фрази вже виконано '
        + `(повторів пропущено: ${result.skipped_queries ?? 0}, відсіяно фільтрами пресету: ${result.filtered_queries ?? 0}). `
        + 'Пошук продовжиться автоматично: результативні фрази повторюються через 7 днів після виконання, нові фрази формуються зі знайдених груп.')
    }
    return result?.id ? `Пошук запущено: запуск №${result.id}, акаунт №${result.account_id}.` : 'Пошук запущено.'
  }
  function botPayload(saved) {
    return {
      authorized: true, check_permissions: true, pages: saved?.page_limit ?? botSettings.data?.pages ?? 10,
      repeat: botRepeat ?? saved?.repeat ?? false,
    }
  }
  function refreshBot() {
    return perform(async () => {
      const { accounts: rows } = await send('web/bot/refresh')
      const text = { queued: 'запит My передано координатору', searching: 'пошук триває, квота оновлюється автоматично',
        fresh: 'квоту щойно перевірено' }
      return rows.map(row => `№${row.account_id} · ${row.detail ?? text[row.state]}`).join(' · ')
    }, setBotFeedback)
  }
  function controlBot(action) {
    return perform(async () => {
      const start = action === 'start'
      if (start) {
        const state = await request('coordinator/status')
        if (!state.automation.enabled || state.automation.emergency_stopped) {
          throw new Error('Для запуску Search Bot потрібна увімкнена автоматизація координатора.')
        }
        if (!state.running) throw new Error('Запустіть координатор у вкладці «Джерела».')
      }
      const result = await send(`web/bot/${action}`, start ? botPayload(bot.data) : {})
      if (result.accounts) {
        const messages = result.accounts.map(row => `№${row.account_id} · ${row.error ?? `запуск №${row.id}`}`)
        if (!result.id) throw new Error(messages.join(' · '))
        return messages.join(' · ')
      }
      return start ? `Запуск №${result.id} передано координатору.`
        : action === 'pause' ? 'Пошук через бота призупинено.' : 'Пошук через бота зупинено.'
    }, setBotFeedback)
  }
  function controlSearch(action) {
    return perform(async () => {
      const cfg = await request(root + '/web/settings')
      const target = cfg?.options?.target
      if (!activePreset || !target) throw new Error('Застосуйте пошуковий пресет.')
      const webEnabled = cfg.engines.some(engine => engine.enabled && engine.id in target.providers)
        && (action !== 'start' || launch.web)
      const native = target.telegram_search !== 'disabled' && (action !== 'start' || launch.native)
      const catalogs = target.catalog_search && (action !== 'start' || launch.catalogs)
      const verifies = Boolean(cfg.options.verification_account)
      const turnOn = action === 'start' || action === 'resume'
      const savedBot = turnOn && (verifies || cfg.options.bot_account) ? await request(root + '/web/bot').catch(() => null) : null
      const resumeHistory = action === 'resume' && botHistoryAllowed && botHistory.data?.state === 'paused'
      const savedGrant = savedBot?.schedule
      const resumeBot = turnOn && (action === 'resume' || botEnabled) && savedBot?.state === 'paused' && (savedBot.user_confirmed
        || savedGrant?.confirmed && Date.parse(savedGrant.valid_until) > Date.now())
      const coordinatorState = turnOn ? await request('coordinator/status').catch(() => null) : null
      if (coordinatorState?.automation.emergency_stopped) throw new Error('Автоматизацію заблоковано аварійною зупинкою.')
      async function prepareCoordinator() {
        if (!turnOn) return
        let current = coordinatorState ?? await request('coordinator/status')
        const { automation } = current
        if (automation.emergency_stopped) throw new Error('Пошук Telegram заблоковано аварійною зупинкою.')
        if (!automation.enabled) {
          await request('coordinator/automation', json('PUT', { enabled: true }))
        }
        if (!current.running) current = await request('coordinator/start', { method: 'POST' })
        if (current.paused) {
          if (current.paused_until && Date.parse(current.paused_until) > Date.now()) {
            throw new Error(botCooldown(current.paused_until))
          }
          await request('coordinator/resume', { method: 'POST' })
        }
      }
      if (action === 'start' && !(native || verifies || botEnabled || webEnabled || catalogs)) {
        throw new Error('Виберіть хоча б одне джерело наступного запуску.')
      }
      const coordinatorReady = turnOn && (native || verifies || botEnabled || resumeBot || resumeHistory)
        ? prepareCoordinator() : Promise.resolve()
      const operations = []
      if (native || !turnOn) operations.push(coordinatorReady.then(async () => {
        const runs = await request(route(root + '/runs', { preset_id: activePreset, active_only: true, limit: 50 }))
        if (action === 'resume' && !runs.some(run => run.status === 'paused')) return untouched
        if (turnOn && !runs.length) return send(`presets/${activePreset}/run?coordinated=true&continuous=true`)
        const changes = await Promise.allSettled(runs
          .filter(run => action === 'stop' || run.status === (turnOn ? 'paused' : 'running'))
          .map(run => send(`runs/${run.id}/${turnOn ? 'resume' : action}`)))
        const errors = changes.filter(result => result.status === 'rejected').map(result => result.reason.message)
        if (errors.length) throw new Error(errors.join(' · '))
      }))
      if (action === 'resume' ? cfg.state === 'paused' : turnOn ? webEnabled : cfg.state !== 'stopped') {
        operations.push(send(`web/control/${action === 'resume' ? 'start' : action}`))
      }
      if (action === 'start' && catalogs) operations.push(send('sources/control/start'))
      if (action === 'resume') operations.push(request(root + '/sources/settings').then(({ state }) =>
        state === 'paused' ? send('sources/control/start') : untouched))
      if (!turnOn) operations.push(request(root + '/sources/settings').then(catalogs =>
        catalogs.state !== 'stopped' ? send(`sources/control/${action}`) : null))
      if (action === 'start' && botEnabled && botAccounts.length || resumeBot) operations.push(coordinatorReady.then(async () => {
        const result = await send('web/bot/start', botPayload(savedBot))
        const errors = result.accounts?.filter(row => row.error).map(row => `№${row.account_id} · ${row.error}`)
        if (errors?.length) throw new Error(errors.join(' · '))
      }))
      if (!turnOn) operations.push(send(`web/bot/${action}`))
      if (resumeHistory) operations.push(coordinatorReady.then(() =>
        send(route('web/bot/history/start', { account_id: botDetail }), { authorized: true })))
      if (!turnOn) operations.push(request(root + '/web/bot/history').then(({ state }) =>
        ['running', 'paused'].includes(state) ? send(`web/bot/history/${action}`) : null))
      if (verifies || !turnOn) operations.push(coordinatorReady.then(async () => {
        const { state } = await request(root + '/web/verification')
        const next = action === 'start' ? { stopped: 'start', paused: 'resume' }[state] : action === 'resume' ? { paused: 'resume' }[state]
          : action === 'pause' && state === 'running' || action === 'stop' && state !== 'stopped' ? action : null
        if (!next) return untouched
        await send(`web/verification/${next}`)
      }))
      const results = await Promise.allSettled(operations)
      const failures = results.filter(result => result.status === 'rejected')
      if (failures.length) {
        const message = [...new Set(failures.map(result => result.reason.message))].join(' · ')
        if (failures.length === results.length) throw new Error(message)
        return `Доступні джерела оновлено. ${message}`
      }
      if (action === 'resume' && results.every(result => result.value === untouched)) {
        return 'Немає призупинених процесів. Щоб почати пошук, натисніть «Запустити».'
      }
      if (results.some(result => result.value?.waiting_reason === 'no_new_queries')) {
        return 'Внутрішній пошук очікує нових допустимих запитів.'
      }
      return 'Стан пошуку оновлено.'
    })
  }
  function enableCoordinator() {
    const enable = !coordinator.data.automation.enabled
    if (!window.confirm(enable ? 'Увімкнути спільну автоматизацію та координатор GramGPT? Інші погоджені завдання також можуть виконуватися.'
      : 'Запустити спільний координатор GramGPT?')) return
    return perform(async () => {
      if (enable) await request('coordinator/automation', json('PUT', { enabled: true }))
      await request('coordinator/start', { method: 'POST' })
      return 'Координатор запущено.'
    })
  }
  function batch(action) {
    if (['clear', 'delete'].includes(action) && !window.confirm(action === 'clear'
      ? 'Очистити всю локальну базу знайдених груп? Протягом 7 секунд дію можна скасувати.'
      : 'Видалити вибрані записи з локальної бази? Протягом 7 секунд дію можна скасувати.')) return cancelledAction
    if (['clear', 'delete'].includes(action)) {
      // Видалення з локальної бази виконується після відліку, щоб випадкову дію можна було скасувати.
      const payload = { ...chosen, account_id: account || null, confirmed: true }
      const previous = { ids, all }
      undoableDelete({
        title: action === 'clear' ? 'Локальну базу груп очищено' : `Вибрані записи видалено${all ? ' (усі за фільтром)' : `: ${ids.length}`}`,
        apply: () => {
          setHiddenGroups(action === 'clear' || all ? 'all' : ids)
          resetSelection()
        },
        restore: () => {
          setHiddenGroups([])
          setIds(previous.ids)
          setAll(previous.all)
        },
        commit: () => send('batch/' + action, payload),
        done: () => { setHiddenGroups([]); setRevision(value => value + 1) },
      })
      return
    }
    return perform(async () => {
      const result = await send('batch/' + action, { ...chosen, account_id: account || null, confirmed: true })
      if (action !== 'recheck') resetSelection()
      return action === 'recheck' ? 'Перевірку прав додано до черги.' : `Записів оброблено: ${result.count}.`
    })
  }
  function exportData(format, scope) {
    return perform(async () => {
      if (format === 'txt' || format === 'copy') {
        const exportView = scope === 'filtered' || scope === 'chosen' ? view : scope
        const q = scope === 'all' ? '' : search
        const names = new Set()
        const picked = scope === 'chosen' && !all ? new Set(ids) : null
        const limit = 100
        let offset = 0
        while (true) {
          const page = await request(route(root + '/groups', { view: exportView, q, sort, limit, offset }))
          for (const row of page.items) {
            const name = row.username?.toLowerCase()
            if (name && /^[a-z0-9_]{1,32}$/.test(name) && (!picked || picked.has(row.id))) names.add(name)
          }
          offset += page.items.length
          if (offset >= page.total || page.items.length < limit) break
        }
        if (!names.size) return 'Немає публічних імен для експорту.'
        const content = Array.from(names, name => `@${name}\n`).join('')
        if (format === 'copy') {
          await navigator.clipboard.writeText(content)
          return `Скопійовано публічних імен · ${names.size}`
        }
        const url = URL.createObjectURL(new Blob([content], { type: 'text/plain;charset=utf-8' }))
        const link = document.createElement('a')
        link.href = url
        link.download = 'telegram-groups.txt'
        document.body.appendChild(link)
        link.click()
        link.remove()
        setTimeout(() => URL.revokeObjectURL(url), 1000)
        return `Експортовано публічних імен · ${names.size}`
      }
      const selection = scope === 'chosen' ? chosen : {
        ...chosen, all_filtered: true, view: scope === 'filtered' ? view : scope, q: scope === 'filtered' ? search : '',
      }
      if (selection.view === 'open') selection.confirmed_only = true
      const response = await rawRequest(`${root}/export/${format}`, json('POST', selection))
      const url = URL.createObjectURL(await response.blob())
      const anchor = document.createElement('a')
      anchor.href = url; anchor.download = `telegram-groups.${format}`; anchor.click()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
      return 'Експорт підготовлено.'
    })
  }
  const [exportScope, setExportScope] = useState('open')
  const presetRestored = useRef(editorDraft.preset !== undefined)
  useEffect(() => {
    // Без незбереженої чернетки редактор відкриває останній вибраний пресет, інакше — застосований.
    if (presetRestored.current || !presets.data || !webSettings.data) return
    presetRestored.current = true
    const stored = Number(localStorage.getItem('gramgpt.groupSearch.preset')) || 0
    const id = [stored, activePreset].find(value => value && presets.data.some(item => item.id === value))
    if (id && !preset) selectPreset(id)
  })
  function selectPreset(id) {
    // Вибір пресету в редакторі переживає перехід між розділами й перезавантаження сторінки.
    if (id) localStorage.setItem('gramgpt.groupSearch.preset', String(id))
    else localStorage.removeItem('gramgpt.groupSearch.preset')
    editor.clear()
    setPresetTouched(false)
    const value = presets.data?.find(item => item.id === id)
    setPreset(id); setPresetName(value?.name ?? ''); setInterval(value?.interval_minutes ?? '')
    setTargetDraft(editTarget(value?.target))
    if (value) {
      if (value.account_id && webSettings.data?.options?.verification_accounts == null) {
        setLegacyAccount(value.account_id)
        localStorage.setItem('gramgpt.groupSearch.account', String(value.account_id))
      }
      setQueries(value.queries.join('\n')); setFilters({ ...defaults, ...value.filters })
      setView(value.filters.open_only ? 'open' : 'all'); resetSelection()
    } else {
      setQueries(''); setFilters(defaults); resetSelection()
    }
  }
  const updateTarget = (key, value) => setTargetDraft(current => ({ ...current, [key]: value }))
  async function importKeywords(event) {
    const file = event.target.files?.[0]
    if (!file) return
    try {
      if (file.size > 256000) throw new Error('Файл ключових слів завеликий.')
      const imported = lines((await file.text()).replace(/^\uFEFF/, '')).map(line => {
        if (!file.name.toLowerCase().endsWith('.csv')) return line
        return line.match(/^"((?:[^"]|"")*)"|^([^,;]+)/)?.slice(1).find(value => value != null)?.replaceAll('""', '"').trim() ?? ''
      }).filter(word => word && !/^(keywords?|ключове слово|ключові слова)$/i.test(word))
      setTargetDraft(current => ({ ...current, keywords: [...new Set([...lines(current.keywords), ...imported])].join('\n') }))
    } catch (error) { setMessage({ error: true, text: error.message }) }
    finally { event.target.value = '' }
  }
  function savePreset(copy = false) {
    setPresetTouched(true)
    if (hasErrors(presetErrors)) {
      focusFirstInvalid()
      return failedAction(errorSummary(presetErrors))
    }
    if (interval && !window.confirm('Увімкнути пошук за розкладом для цього акаунта?')) return cancelledAction
    return perform(async () => {
      const target = targetPayload(targetDraft)
      if (!target.keywords.length && !Object.keys(target.categories).length) target.keywords = queryList
      const generated = [...new Set([...target.keywords, ...Object.values(target.categories).flat()])]
        .filter(word => word.length >= 2 && word.length <= 160).slice(0, 100)
      const name = copy && presets.data?.some(item => item.name === presetName.trim())
        ? `${presetName.trim().slice(0, 105)} (копія)` : presetName
      const data = { ...options(), account_id: account || null, queries: queryList.length ? queryList : generated,
        target, name, interval_minutes: Number(interval) || null }
      const result = await send(preset && !copy ? `presets/${preset}` : 'presets', data, preset && !copy ? 'PUT' : 'POST')
      setPreset(result.id); setPresetName(result.name)
      editor.clear()
      setPresetTouched(false)
      return 'Пресет збережено.'
    })
  }
  const fields = [['language', 'Мова'], ['geography', 'Географічна тематика'], ['min_members', 'Мін. учасників'],
    ['max_members', 'Макс. учасників'], ['title', 'Слова в назві'], ['description', 'Слова в описі'],
    ['stop_words', 'Стоп-слова через кому'], ['limit', 'Результатів на запит'], ['max_slow_mode', 'Макс. Slow Mode, с'],
    ['min_online', 'Мін. учасників онлайн']]
  const startOfDay = new Date(load.data?.server_time ?? 0).setHours(0, 0, 0, 0)
  const tenMinutes = Math.floor(Date.parse(load.data?.server_time ?? 0) / 600000) * 600000
  const since = useMemo(() => statisticsPeriod === 'all' ? null
    : new Date(statisticsPeriod === 'today' ? startOfDay : tenMinutes - 86400000).toISOString(), [statisticsPeriod, startOfDay, tenMinutes])
  const insights = useData(request, shown === 'overview' && activePreset && load.data
    ? route(`${root}/presets/${activePreset}/insights`, { since }) : null, revision, 30000)
  const floodUntil = load.data?.cooldown_until
  const target = webSettings.data?.options?.target
  const states = { native: nativeStatus(progress, floodUntil), web: webStatus(webSettings.data), bot: botStatus(bot.data, floodUntil),
    catalogs: catalogStatus(sourceSettings.data), verification: verificationState(verificationStatus.data) }
  const webDone = Object.values(webSettings.data?.progress ?? {}).reduce((sum, item) => sum + item.processed + item.cached, 0)
  const webLeft = Object.values(webSettings.data?.progress ?? {}).reduce((sum, item) => sum + item.remaining, 0)
  const processes = [
    { key: 'native', name: 'Telegram', ...states.native, progress: progress ? `${progress.completed} із ${progress.total} фраз` : 'Запусків ще не було' },
    { key: 'web', name: 'Вебпошук', ...states.web, progress: `${webDone} виконано · ${webLeft} у черзі` },
    { key: 'bot', name: 'SearchBot', ...states.bot, progress: bot.data?.id ? `${bot.data.position} із ${bot.data.queries} фраз` : 'Запусків ще не було' },
    { key: 'catalogs', name: 'Каталоги', ...states.catalogs, progress: `Джерел увімкнено: ${sourceSettings.data?.providers?.length ?? 0}` },
    { key: 'verification', name: 'Перевірка', ...states.verification,
      progress: `${verificationStatus.data?.processed ?? 0} перевірено · ${verificationStatus.data?.queued ?? 0} у черзі` },
  ]
  const raw = [searchStatus, webSettings.data?.state, bot.data?.state, sourceSettings.data?.state, verificationStatus.data?.state]
  const anyRunning = raw.includes('running')
  const anyPaused = raw.includes('paused')
  const noPreset = activePreset ? null : 'Спочатку застосуйте пресет.'
  const launchSources = [
    { key: 'native', label: 'Telegram', checked: launch.native, reason: noPreset ?? (target?.telegram_search === 'disabled' ? 'Вимкнено в пресеті' : null) },
    { key: 'web', label: 'Вебпошук', checked: launch.web, reason: noPreset ?? (webSettings.data?.engines.some(engine => engine.enabled
      && engine.id in (target?.providers ?? {})) ? null : 'Немає ввімкнених джерел пресету') },
    { key: 'bot', label: 'SearchBot', checked: botEnabled, reason: noPreset ?? (botAccounts.length ? null : 'Не вибрано акаунтів бота') },
    { key: 'catalogs', label: 'Каталоги', checked: launch.catalogs, reason: noPreset ?? (target?.catalog_search ? null : 'Вимкнено в пресеті') },
  ]
  const openTab = key => setTab(key)
  function openProcess(key) {
    setTab(key === 'verification' ? 'verification' : 'sources')
    if (key !== 'verification') setTimeout(() => document.getElementById(`parser-source-${key}`)?.scrollIntoView({ block: 'start' }), 50)
  }
  function applyPreset(id) {
    return perform(async () => {
      if (activePreset && id !== activePreset && anyRunning && (await Promise.all([
        `${root}/presets/${activePreset}/search-summary`, root + '/web/settings', root + '/web/bot', root + '/sources/settings',
        root + '/web/verification'].map(path => request(path)))).some(state => (state?.status ?? state?.state) === 'running')) {
        // Стан на екрані може відставати на кілька секунд, тому заборону підтверджує свіжа відповідь сервера.
        throw new Error(`Зараз працює пресет «${webSettings.data.options.preset_name ?? '—'}». Одночасно активний лише один пресет: `
          + 'натисніть «Пауза» або «Зупинити», потім змініть його. Налаштування поточного запуску не змінено.')
      }
      await send(`web/preset/${id}`)
      return 'Пресет застосовано.'
    })
  }
  const textArea = (key, label, rows = 3) => <Field label={label}><textarea rows={rows} value={targetDraft[key]}
    onChange={event => updateTarget(key, event.target.value)} /></Field>
  const filterField = key => {
    const label = fields.find(([name]) => name === key)[1]
    return <Field key={key} label={label}>
      {key === 'language' ? <select value={filters.language ?? ''} onChange={event => updateFilter(key, event.target.value)}>
        <option value="">Усі</option><option value="uk">Українська</option><option value="ru">Російська</option>
      </select> : <input type={numericFilters.includes(key) ? 'number' : 'text'}
        value={filters[key] ?? ''} onChange={event => updateFilter(key, event.target.value)} />}
    </Field>
  }
  const visiblePresets = presets.data?.filter(item => !hiddenPresets.includes(item.id)) ?? []
  return <div className="group-search">
    <div role="tablist" aria-label="Вкладки парсера груп" className="group-search-tabs">
      {tabs.map(([key, label]) => <button key={key} type="button" role="tab" aria-selected={shown === key}
        onClick={() => openTab(key)}>{label}</button>)}
    </div>
    {message?.text && <p role={message.error ? 'alert' : 'status'}>{message.text}</p>}
    {[accounts, coordinator, webSettings, latest, summary, presets].map((result, index) =>
      result.error && <p key={index} role="alert">{result.error}</p>)}

    <div role="tabpanel" aria-label="Огляд" hidden={shown !== 'overview'}>
      <ParserOverview presets={visiblePresets} activePreset={activePreset} busy={busy} onApply={applyPreset}
        onEdit={id => { if (id && id !== preset && editor.state !== 'draft') selectPreset(id); openTab('presets') }}
        sources={launchSources} onToggle={(key, on) => key === 'bot' ? setBotEnabled(on) : setLaunch(current => ({ ...current, [key]: on }))}
        pickers={[
          { key: 'native', label: `Акаунти Telegram-пошуку · ${nativeAccounts.length}`, ready: Boolean(webSettings.data),
            open: () => setShowAccounts('native_accounts') },
          { key: 'verification', label: `Акаунти перевірки · ${selectedAccounts.length}`, ready: Boolean(webSettings.data),
            open: () => setShowAccounts('verification_accounts') },
        ]}
        controls={[
          { action: 'start', label: 'Запустити', reason: noPreset },
          { action: 'pause', label: 'Пауза', reason: noPreset ?? (anyRunning ? null : 'Жоден процес зараз не запущено.') },
          { action: 'resume', label: 'Продовжити', reason: noPreset ?? (anyPaused ? null : 'Немає призупинених процесів.') },
          { action: 'stop', label: 'Зупинити', reason: noPreset ?? (anyRunning || anyPaused ? null : 'Усі процеси вже зупинено.') },
        ]} onControl={controlSearch}
        period={statisticsPeriod} onPeriod={setStatisticsPeriod}
        cards={[
          { label: 'У каталозі', value: targetCatalog.data?.counts?.confirmed ?? '—', note: 'підтверджені групи пресету за весь час' },
          { label: 'У черзі перевірки', value: verificationStatus.data?.queued ?? '—', note: `готові до перевірки: ${verificationStatus.data?.eligible_queued ?? 0}` },
          { label: 'Нові унікальні групи', value: verificationStatus.data?.found ?? '—', note: 'кандидати всіх джерел за період' },
          { label: 'Нові підтверджені групи', value: (statisticsPeriod === 'all' ? insights.data?.growth.total : insights.data?.growth.period) ?? '—',
            note: 'додано до каталогу пресету за період' },
          { label: 'Запитів за хвилину', value: load.data?.rpc_per_minute ?? '—', note: 'Telegram, середнє за 5 хв' },
          { label: 'Перевірок за хвилину', value: verificationStatus.data?.rate_per_minute ?? '—', note: 'середнє за 5 хв' },
        ]}
        processes={processes} overall={overallStatus(processes)} onOpen={openProcess} floods={load.data?.floods ?? []}
        alerts={(insights.data?.health ?? []).filter(item => item.level !== 'info')} />
    </div>

    <div role="tabpanel" aria-label="Пресети" hidden={shown !== 'presets'}>
      <div className="group-search-presets">
        <Card title="Пошукові пресети">
          <ActionButton type="button" onClick={() => selectPreset(0)}>Створити новий пресет</ActionButton>
          <ul className="group-search-preset-list">{visiblePresets.map(item => <li key={item.id} data-edited={item.id === preset}>
            <strong>{item.name}</strong>
            <small>{item.id === activePreset ? 'Застосовано' : 'Не застосовано'}{item.id === preset && ' · редагується'}</small>
            <div className="group-search-row">
              <ActionButton type="button" aria-label={`Редагувати ${item.name}`} disabled={item.id === preset} disabledReason="Пресет уже відкрито в редакторі."
                onClick={() => selectPreset(item.id)}>Редагувати</ActionButton>
              <ActionButton type="button" aria-label={`Застосувати ${item.name}`} disabled={busy} onClick={() => applyPreset(item.id)}>Застосувати</ActionButton>
            </div></li>)}
            {!visiblePresets.length && <li>Збережених пресетів немає.</li>}</ul>
          <p>Одночасно працює лише один застосований пресет. Збереження змінює налаштування, але не запускає пошук.</p>
        </Card>
        <Card title={preset ? `Редагування: ${presetName || '—'}` : 'Новий пресет'}>
          <Field label="Редагувати пресет"><select value={preset} onChange={event => selectPreset(Number(event.target.value))}>
            <option value={0}>Новий пресет</option>
            {visiblePresets.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select></Field>
          <fieldset><legend>Основні налаштування</legend><div className="group-search-filters">
            <Field label="Назва пресету"><input value={presetName} maxLength={120} {...fieldProps(shownPresetErrors, 'presetName', 'preset')}
              onChange={event => { setPresetTouched(true); setPresetName(event.target.value) }} />
              <FieldError errors={shownPresetErrors} field="presetName" prefix="preset" /></Field>
            <Field label="Імпортувати ключові слова"><input type="file" accept=".csv,.txt" onChange={importKeywords} /></Field>
            <Field label="Один запит на рядок"><textarea rows={8} value={queries} maxLength={16100}
              placeholder={'Робота за кордоном\nВакансії у Швейцарії'} onChange={event => setQueries(event.target.value)} />
              <small>Запитів: {new Set(queryList.map(value => value.replace(/\s+/g, ' ').toLocaleLowerCase('uk'))).size}</small></Field>
            {textArea('keywords', 'Ключові слова', 8)}
          </div></fieldset>
          <fieldset><legend>Географія та мови</legend><div className="group-search-filters">
            {textArea('countries', 'Країни')}{textArea('cities', 'Міста')}{textArea('languages', 'Коди мов')}
            {['geography', 'language'].map(filterField)}
          </div></fieldset>
          <fieldset><legend>Категорії</legend><div className="group-search-filters">
            <Field label="Категорії та синоніми"><textarea rows={5} value={targetDraft.categories}
              placeholder="Категорія | фраза | інша фраза" onChange={event => updateTarget('categories', event.target.value)} /></Field>
            {textArea('professions', 'Професії', 5)}
            <Field label="Мінімум збігів фраз"><input type="number" min={1} max={20} value={targetDraft.minimum_matches}
              onChange={event => updateTarget('minimum_matches', event.target.value)} /></Field>
          </div><p>Додавайте значення з нового рядка. У категорії відокремлюйте назву й пошукові фрази знаком |.</p></fieldset>
          <fieldset><legend>Виключення</legend><div className="group-search-filters">
            {textArea('stop_words', 'Стоп-слова')}{filterField('stop_words')}
          </div></fieldset>
          <fieldset><legend>Критерії перевірки</legend>
            <div className="group-search-row">{['group', 'supergroup', 'channel'].map(kind =>
              <Check key={kind} label={displayStatus(kind)} checked={filters.kinds.includes(kind)}
                onChange={yes => updateFilter('kinds', yes ? [...filters.kinds, kind] : filters.kinds.filter(value => value !== kind))} />)}</div>
            <div className="group-search-filters">{['min_members', 'max_members', 'title', 'description', 'max_slow_mode', 'min_online'].map(filterField)}</div>
            <div className="group-search-row">
              <Check label="Тільки відкриті чати" checked={filters.open_only} onChange={value => {
                setFilters(current => ({ ...current, open_only: value }))
                setView(value ? 'open' : 'all'); resetSelection()
              }} />
              {!activePreset && <Check label="Перевіряти права" checked={filters.check_rights} onChange={value => updateFilter('check_rights', value)} />}
              <Check label="Тільки доступні" checked={filters.available_only} onChange={value => updateFilter('available_only', value)} />
              <Check label="Збирати відомості про права на публікацію" checked={targetDraft.verify_writing}
                onChange={on => updateTarget('verify_writing', on)} />
              <Check label="Підтвердити права вибраного акаунта" checked={targetDraft.account_rights} disabled={!targetDraft.verify_writing}
                title={targetDraft.verify_writing ? undefined : 'Увімкніть збирання відомостей про права'} onChange={on => updateTarget('account_rights', on)} />
              {Object.entries({ text: 'Текст', photo: 'Фото', video: 'Відео', document: 'Документи',
                link_previews: 'Попередній перегляд посилань' }).map(([key, label]) =>
                <Check key={key} label={`Вимагати право · ${label}`} checked={targetDraft.rights.includes(key)} disabled={!targetDraft.verify_writing}
                  title={targetDraft.verify_writing ? undefined : 'Увімкніть збирання відомостей про права'}
                  onChange={on => updateTarget('rights', on ? [...targetDraft.rights, key] : targetDraft.rights.filter(value => value !== key))} />)}
            </div>
            <p>Вимоги до медіа враховуються лише тоді, коли їх вибрано: заборона фото не відхиляє групу, якій достатньо тексту.</p></fieldset>
          <fieldset><legend>Генерація фраз</legend><div className="group-search-filters">
            <Field label="Механізм Telegram"><select value={targetDraft.telegram_search}
              onChange={event => updateTarget('telegram_search', event.target.value)}>
              <option value="contacts">Пошук Telegram</option><option value="global">Глобальний пошук груп</option>
              <option value="disabled">Вимкнено</option>
            </select></Field>{filterField('limit')}
          </div><Check label="Пошук ліцензованих каталогів" checked={targetDraft.catalog_search} onChange={on => updateTarget('catalog_search', on)} />
            <p>Нові фрази формуються автоматично з фраз, категорій, географії та слів підтверджених груп. Результативні фрази повторюються
              через 7 днів після виконання.</p></fieldset>
          <fieldset><legend>Розклад</legend><div className="group-search-filters">
            <Field label="Розклад пошуку Telegram у хвилинах"><input type="number" min={60} max={43200}
              {...fieldProps(shownPresetErrors, 'interval', 'preset')}
              value={interval} onChange={event => { setPresetTouched(true); setInterval(event.target.value) }} />
              <FieldError errors={shownPresetErrors} field="interval" prefix="preset" /></Field>
            <Field label="Інтервал вебпошуку у хвилинах"><input type="number" min={15} max={43200} value={targetDraft.minutes}
              onChange={event => updateTarget('minutes', event.target.value)} /></Field>
          </div></fieldset>
          <fieldset><legend>Квоти вебджерел</legend><div className="group-search-filters">
            {webSettings.data?.engines.map(engine => <div key={engine.id}>
              <Check label={engine.name} checked={engine.id in targetDraft.providers} onChange={on => {
                const providers = { ...targetDraft.providers }
                if (on) providers[engine.id] = engine.cap
                else delete providers[engine.id]
                updateTarget('providers', providers)
              }} />
              {engine.id in targetDraft.providers && <Field label={`Квота пресету · ${engine.name}`}>
                <input type="number" min={1} max={engine.maximum} value={targetDraft.providers[engine.id]}
                  onChange={event => updateTarget('providers', { ...targetDraft.providers, [engine.id]: event.target.value })} />
              </Field>}
            </div>)}
          </div></fieldset>
          <div className="group-search-actions">
            <SaveState state={editor.state} savedAt={editor.savedAt} error={editor.error} />
            <div className="group-search-row">
              <ActionButton type="button" className="group-search-primary" disabled={busy || !presetName.trim() || !(queryList.length || targetDraft.keywords.trim() || targetDraft.categories.trim())}
                disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!presetName.trim(), 'Введіть назву пресету.'],
                  [true, 'Додайте пошукові запити, ключові слова або категорії.']])}
                onClick={() => savePreset()}>Зберегти пресет</ActionButton>
              <ActionButton type="button" aria-label="Застосувати пресет" disabled={busy || !preset} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!preset, 'Недоступно: збережіть або виберіть пресет.']])}
                onClick={() => applyPreset(preset)}>Застосувати</ActionButton>
              <ActionButton type="button" disabled={busy || !preset || !presetName.trim()} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!preset, 'Недоступно: виберіть пресет.'], [!presetName.trim(), 'Недоступно: введіть нову назву.']])}
                onClick={() => savePreset(true)}>Копіювати під новою назвою</ActionButton>
              <ActionButton type="button" disabled={busy || !preset}
                disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!preset, 'Виберіть збережений пресет.']])}
                onClick={() => {
                  const id = preset
                  undoableDelete({
                    title: 'Пресет видалено.', message: `«${presetName}».`,
                    apply: () => { setHiddenPresets(current => [...current, id]); selectPreset(0) },
                    restore: () => setHiddenPresets(current => current.filter(item => item !== id)),
                    commit: () => send(`presets/${id}`, {}, 'DELETE'),
                    done: () => setRevision(value => value + 1),
                  })
                }}>Видалити пресет</ActionButton>
            </div>
          </div>
        </Card>
      </div>
    </div>

    <div role="tabpanel" aria-label="Джерела" hidden={shown !== 'sources'}>
      <section id="parser-source-native">
        <div className="group-search-row"><h2>Внутрішній пошук Telegram</h2><StatusPill {...states.native} />
          {states.native.reason && <span>{states.native.reason}</span>}</div>
        <dl className="group-search-metrics">
          <div><dt>Вибрані акаунти</dt><dd>{nativeAccounts.length}</dd></div>
          <div><dt>Поточна фраза</dt><dd>{running && run?.queries[run.position] || '—'}</dd></div>
          <div><dt>Виконано запитів</dt><dd>{progress?.completed ?? run?.position ?? 0}</dd>{progress && <small>за весь час {progress.history_queries}</small>}</div>
          <div><dt>Залишок черги</dt><dd>{progress?.remaining_queries ?? 0}</dd></div>
          <div><dt>Пропущено повторів · відсіяно фільтрами</dt><dd>{progress?.skipped_queries ?? 0} · {progress?.filtered_queries ?? 0}</dd></div>
          <div><dt>Наступна перевірка фраз</dt><dd>{progress?.next_check_at ? dateLabel(progress.next_check_at) : '—'}</dd></div>
          <div><dt>Нові групи поточного запуску</dt><dd>{progress?.new_groups ?? 0}</dd><small>підтверджених {progress?.new_confirmed ?? 0}</small></div>
        </dl>
        <TelegramLoad data={load.data} />
        <section><h2>Керування пошуком</h2>
          <div className="group-search-row"><span>{serverReady ? 'Координатор працює' : coordinator.data?.running && coordinator.data?.automation?.enabled
            ? 'Координатор на паузі' : 'Для виконання потрібен увімкнений координатор'}</span>
            {coordinator.data && !coordinator.data.automation.emergency_stopped
              && (!coordinator.data.running || !coordinator.data.automation.enabled)
              && <ActionButton type="button" disabled={busy} onClick={enableCoordinator}>Увімкнути координатор</ActionButton>}
            {coordinator.data?.paused_until && <span>Обмеження до {dateLabel(coordinator.data.paused_until)}</span>}</div>
      <div className="group-search-row">
        <ActionButton type="button" className="group-search-primary" disabled={busy || active || (!activePreset && (!canStart || !queryList.length || !filters.kinds.length))}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [active, 'Недоступно: пошук уже виконується.'], [!activePreset && !queryList.length, 'Недоступно: додайте пошукові запити.'], [!activePreset && !filters.kinds.length, 'Недоступно: виберіть типи груп.'], [!activePreset && !canStart, 'Недоступно: немає вибраних підключених акаунтів.']])}
          onClick={() => perform(async () => {
            if (activePreset) return launchPreset()
            const result = await send('runs', options())
            return `Пошук запущено: запуск №${result.id}, акаунт №${result.account_id}.`
          }, setControlMessage)}>{activePreset ? 'Запустити пошук Telegram' : 'Почати пошук'}</ActionButton>
        {[['pause', 'Пауза', running], ['resume', 'Відновити', progress?.batches.some(batch => batch.status === 'paused') || searchStatus === 'paused'],
          ['stop', 'Зупинити', active], ['repeat', 'Повторити пошук', !active && (progress || run)]].map(([action, label, enabled]) =>
          <ActionButton key={action} type="button" disabled={busy || !enabled || run?.candidate_verification}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [run?.candidate_verification, 'Недоступно: триває перевірка кандидатів.'], [!enabled, {pause: 'Недоступно: пошук зараз не виконується.', resume: 'Недоступно: пошук не призупинено.', stop: 'Недоступно: пошук не виконується.', repeat: 'Недоступно: пошук виконується або ще не запускався.'}[action]]])} onClick={() => perform(async () => {
            if (!activePreset) await send(`runs/${run.id}/${action}`)
            else if (action === 'repeat') return launchPreset()
            else await Promise.all(progress.batches.filter(batch =>
              (action === 'pause' && batch.status === 'running') || (action === 'resume' && batch.status === 'paused') ||
              (action === 'stop' && ['running', 'paused'].includes(batch.status)))
              .map(batch => send(`runs/${batch.id}/${action}`)))
            return {pause: 'Пошук призупинено.', resume: 'Пошук відновлено.', stop: 'Пошук зупинено.', repeat: 'Пошук запущено повторно.'}[action]
          }, setControlMessage)}>{label}</ActionButton>)}
        <ActionButton type="button" disabled={busy || !coordinator.data?.automation?.enabled} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!coordinator.data?.automation?.enabled, 'Недоступно: автоматизацію вже вимкнено.']])} onClick={() => {
          if (window.confirm('Аварійно зупинити автоматизацію всього GramGPT?')) return perform(async () => {
            await request('coordinator/emergency-stop', { method: 'POST' }); return 'Спільну автоматизацію зупинено.'
          })
        }}>Аварійна зупинка</ActionButton>
      </div>
      {controlMessage?.text && <p role={controlMessage.error ? 'alert' : 'status'}>{controlMessage.text}</p>}
      {[accounts, coordinator, latest, summary, groups, events, presets, history, detail].map((result, index) =>
        result.error && <p key={index} role="alert">{result.error}</p>)}
      {progress && activePreset && <>
        <p>{states.native.status} · {progress.completed}/{progress.total} · {progress.elapsed_seconds} с</p>
        <progress aria-label="Прогрес пошуку" value={progress.completed} max={progress.total} />
        <dl className="group-search-metrics">{summaryCounts.map(([key, label]) =>
          <div key={key}><dt>{label}</dt><dd>{progress[key]}</dd></div>)}</dl>
        {progress.telegram_diagnostics ? <p>Відповіді Telegram за {progress.telegram_diagnostics.queries} запитами ·
          об’єктів {progress.telegram_diagnostics.returned} · непридатних типів або непублічних {progress.telegram_diagnostics.excluded} ·
          у кеші {progress.telegram_diagnostics.cached} · призначено іншому акаунту {progress.telegram_diagnostics.owned_elsewhere} ·
          відсіяно за пресетом {progress.telegram_diagnostics.filtered}</p>
          : progress.completed > 0 && <p>У цьому циклі кількість об’єктів до фільтрації не збережена.</p>}
      </>}
      {run && !activePreset && <>
        <p>{displayStatus(run.status)} · {run.position}/{run.queries.length}
          {running && ` · ${run.queries[run.position] ?? ''}`}
          {` · ${run.elapsed_seconds} с`}</p>
        <progress aria-label="Прогрес пошуку" value={run.position} max={run.queries.length} />
      </>}
      {!activePreset && <dl className="group-search-metrics">{counts.map(([key, label]) => <div key={key}><dt>{label}</dt><dd>{run?.counters[key] ?? 0}</dd></div>)}</dl>}
        </section>
        <details><summary>Акаунти, навантаження та обмеження</summary>
        <Card title="Акаунти парсера">
          <div className="group-search-row">
            <ActionButton type="button" disabled={!webSettings.data} disabledReason="Налаштування ще завантажуються." onClick={() => setShowAccounts('native_accounts')}>Вибрати акаунти</ActionButton>
            <span>Вибрано {nativeAccounts.length} · Підключено {accounts.data?.filter(item => item.status === 'connected').length ?? 0}</span>
            {accountRows && <span>Виконують завдання {accountRows.filter(row => row.state === 'running').length}</span>}
          </div>
      <div className="group-search-row" role="group" aria-label="Акаунти в таблиці">
        {[['selected', 'Вибрані акаунти'], ['all', 'Усі акаунти']].map(([key, label]) =>
          <ActionButton key={key} type="button" aria-pressed={accountScope === key}
            onClick={() => { setAccountScope(key); setAccountStatsOffset(0) }}>{label}</ActionButton>)}
      </div>
      {accountStats.error && <p role="alert">{accountStats.error}</p>}
      {accountRows && !accountRows.length && <p>{accountScope === 'all' ? 'Немає підключених акаунтів.'
        : 'Для внутрішнього пошуку не вибрано жодного акаунта. Натисніть «Вибрати акаунти».'}</p>}
      {!!accountRows?.length && <div className="group-search-table"><table>
        <thead><tr><th>Акаунт</th><th>Стан</th><th>Призначено</th><th>Виконано</th>
          <th>Навантаження координатора</th><th>Групи за збереженими вимірами</th><th>Помилки</th>
          <th>Обмеження</th><th>Автоматичне відновлення</th></tr></thead>
        <tbody>{accountRows.slice(accountPage, accountPage + pageSize).map(row => <tr key={row.id}>
          <td>{row.name || accounts.data?.find(item => item.id === row.id)?.name || `#${row.id}`}</td>
          <td>{displayStatus(row.state)}{row.idle_reason && <small className="block">
            {row.idle_reason}{row.last_event_at && ` · ${dateLabel(row.last_event_at)}`}
            {row.last_failure_type && ` · ${row.last_failure_type}`}
          </small>}{row.task_kind && <small className="block">{{
            bot_history: 'Історія бота', bot_search: 'Пошук через бота',
            verification: 'Перевірка кандидата', native_search: 'Внутрішній пошук',
          }[row.task_kind]}</small>}</td>
          <td>{row.assigned}</td><td>{row.completed_queries ?? row.completed}</td>
          <td>{row.pending_tasks ?? 0} у черзі · {row.completed_tasks ?? 0} завершено
            {row.active_task_id && <small className="block">Активне завдання №{row.active_task_id}</small>}</td>
          <td>{row.found_groups == null ? 'Немає історичних вимірів' :
            `Знайдено ${row.found_groups} · Цільові ${row.target_groups} · Повтори ${row.duplicate_groups} · Відхилено ${row.rejected_groups} · Виміряно запитів ${row.measured_queries}`}</td>
          <td>{row.errors}</td><td>{{
            rate_limit: 'Обмеження частоти Telegram', flood_wait: 'Обмеження Telegram для акаунта',
            slow_mode: 'Повільний режим чату',
          }[row.restriction_reason] ?? row.limits}</td>
          <td>{row.recovery_pending ? 'Очікує перевірки доступності'
            : row.retry_at ? telegramDeadline(row.retry_at) : '—'}
            {row.last_limited_at && <small className="block">Останній FloodWait · {dateLabel(row.last_limited_at)}</small>}</td>
        </tr>)}</tbody>
      </table></div>}
      <Pager offset={accountPage} total={accountRows?.length ?? 0} setOffset={setAccountStatsOffset} />
        </Card></details>
      </section>
      <div id="parser-source-web"><ParserWebSearch request={request} accounts={accounts.data ?? []} presetRevision={revision}
        active={shown === 'sources'} state={states.web} /></div>
      <section id="parser-source-bot">
        <div className="group-search-row"><h2>Telegram-боти · SearchBot</h2><StatusPill {...states.bot} /></div>
        <p>@en_SearchBot використовує запити активного пресету.</p>
      <ActionButton type="button" disabled={!webSettings.data} onClick={() => setShowAccounts('bot_accounts')}>Вибрати акаунти бота</ActionButton>
      {botAccounts.length > 1 && <ActionButton type="button" disabled={busy || botPoolState.data?.every(row => row.user_confirmed)}
        onClick={() => perform(async () => {
          const result = await send('web/bot/accounts/confirm')
          return `Дозвіл на автоматизацію збережено для ${result.confirmed} акаунтів.`
        }, setBotFeedback)}>Підтвердити автоматизацію для всіх вибраних</ActionButton>}
      {botPoolState.error && <p role="status">{botPoolState.error}</p>}
      {botPoolState.data?.length > 0 && <table>
        <thead><tr><th>Акаунт</th><th>Стан</th><th>Фрази</th><th>Сторінка</th><th>Залишок за My</th>
          <th>Сьогодні</th><th>За весь час</th></tr></thead>
        <tbody>{botPoolState.data.map(row => <tr key={row.account_id}>
          <td><ActionButton type="button" onClick={() => setBotDetailsAccount(row.account_id)}>{row.name}</ActionButton></td>
          <td>{row.retry_at ? `Обмеження до ${dateLabel(row.retry_at)}`
            : row.state === 'ready' ? (row.user_confirmed ? 'Готовий' : 'Очікує підтвердження користувача')
              : row.state === 'unavailable' ? 'Недоступний' : displayStatus(row.state)}</td>
          <td>{row.position}/{row.queries}</td><td>{row.page || '—'}</td>
          <td>{row.quota ? `${row.quota.searches[1] - row.quota.searches[0]} пошуків · ${row.quota.pages_viewed[1] - row.quota.pages_viewed[0]} переглядів`
            : 'Невідомо'}{row.quota?.received_at && <small className="block">{dateLabel(row.quota.received_at)}</small>}</td>
          {[row.today, row.all_time].map((counts, index) => <td key={index}>{counts
            ? `${counts.found} імен · ${counts.new_groups} кандидатів · ${counts.duplicates} повторів · ${counts.phrases} фраз`
            : '—'}</td>)}
        </tr>)}</tbody>
      </table>}
      {botAccounts.length > 0 && <Field label="Стан і дозволи акаунта">
        <select value={botDetail} onChange={event => setBotDetailsAccount(Number(event.target.value))}>
          {botAccounts.map(id => <option key={id} value={id}>
            {accounts.data?.find(item => item.id === id)?.name ?? `№${id}`}
          </option>)}
        </select>
      </Field>}
      <Check label="Долучити SearchBot до загальної команди запуску" checked={botEnabled} onChange={setBotEnabled} />
      <div className="group-search-row">
        <ActionButton type="button" disabled={busy || (botAccounts.length < 2 && bot.data?.state === 'running')}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [true, '@en_SearchBot уже працює з єдиним вибраним акаунтом.']])}
          onClick={() => controlBot('start')}>{bot.data?.state === 'paused' ? 'Продовжити' : 'Почати'}</ActionButton>
        <ActionButton type="button" disabled={busy || (botAccounts.length < 2 && bot.data?.state !== 'running')}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [true, '@en_SearchBot зараз не виконує пошук.']])} onClick={() => controlBot('pause')}>Пауза</ActionButton>
        <ActionButton type="button" disabled={busy || (botAccounts.length < 2 && !['running', 'paused'].includes(bot.data?.state) && !bot.data?.repeat)}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [true, '@en_SearchBot уже зупинено.']])}
          onClick={() => controlBot('stop')}>Зупинити</ActionButton>
        <ActionButton type="button" disabled={busy} disabledReason="Недоступно: виконується інша операція, зачекайте."
          onClick={refreshBot}>Оновити стан</ActionButton>
      </div>
      {botFeedback?.text && <p role={botFeedback.error ? 'alert' : 'status'}>{botFeedback.text}</p>}
      {botSettings.error && <p role="alert">{botSettings.error}</p>}
      {botSettings.data?.account_id && <SearchBotSettings
        key={`${botSettings.data.preset_id}:${botSettings.data.account_id}:${botSettings.data.updated_at ?? ''}`}
        settings={botSettings.data} actions={botActions} busy={busy} onSave={values => perform(async () => {
          await send(botSettingsPath, values, 'PUT')
          return 'Налаштування Search Bot збережено.'
        }, setBotFeedback)} />}
      <Check label="Повторювати за розкладом пресету" checked={botRepeat ?? bot.data?.repeat ?? false}
        onChange={setBotRepeat} />
      {bot.data?.next_cycle_at && <p>{bot.data.state === 'paused' ? 'Наступна перевірка квоти' : 'Наступний цикл'}
        {' · '}{dateLabel(bot.data.next_cycle_at)}</p>}
      {bot.data?.quota && <p>Остання збережена відповідь My · пошуків {bot.data.quota.searches.join('/')} ·
        переглядів {bot.data.quota.pages_viewed.join('/')} · залишок {bot.data.quota.searches[1] - bot.data.quota.searches[0]}
        {' пошуків і '}{bot.data.quota.pages_viewed[1] - bot.data.quota.pages_viewed[0]} переглядів
        {' · '}{bot.data.quota.received_at ? dateLabel(bot.data.quota.received_at) : 'Час відповіді невідомий'}</p>}
      {bot.data?.quota_check_error && bot.data.quota_check_error !== bot.data.error && <p role="status">
        Квоту не оновлено · {botErrorText({ error: bot.data.quota_check_error })}</p>}
      {bot.data?.quota && <p>Підписка · {bot.data.quota.subscription ?? 'Статус невідомий'}</p>}
      {bot.data?.schedule && <p>Розклад бота · доступно для наступних циклів {bot.data.schedule.remaining} дій
        {bot.data.schedule.next_at ? ` · наступний цикл ${dateLabel(bot.data.schedule.next_at)}`
          : !bot.data.schedule.enabled ? ' · призупинено'
            : !bot.data.schedule.confirmed ? ' · потрібна підтверджена межа переглядів'
              : !bot.data.schedule.funded ? ' · квоти на наступний цикл недостатньо' : ''}
        {bot.data.schedule.enabled && ` · дозвіл до ${dateLabel(bot.data.schedule.valid_until)}`}</p>}
      {bot.data && <p>{bot.data.dialog_ready ? 'Діалог готовий' : 'Готовність діалогу не підтверджено'} ·
        {bot.data.initialization_approved ? 'Дозвіл Start записано для запуску' : 'Дозвіл Start не записано'}</p>}
      {bot.data?.response?.id != null && <p>Відповідь №{bot.data.response.id} · кнопок {bot.data.response.buttons} ·
        фільтрів груп {bot.data.response.group_buttons}
        {bot.data.response.channel_buttons != null && ` · фільтрів каналів ${bot.data.response.channel_buttons}`}
        {bot.data.response.page != null && ` · сторінка ${bot.data.response.page}`}</p>}
      {bot.data?.response?.messages != null && <p>Повідомлень у діалозі після контрольної точки {bot.data.response.messages} ·
        вихідних {bot.data.response.outgoing}</p>}
      {bot.data?.id && <p>Запуск №{bot.data.id} · акаунт №{bot.data.account_id} · пресет №{bot.data.preset_id}
        {' · '}Кандидатів у черзі {bot.data.queued}</p>}
      {bot.data?.last_action_at && <p>Останній успішний етап · {dateLabel(bot.data.last_action_at)}</p>}
      {bot.data?.next_action && <p>Наступна дія · {botActions[bot.data.next_action]}</p>}
      {bot.data && <p>{displayStatus(bot.data.state)} · Запити {bot.data.position}/{bot.data.queries} ·
        Знайдено унікальних імен {bot.data.found} · Нових кандидатів {bot.data.new_groups} · Повторів {bot.data.duplicates}</p>}
      {bot.data?.totals && <p>Усі запуски й імпорт історії · Унікальних імен {bot.data.totals.found} ·
        Нових кандидатів {bot.data.totals.new_groups} · Повторів {bot.data.totals.duplicates} ·
        Зараз у черзі {bot.data.totals.queued}</p>}
      {bot.data?.keyword && <p>Поточне слово: {bot.data.keyword} · Сторінка {bot.data.page}/{bot.data.total_pages ?? 'невідомо'}
        {' · '}Ліміт {bot.data.page_limit}</p>}
      {bot.data?.wait_reason === 'telegram_cooldown' && <p role="status">
        {botCooldown(bot.data.retry_at)} Після завершення обмеження натисніть «Продовжити».
      </p>}
      {bot.data?.wait_reason === 'account_cooldown' && <p role="status">
        Акаунт бота має обмеження до {telegramDeadline(bot.data.retry_at)}.
        Координатор перевірить доступність автоматично. Курсор бота збережено.
      </p>}
      {bot.data?.state === 'paused' && bot.data.dialog_ready && !bot.data.uncertain
        && bot.data.action_permission_confirmed === false && !bot.data.error && <p role="status">
        Для наступної дії потрібні збережене підтвердження користувача й доступна квота за My.
      </p>}
      {bot.data?.uncertain && <p role="status">Очікується підтвердження останньої дії. Повторне надсилання заблоковано.</p>}
      {bot.data?.error && <p role="status">{botErrorText(bot.data)}</p>}
      {bot.data?.can_skip &&
        <ActionButton type="button" disabled={busy} onClick={() => perform(async () => {
          await send(route('web/bot/skip', { account_id: botDetail })); return 'Поточне слово пропущено. Запуск залишається на паузі.'
        })}>Пропустити поточне слово</ActionButton>}
      {bot.error && <p role="status">Статус бота недоступний. {bot.error}</p>}
      <Check label="Дозволено автоматичне читання історії @en_SearchBot" checked={botHistoryAllowed} onChange={setBotHistoryAllowed} />
      <ActionButton type="button" disabled={busy || !botHistoryAllowed || botHistory.data?.state === 'running'} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [botHistory.data?.state === 'running', 'Недоступно: історія вже обробляється.'], [!botHistoryAllowed, 'Недоступно: обробку історії бота не дозволено в налаштуваннях.']])}
        onClick={() => perform(async () => {
          await send(route('web/bot/history/start', { account_id: botDetail }), { authorized: true })
          return 'Обробку історії запущено.'
        })}>{botHistory.data?.state === 'paused' ? 'Відновити обробку історії' : 'Обробити історію бота'}</ActionButton>
      {['running', 'paused'].includes(botHistory.data?.state) &&
        <ActionButton type="button" disabled={busy} onClick={() => perform(async () => {
          await send(route('web/bot/history/stop', { account_id: botDetail }))
          return 'Обробку історії зупинено.'
        })}>Зупинити обробку історії</ActionButton>}
      {botHistory.data?.id && <p>Історія · {botHistory.data.wait_reason ? ({
        coordinator_not_running: 'Диспетчер координатора зупинено',
        automation_disabled: 'Автоматизацію вимкнено',
        coordinator_paused: 'Координатор на паузі',
        waiting_for_task: 'Очікує завдання координатора',
        telegram_pacing: `Пауза між запитами Telegram до ${dateLabel(botHistory.data.retry_at)}`,
      }[botHistory.data.wait_reason]) : displayStatus(botHistory.data.state)} · Повідомлень {botHistory.data.messages} ·
        Унікальних імен {botHistory.data.found} · У черзі {botHistory.data.queued} · Повторів {botHistory.data.duplicates}</p>}
      {botHistory.data?.error && <p role="status">{botHistory.data.error === 'telegram_flood_wait'
        ? 'Читання історії очікує завершення обмеження Telegram.'
        : `Помилка читання історії · ${botHistory.data.error}`}</p>}
      <ActionButton type="button" disabled={busy} onClick={() => perform(async () => {
        const response = await rawRequest(`${root}/web/bot/usernames`)
        const file = await response.blob()
        if (!file.size) return 'Немає цільових груп бота за активним пресетом.'
        const url = URL.createObjectURL(file)
        const link = document.createElement('a')
        link.href = url
        link.download = 'en-searchbot-groups.txt'
        document.body.appendChild(link)
        link.click()
        link.remove()
        setTimeout(() => URL.revokeObjectURL(url), 30000)
        return 'TXT з іменами груп бота підготовлено.'
      }, setBotExportFeedback)}>Вивантажити цільові групи бота (.txt)</ActionButton>
      {botExportFeedback && <p role={botExportFeedback.error ? 'alert' : 'status'}>{botExportFeedback.text}</p>}
      </section>
      <div id="parser-source-catalogs"><ParserSources request={request} accounts={accounts.data ?? []} canVerify={!busy && !active && canStart}
        active={shown === 'sources'} state={states.catalogs} onVerify={username => perform(async () => {
          await send('runs', { account_id: account, queries: ['@' + username],
            filters: { open_only: false, available_only: false, check_rights: true } })
          return 'Перевірку групи додано до черги.'
        })} /></div>
    </div>

    <div role="tabpanel" aria-label="Перевірка" hidden={shown !== 'verification'}>
      <CandidateVerification request={request} presetRevision={revision} period={statisticsPeriod} active={shown === 'verification'}>
        <VerificationAccounts request={request} revision={revision} period={statisticsPeriod} active={shown === 'verification'}
          options={webSettings.data?.options} accounts={accounts.data ?? []}
          onPick={() => setShowAccounts('verification_accounts')} onSaved={reload} />
      </CandidateVerification>
    </div>

    <div role="tabpanel" aria-label="Каталог груп" hidden={shown !== 'catalog'}>
      {activePreset ? <Card title="Каталог груп"><GroupTargetCatalog key={activePreset} presetId={activePreset}
        presetName={webSettings.data.options.preset_name} request={request} rawRequest={rawRequest} visible={shown === 'catalog'}
        perform={perform} revision={revision} busy={busy} active={active} onVerify={username => perform(async () => {
          await send(`presets/${activePreset}/verify`, { username, account_id: account || null })
          return 'Запис додано до перевірки Telegram.'
        })} /></Card> : <details open>
      <summary>Локальний каталог груп</summary>
      {catalogStats.data && <p>Унікальні групи: {catalogStats.data.unique} · Російськомовні: {catalogStats.data.russian}
        {catalogStats.data.sources.map(item => <span key={item.source}> · {item.source}: {item.groups}</span>)}</p>}
      <div className="group-search-row">
        {[['q', 'Назва, опис або username'], ['topic', 'Тема']].map(([key, label]) => <Field key={key} label={label}>
          <input value={catalogFilters[key]} maxLength={key === 'q' ? 160 : 120} onChange={event => {
            setCatalogFilters(current => ({ ...current, [key]: event.target.value })); setCatalogOffset(0)
          }} />
        </Field>)}
      </div>
      {catalog.error && <p role="alert">{catalog.error}</p>}
      {catalog.data && catalog.data.items.length === 0 && <p>Груп за цими параметрами не знайдено.</p>}
      <div className="group-search-table"><table>
        <thead><tr><th>Група</th><th>Тема</th><th>Походження</th><th>Перевірка</th></tr></thead>
        <tbody>{catalog.data?.items.map(item => <tr key={item.id}>
          <td>{item.title} · @{item.username}</td><td>{known(item.topic)}</td>
          <td>{item.origins.map(origin => <div key={JSON.stringify(origin)}>
            <a href={origin.url} target="_blank" rel="noreferrer">{origin.attribution}</a>
            {' · '}{origin.license}{' · '}{origin.observed_at ? dateLabel(origin.observed_at) : 'дата знімка невідома'}
          </div>)}</td>
          <td>{item.verification && <div>
            {displayStatus(item.verification.status)} · {dateLabel(item.verification.checked_at)}
            {' · '}Текст: {right(item.verification.text)}
            {item.verification.account_id === account && <> · Для акаунта: {right(item.verification.account_text)}</>}
          </div>}<ActionButton type="button" disabled={busy || active || !canStart} onClick={() => perform(async () => {
            await send('runs', { account_id: account, queries: ['@' + item.username],
              filters: { open_only: false, available_only: false, check_rights: true } })
            return 'Перевірку групи додано до черги.'
          })}>Перевірити права</ActionButton></td>
        </tr>)}</tbody>
      </table></div>
      <div className="group-search-row">
        <ActionButton type="button" disabled={!catalogOffset} onClick={() => setCatalogOffset(value => value - pageSize)}>Назад</ActionButton>
        {catalog.data?.items.length > 0 && <span aria-live="polite">
          {catalogOffset + 1}–{catalogOffset + catalog.data.items.length}
          {catalogUnfiltered && catalogStats.data ? ' із ' + catalogStats.data.unique.toLocaleString('uk-UA') : ''}
        </span>}
        <ActionButton type="button" disabled={catalog.data?.items.length !== pageSize}
          onClick={() => setCatalogOffset(value => value + pageSize)}>Далі</ActionButton>
      </div>
    </details>}
    <details open={!activePreset}><summary>Журнал знайдених спільнот і експорт</summary>
    <Card title="Знайдені групи">
      <div className="group-search-row">
        <Field label="Назва, username, посилання або ID"><input value={search} maxLength={120} onChange={event => { setSearch(event.target.value); resetSelection() }} /></Field>
        <Field label="Показати"><select value={view} onChange={event => { setView(event.target.value); resetSelection() }}>
          {[['open', 'Типові права дозволяють текст'], ['all', 'Усі результати'], ['closed', 'Публікацію обмежено'], ['review', 'Потребують перевірки'],
            ['unavailable', 'Недоступні']].map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></Field>
        <Field label="Сортувати"><select value={sort} onChange={event => { setSort(event.target.value); setOffset(0) }}>
          <option value="recent">Дата перевірки</option><option value="title">Назва</option><option value="members">Кількість учасників</option>
        </select></Field>
        <ActionButton type="button" disabled={!groups.data?.total} disabledReason={why([[!groups.data?.total, 'Недоступно: за фільтром немає груп.']])} onClick={() => { setAll(true); setIds([]) }}>Вибрати всі за фільтром</ActionButton>
        <ActionButton type="button" disabled={all || !groups.data?.items.length}
          disabledReason={why([[all, 'Недоступно: уже вибрано всі за фільтром.'], [true, 'Недоступно: на сторінці немає груп.']])}
          onClick={() => setIds(current => [...new Set([...current, ...groups.data.items.map(row => row.id)])].slice(0, 500))}>Вибрати поточну сторінку</ActionButton>
        <ActionButton type="button" disabled={!selected} disabledReason="Нічого не вибрано." onClick={() => { setAll(false); setIds([]) }}>Скасувати вибір</ActionButton>
        <ActionButton type="button" disabled={busy || !selected} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!selected, 'Недоступно: спочатку виберіть групи.']])} onClick={() => batch('catalog')}>Додати до каталогу</ActionButton>
        <ActionButton type="button" disabled={busy || active || !selected}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [active, 'Пошук виконується: зупиніть його, щоб змінювати базу.'], [!selected, 'Виберіть записи для видалення.']])} onClick={() => batch('delete')}>Видалити вибрані</ActionButton>
        <ActionButton type="button" disabled={busy || active || !selected || !canStart}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [active, 'Пошук виконується: зупиніть його, щоб змінювати базу.'], [!selected, 'Виберіть групи для перевірки.'],
            [!canStart, 'Виберіть підключений і ввімкнений акаунт перевірки.']])}
          onClick={() => batch('recheck')}>Перевірити вибрані групи</ActionButton>
        <ActionButton type="button" disabled={busy || active} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [active, 'Пошук виконується: зупиніть його, щоб змінювати базу.']])}
          onClick={() => batch('clear')}>Очистити базу</ActionButton>
        <span>Вибрано: {selected}</span>
      </div>
      <div className="group-search-table"><table>
        <thead><tr>{['Вибір', '№', 'Назва', 'Username', 'Посилання', 'Telegram ID', 'Учасники', 'Тип', 'Мова', 'Географія',
          'Текст', 'Фото', 'Відео', 'Прев’ю посилань', 'Slow Mode', 'Стан', 'Знайдено', 'Перевірено', 'Дії']
          .map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{shownGroups.map((row, index) => <tr key={row.id}>
          <td><input type="checkbox" aria-label={`Вибрати ${row.title}`} checked={all || ids.includes(row.id)} disabled={all}
            onChange={event => setIds(current => event.target.checked ? [...current, row.id].slice(0, 500) : current.filter(id => id !== row.id))} /></td>
          <td>{offset + index + 1}</td><td>{row.title}</td><td>{row.username ? '@' + row.username : '—'}</td>
          <td>{row.link ? <a href={row.link} target="_blank" rel="noreferrer">Відкрити в Telegram</a> : '—'}</td>
          {[row.id, known(row.members), displayStatus(row.kind), displayStatus(row.language), known(row.geography),
            right(row.rights?.text), right(row.rights?.photo), right(row.rights?.video), right(row.rights?.link_previews),
            row.slow_mode == null ? 'Невідомо' : `${row.slow_mode} с`, displayStatus(row.status),
            dateLabel(row.first_seen_at), dateLabel(row.checked_at)].map((value, column) => <td key={column}>{value}</td>)}
          <td><ActionButton type="button" onClick={() => setFocus(row.id)}>Деталі</ActionButton>{row.link &&
            <ActionButton type="button" onClick={() => perform(async () => { await navigator.clipboard.writeText(row.link); return 'Посилання скопійовано.' })}>Копіювати</ActionButton>}</td>
        </tr>)}
        {!shownGroups.length && <tr><td colSpan={19}>Записів за цим фільтром немає.</td></tr>}</tbody>
      </table></div>
      <Pager offset={offset} total={groups.data?.total ?? 0} setOffset={setOffset} />
      <div className="group-search-row">
        <Field label="Обсяг експорту"><select value={exportScope} onChange={event => setExportScope(event.target.value)}>
          <option value="open">З підтвердженим правом на текст</option><option value="all">Усі групи</option>
          <option value="filtered">Після фільтрації</option><option value="chosen">Вибрані</option>
        </select></Field>
        {['txt', 'csv', 'xlsx', 'copy'].map(format => <ActionButton key={format} type="button" disabled={busy || (exportScope === 'chosen' && !selected)}
          onClick={() => exportData(format, exportScope)}>
          {format === 'copy' ? 'Копіювати список посилань' : `Експорт ${format.toUpperCase()}`}</ActionButton>)}
      </div>
    </Card></details>
    {focus && <Modal title="Деталі групи" onClose={() => setFocus(null)}>{detail.data && <>
      <strong>{detail.data.title}</strong><p>{detail.data.description || 'Опис недоступний.'}</p>
      <p>Пошукові запити: {detail.data.queries.join(', ') || '—'}</p><h3>Загальні права учасників</h3><Rights rights={detail.data.rights} />
      <h3>Права акаунта №{detail.data.checked_account_id}</h3><Rights rights={detail.data.account_rights} />
      <p>Потрібне членство: {detail.data.membership_required ? 'Так' : 'Ні'} · Реклама: {right(detail.data.advertising_allowed)} ·
        Учасників онлайн: {known(detail.data.online_count)}</p>
      <p>Пишуть лише адміністратори: {detail.data.admins_only == null ? 'Невідомо' : detail.data.admins_only ? 'Так' : 'Ні'}</p>
    </>}</Modal>}
    </div>

    <div role="tabpanel" aria-label="Журнал" hidden={shown !== 'journal'}>
      {activePreset && <ParserInsights request={request} revision={revision} presetId={activePreset}
        verification={verificationStatus.data} active={shown === 'journal'} />}
      <ParserJournal request={request} revision={revision} active={shown === 'journal'} accounts={accounts.data ?? []} />
    <details><summary>Журнал пошуку</summary><ul>{events.data?.map((event, index) => <li key={index}>
      {dateLabel(event.at)} · {displayStatus(event.category)} · запит №{event.position + 1}
    </li>)}</ul></details>
    <details><summary>Історія запусків</summary>
      {history.data?.map(row => <details key={row.id}><summary>№{row.id} · {dateLabel(row.started_at)} · {displayStatus(row.status)}</summary>
        <p>Акаунт №{row.account_id ?? '—'} · Завершення: {dateLabel(row.finished_at)}</p><p>{row.queries.join(' · ')}</p>
        <p>{counts.map(([key, label]) => `${label}: ${row.counters[key] ?? 0}`).join(' · ')}</p>
        <p>Типи: {row.filters.kinds.map(displayStatus).join(', ')}</p>
        <ul>{fields.filter(([key]) => row.filters[key] != null && row.filters[key] !== '').map(([key, label]) =>
          <li key={key}>{label}: {key === 'language' ? displayStatus(row.filters[key]) : row.filters[key]}</li>)}
          <li>Тільки відкриті чати: {row.filters.open_only ? 'Так' : 'Ні'}</li>
          <li>Тільки доступні: {row.filters.available_only ? 'Так' : 'Ні'}</li>
          <li>Перевірка прав: {row.filters.check_rights ? 'Так' : 'Ні'}</li>
        </ul>
      </details>)}
      <Pager offset={historyOffset} total={historyOffset + (history.data?.length ?? 0) + (history.data?.length === pageSize ? 1 : 0)}
        setOffset={setHistoryOffset} />
    </details>
      <WebHistory request={request} revision={revision} active={shown === 'journal'} engines={webSettings.data?.engines} />
    </div>

    {showAccounts && <AccountPicker key={showAccounts} parser title={pickerTitles[showAccounts]}
      accounts={showAccounts === 'bot_accounts' ? (accounts.data ?? []).filter(item => item.status === 'connected') : accounts.data ?? []}
      notice={accounts.error ? `Не вдалося завантажити акаунти: ${accounts.error}` : accounts.data ? null : 'Завантаження акаунтів…'}
      selected={{ native_accounts: nativeAccounts, verification_accounts: selectedAccounts, bot_accounts: botAccounts }[showAccounts]}
      onConfirm={chooseAccounts} onClose={() => setShowAccounts(null)} />}
  </div>
}
