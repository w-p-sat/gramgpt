import ActionButton from './ActionButton'
import { actionFetch as fetch, cancelledAction, failedAction } from './buttonActions'
import AccountPicker from './AccountPicker'
import SearchBotSettings from './SearchBotSettings'
import { useCallback, useState } from 'react'
import { dateLabel, json, route, useData } from './mailingData'
import './groupSearch.css'
import ParserSources from './ParserSources'
import ParserWebSearch, { CandidateVerification } from './ParserWebSearch'

const targetDefaults = { categories: '', keywords: '', stop_words: '', languages: '', countries: '', cities: '',
  professions: '', minimum_matches: 1, rights: [], account_rights: false, verify_writing: false, providers: {}, minutes: 60,
  telegram_search: 'contacts', catalog_search: false }
const targetLists = [['keywords', 'Ключові слова'], ['stop_words', 'Стоп-слова'], ['languages', 'Коди мов'],
  ['countries', 'Країни'], ['cities', 'Міста'], ['professions', 'Професії']]
const targetViews = { confirmed: 'Підтверджені цільові групи', candidate: 'Кандидати на перевірку',
  manual_access: 'Потребують ручної перевірки доступу',
  review: 'Потребують уточнення', irrelevant: 'Нерелевантні записи', rejected: 'Відхилені кандидати' }
const targetGroupViews = ['target', 'confirmed', 'manual_access']
const targetReasons = { target_match: 'Відповідає критеріям', target_kind: 'Інший тип спільноти',
  target_not_group: 'Бот або профіль', target_unavailable: 'Група недоступна', target_stop_word: 'Стоп-слово',
  target_language: 'Інша мова', target_country: 'Інша країна', target_members: 'Кількість поза діапазоном',
  target_keywords: 'Замало збігів', target_missing_evidence: 'Недостатньо даних',
  target_country_unknown: 'Країну не визначено',
  target_activity: 'Поза межами активності',
  target_rights: 'Публікацію обмежено', target_rights_unknown: 'Право не підтверджено',
  target_access_required: 'Потрібна ручна перевірка умов доступу',
  web_evidence_conflict: 'Вебджерела суперечать одне одному',
  web_evidence_insufficient: 'Недостатньо вебданих',
  telegram_bot: 'Бот', telegram_profile: 'Особистий профіль', telegram_broadcast_channel: 'Канал',
  legacy_no_verdict: 'Причина історичної перевірки невідома' }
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
const pageSize = 25
const defaults = {
  kinds: ['group', 'supergroup'], limit: 20, open_only: true, available_only: true, check_rights: true,
  language: '', geography: '', title: '', description: '', stop_words: '', min_members: '', max_members: '', max_slow_mode: '', min_online: '',
}
const labels = {
  group: 'Група', supergroup: 'Супергрупа', channel: 'Канал', open: 'Типові права дозволяють текст', limited: 'Частково обмежений',
  closed: 'Публікацію обмежено', review: 'Потребує перевірки', unavailable: 'Недоступний', running: 'Виконується',
  paused: 'На паузі', stopped: 'Зупинено', disabled: 'Вимкнено', completed: 'Завершено', started: 'Пошук створено',
  ready: 'Готовий', waiting: 'Очікує виконання',
  query_completed: 'Запит завершено', account_unavailable: 'Акаунт недоступний', rate_limit: 'Telegram обмежив запити',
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

function Field({ label, children }) { return <label className="group-search-field">{label}{children}</label> }
function Check({ label, checked, onChange, disabled }) {
  return <label className="group-search-check"><input type="checkbox" checked={checked} disabled={disabled}
    onChange={event => onChange(event.target.checked)} />{label}</label>
}
function Card({ title, children }) { return <section><h2>{title}</h2>{children}</section> }
function Modal({ title, children, onClose }) {
  return <dialog ref={element => { if (element && !element.open) element.showModal() }} onClose={onClose} aria-label={title}>
    <div className="group-search-row"><h2>{title}</h2><ActionButton type="button"
      onClick={event => event.currentTarget.closest('dialog').close()}>Закрити</ActionButton></div>
    {children}
  </dialog>
}

function Pager({ offset, total, setOffset }) {
  return (offset > 0 || total > pageSize) && <div className="group-search-row">
    <ActionButton type="button" disabled={!offset} onClick={() => setOffset(offset - pageSize)}>Попередня</ActionButton>
    <span>{offset + 1}–{Math.min(offset + pageSize, total)} із {total}</span>
    <ActionButton type="button" disabled={offset + pageSize >= total} onClick={() => setOffset(offset + pageSize)}>Наступна</ActionButton>
  </div>
}

function Rights({ rights }) {
  return <dl className="group-search-metrics">{Object.entries(rights ?? {}).map(([key, value]) =>
    <div key={key}><dt>{displayStatus(key)}</dt><dd>{right(value)}</dd></div>)}</dl>
}

export default function GroupSearchPage({ apiUrl }) {
  const [legacyAccount, setLegacyAccount] = useState(() => Number(localStorage.getItem('gramgpt.groupSearch.account')) || 0)
  const [showAccounts, setShowAccounts] = useState(null)
  const [queries, setQueries] = useState('')
  const [filters, setFilters] = useState(defaults)
  const [revision, setRevision] = useState(0)
  const [message, setMessage] = useState(null)
  const [busy, setBusy] = useState(false)
  const [view, setView] = useState('open')
  const [search, setSearch] = useState('')
  const [sort, setSort] = useState('recent')
  const [offset, setOffset] = useState(0)
  const [historyOffset, setHistoryOffset] = useState(0)
  const [ids, setIds] = useState([])
  const [all, setAll] = useState(false)
  const [focus, setFocus] = useState(null)
  const [preset, setPreset] = useState(0)
  const [presetName, setPresetName] = useState('')
  const [interval, setInterval] = useState('')
  const [catalogFilters, setCatalogFilters] = useState({ q: '', topic: '' })
  const [catalogOffset, setCatalogOffset] = useState(0)
  const [targetDraft, setTargetDraft] = useState(targetDefaults)
  const [targetView, setTargetView] = useState('target')
  const [targetQuery, setTargetQuery] = useState('')
  const [targetOffset, setTargetOffset] = useState(0)
  const [targetSort, setTargetSort] = useState('recent')
  const [usernameScope, setUsernameScope] = useState('preset')
  const [targetSelection, setTargetSelection] = useState([])
  const [period, setPeriod] = useState({ since: '', until: '' })
  const [botEnabled, setBotEnabled] = useState(false)
  const [botHistoryAllowed, setBotHistoryAllowed] = useState(false)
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
  const verificationStatus = useData(request, root + '/web/verification', revision, 15000)
  const [statisticsPeriod, setStatisticsPeriod] = useState('24h')
  const accountStats = useData(request, route(root + '/web/verification/accounts', {
    period: statisticsPeriod, all_accounts: true,
  }), revision, 5000)
  const [accountStatsOffset, setAccountStatsOffset] = useState(0)
  const accountPage = Math.min(accountStatsOffset, Math.max(0, Math.ceil((accountStats.data?.length ?? 0) / pageSize) - 1) * pageSize)
  const fallbackAccount = legacyAccount || webSettings.data?.options?.verification_account
  const selectedAccounts = webSettings.data?.options?.verification_accounts ?? (fallbackAccount ? [fallbackAccount] : [])
  const nativeAccounts = webSettings.data?.options?.native_accounts ?? selectedAccounts
  const botAccount = webSettings.data?.options?.bot_account ?? webSettings.data?.options?.verification_account
  const botAccounts = webSettings.data?.options?.bot_accounts ?? (botAccount ? [botAccount] : [])
  const botDetail = botAccounts.includes(botDetailsAccount) ? botDetailsAccount : botAccounts[0]
  const account = nativeAccounts[0] ?? 0
  const activePreset = webSettings.data?.options?.preset_id
  const targetCatalog = useData(request, activePreset ? route(`${root}/presets/${activePreset}/catalog`, {
    view: targetView, q: targetQuery, offset: targetOffset, limit: pageSize, sort: targetSort,
  }) : null, revision, 5000)
  const latest = useData(request, activePreset ? route(root + '/runs', { preset_id: activePreset, limit: 1 })
    : root + '/runs?limit=1', revision, 1500)
  const summary = useData(request, activePreset ? `${root}/presets/${activePreset}/search-summary` : null, revision, 1500)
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
  const catalog = useData(request, route(root + '/catalog', {
    ...catalogFilters, language: filters.language, country: filters.geography, min_members: filters.min_members,
    max_members: filters.max_members, offset: catalogOffset, limit: pageSize,
  }), datasetRevision, 5000)
  const catalogStats = useData(request, root + '/catalog/stats', revision, 5000)
  const catalogUnfiltered = ![catalogFilters.q, catalogFilters.topic, filters.language, filters.geography,
    filters.min_members, filters.max_members].some(value => value != null && String(value).trim())
  const groups = useData(request, route(root + '/groups', { view, q: search, sort, offset }), datasetRevision)
  const history = useData(request, route(root + '/runs', { offset: historyOffset, limit: pageSize }), datasetRevision)
  const events = useData(request, run ? `${root}/runs/${run.id}/events` : null, revision, active ? 1800 : 0)
  const presets = useData(request, root + '/presets', revision)
  const detail = useData(request, focus ? `${root}/groups/${focus}` : null, revision)
  const accountInfo = accounts.data?.find(item => item.id === account)
  const queryList = queries.split(/\r?\n/).map(value => value.trim()).filter(Boolean)
  const serverReady = coordinator.data?.running && coordinator.data?.automation?.enabled && !coordinator.data?.paused
  const canStart = canUseAccount(accountInfo)
  const chosen = { ids, all_filtered: all, q: search, view }
  const selected = all ? groups.data?.total ?? 0 : ids.length
  const updateFilter = (key, value) => {
    setFilters(current => ({ ...current, [key]: value }))
    setCatalogOffset(0)
  }
  const resetSelection = () => { setIds([]); setAll(false); setOffset(0) }
  const chooseAccounts = async ids => {
    await request(root + '/web/settings', json('PUT', {
      ...(showAccounts === 'bot_accounts' ? {} : webSettings.data.options), [showAccounts]: ids,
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
  function botPayload(saved) {
    return {
      authorized: true, check_permissions: true, pages: saved?.page_limit ?? botSettings.data?.pages ?? 10,
      repeat: botRepeat ?? saved?.repeat ?? false,
    }
  }
  function controlBot(action) {
    return perform(async () => {
      const start = action === 'start'
      if (start) {
        const state = await request('coordinator/status')
        if (!state.automation.enabled || state.automation.emergency_stopped) {
          throw new Error('Для запуску Search Bot потрібна увімкнена автоматизація координатора.')
        }
        if (!state.running) throw new Error('Запустіть координатор у блоці 02.')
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
      const native = target.telegram_search !== 'disabled'
      const verifies = Boolean(cfg.options.verification_account)
      const turnOn = action === 'start' || action === 'resume'
      const savedBot = turnOn && (verifies || cfg.options.bot_account) ? await request(root + '/web/bot').catch(() => null) : null
      const resumeHistory = action === 'resume' && botHistoryAllowed && botHistory.data?.state === 'paused'
      const savedGrant = savedBot?.schedule
      const resumeBot = savedBot?.state === 'paused' && (savedBot.user_confirmed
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
      if (action === 'start' && !(native || verifies || botEnabled || webEnabled || target.catalog_search)) {
        throw new Error('Увімкніть джерело пошуку в активному пресеті.')
      }
      const coordinatorReady = turnOn && (native || verifies || botEnabled || resumeBot || resumeHistory)
        ? prepareCoordinator() : Promise.resolve()
      const operations = []
      if (native || !turnOn) operations.push(coordinatorReady.then(async () => {
        const runs = await request(route(root + '/runs', { preset_id: activePreset, active_only: true, limit: 50 }))
        if (turnOn && !runs.length) return send(`presets/${activePreset}/run?coordinated=true`)
        const changes = await Promise.allSettled(runs
          .filter(run => action === 'stop' || run.status === (turnOn ? 'paused' : 'running'))
          .map(run => send(`runs/${run.id}/${turnOn ? 'resume' : action}`)))
        const errors = changes.filter(result => result.status === 'rejected').map(result => result.reason.message)
        if (errors.length) throw new Error(errors.join(' · '))
      }))
      if (turnOn ? webEnabled : cfg.state !== 'stopped') {
        operations.push(send(`web/control/${action === 'resume' ? 'start' : action}`))
      }
      if (turnOn && target.catalog_search) operations.push(send('sources/control/start'))
      if (!turnOn) operations.push(request(root + '/sources/settings').then(catalogs =>
        catalogs.state !== 'stopped' ? send(`sources/control/${action}`) : null))
      if (turnOn && (botEnabled || resumeBot)) operations.push(coordinatorReady.then(async () => {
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
        const next = turnOn ? { stopped: 'start', paused: 'resume' }[state]
          : action === 'pause' && state === 'running' || action === 'stop' && state !== 'stopped' ? action : null
        if (next) await send(`web/verification/${next}`)
      }))
      const results = await Promise.allSettled(operations)
      const failures = results.filter(result => result.status === 'rejected')
      if (failures.length) {
        const message = [...new Set(failures.map(result => result.reason.message))].join(' · ')
        if (failures.length === results.length) throw new Error(message)
        return `Доступні джерела оновлено. ${message}`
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
      ? 'Очистити всю локальну базу знайдених груп?' : 'Видалити вибрані записи з локальної бази?')) return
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
  function selectPreset(id) {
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
  function downloadUsernames(scope) {
    return perform(async () => {
      const path = `${root}/presets/${activePreset}/usernames`
      const data = { scope, q: scope === 'filter' ? targetQuery : '',
        selected: scope === 'selected' ? targetSelection : [],
        since: scope === 'period' && period.since ? new Date(period.since).toISOString() : null,
        until: scope === 'period' && period.until ? new Date(period.until).toISOString() : null }
      const response = await rawRequest(path, json('POST', data))
      const unconfirmed = scope === 'unconfirmed'
      const empty = unconfirmed ? 'Немає непідтверджених кандидатів для експорту.' : 'Немає цільових груп для цього обсягу експорту.'
      if (response.status === 204) return empty
      const file = await response.blob()
      if (!file.size) return empty
      const url = URL.createObjectURL(file)
      const link = document.createElement('a')
      link.href = url
      link.download = unconfirmed ? 'telegram-unconfirmed-candidates.txt' : 'telegram-usernames.txt'
      document.body.appendChild(link)
      link.click()
      link.remove()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
      return unconfirmed ? 'TXT з іменами непідтверджених кандидатів підготовлено.' : 'TXT з іменами груп підготовлено.'
    })
  }
  function savePreset(copy = false) {
    if (interval && !window.confirm('Увімкнути пошук за розкладом для цього акаунта?')) return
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
      return 'Пресет збережено.'
    })
  }
  const fields = [['language', 'Мова'], ['geography', 'Географічна тематика'], ['min_members', 'Мін. учасників'],
    ['max_members', 'Макс. учасників'], ['title', 'Слова в назві'], ['description', 'Слова в описі'],
    ['stop_words', 'Стоп-слова через кому'], ['limit', 'Результатів на запит'], ['max_slow_mode', 'Макс. Slow Mode, с'],
    ['min_online', 'Мін. учасників онлайн']]
  return <div className="group-search">
    <details open><summary>01. Загальні налаштування пошуку</summary>
      <p>Спільні налаштування для всіх джерел пошуку.</p>
      <Field label="Період статистики"><select value={statisticsPeriod}
        onChange={event => setStatisticsPeriod(event.target.value)}>
        <option value="today">Сьогодні</option><option value="24h">Останні 24 години</option>
        <option value="all">Увесь період</option>
      </select></Field>
      {activePreset && <div className="group-search-row">
        {[['start', 'Почати пошук'], ['pause', 'Пауза'], ['resume', 'Продовжити'], ['stop', 'Зупинити']].map(([action, label]) =>
          <ActionButton type="button" key={action} disabled={busy} onClick={() => controlSearch(action)}>{label}</ActionButton>)}
      </div>}
      {message?.text && <p role={message.error ? 'alert' : 'status'}>{message.text}</p>}
      <dl className="group-search-metrics">
        <div><dt>Внутрішній пошук</dt><dd>{progress ? `${displayStatus(progress.status)} · ${progress.completed}/${progress.total}` : 'Очікує запуску'}</dd></div>
        <div><dt>@en_SearchBot</dt><dd>{({
          coordinator_not_running: 'Диспетчер зупинено',
          automation_disabled: 'Автоматизацію вимкнено',
          coordinator_paused: 'Координатор на паузі',
          telegram_cooldown: `Обмеження Telegram до ${telegramDeadline(bot.data?.retry_at)}`,
          account_cooldown: `Обмеження акаунта до ${telegramDeadline(bot.data?.retry_at)}`,
          waiting_for_task: 'Очікує завдання координатора',
        }[bot.data?.wait_reason] ?? (bot.data?.state === 'running' && bot.data?.uncertain ? 'Перевіряє відповідь'
          : bot.data?.error || bot.data?.uncertain ? 'Потрібна ручна перевірка'
            : botEnabled ? displayStatus(bot.data?.state ?? 'stopped') : 'Потрібне підтвердження дозволу'))}</dd></div>
        <div><dt>Вебпошук</dt><dd>{webSettings.data?.waiting_for_cycle ? `Очікує циклу · ${dateLabel(webSettings.data.next_at)}`
          : displayStatus(webSettings.data?.state)}</dd></div>
        <div><dt>Каталоги</dt><dd>{sourceSettings.data?.waiting_for_cycle
          ? `Очікують циклу · ${dateLabel(sourceSettings.data.next_at)}` : displayStatus(sourceSettings.data?.state)}</dd></div>
        <div><dt>Перевірка</dt><dd>{verificationStatus.data?.state === 'running' && verificationStatus.data.coordinator_ready === false
          ? 'Очікує координатора' : verificationStatus.data?.state === 'running' && !verificationStatus.data.eligible_queued
            ? 'Очікує придатних кандидатів' : displayStatus(verificationStatus.data?.state)}
          {verificationStatus.data && ` · У черзі ${verificationStatus.data.queued}`}</dd></div>
        <div><dt>Цільовий каталог</dt><dd>{targetCatalog.data?.counts
          ? targetCatalog.data.counts.confirmed + targetCatalog.data.counts.manual_access : '—'}</dd></div>
      </dl>
    <details><summary>Пошукові пресети</summary><div className="group-search-row">
      <Field label="Редагувати пресет"><select value={preset} onChange={event => selectPreset(Number(event.target.value))}>
        <option value={0}>Новий пресет</option>
        {presets.data?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></Field>
      <Field label="Назва пресету"><input value={presetName} maxLength={120} onChange={event => setPresetName(event.target.value)} /></Field>
      <Field label="Розклад пошуку Telegram у хвилинах"><input type="number" min={60} max={43200}
        value={interval} onChange={event => setInterval(event.target.value)} /></Field>
      <ActionButton type="button" disabled={busy || !presetName.trim() || !(queryList.length || targetDraft.keywords.trim() || targetDraft.categories.trim())}
        onClick={() => savePreset()}>Зберегти пресет</ActionButton>
      <ActionButton type="button" disabled={busy || !preset || !presetName.trim()} onClick={() => savePreset(true)}>Копіювати під новою назвою</ActionButton>
      <ActionButton type="button" disabled={busy || !preset} onClick={() => perform(async () => {
        await send(`web/preset/${preset}`); setTargetView('target'); setTargetOffset(0); setTargetSelection([]); return 'Пресет застосовано.'
      })}>Застосувати пресет</ActionButton>
      <ActionButton type="button" disabled={busy || !preset} onClick={() => {
        if (window.confirm('Видалити пресет?')) return perform(async () => {
          await send(`presets/${preset}`, {}, 'DELETE'); selectPreset(0); return 'Пресет видалено.'
        })
      }}>Видалити пресет</ActionButton>
    </div>
      <div className="group-search-filters">
        <Field label="Категорії та синоніми"><textarea rows={5} value={targetDraft.categories}
          placeholder="Категорія | фраза | інша фраза" onChange={event => updateTarget('categories', event.target.value)} /></Field>
        {targetLists.map(([key, label]) => <Field key={key} label={label}>
          <textarea rows={3} value={targetDraft[key]} onChange={event => updateTarget(key, event.target.value)} />
        </Field>)}
        <Field label="Імпортувати ключові слова"><input type="file" accept=".csv,.txt" onChange={importKeywords} /></Field>
        <Field label="Мінімум збігів фраз"><input type="number" min={1} max={20} value={targetDraft.minimum_matches}
          onChange={event => updateTarget('minimum_matches', event.target.value)} /></Field>
        <Field label="Інтервал вебпошуку у хвилинах"><input type="number" min={15} max={43200} value={targetDraft.minutes}
          onChange={event => updateTarget('minutes', event.target.value)} /></Field>
        <Field label="Механізм Telegram"><select value={targetDraft.telegram_search}
          onChange={event => updateTarget('telegram_search', event.target.value)}>
          <option value="contacts">Пошук Telegram</option><option value="global">Глобальний пошук груп</option>
          <option value="disabled">Вимкнено</option>
        </select></Field>
      </div>
      <p>Додавайте значення з нового рядка. У категорії відокремлюйте назву й пошукові фрази знаком |. Кількість учасників і типи спільнот задаються у фільтрах пошуку.</p>
      <div className="group-search-row">
        {Object.entries({ text: 'Текст', photo: 'Фото', video: 'Відео', document: 'Документи',
          link_previews: 'Попередній перегляд посилань' }).map(([key, label]) =>
          <Check key={key} label={`Вимагати право · ${label}`} checked={targetDraft.rights.includes(key)}
            disabled={!targetDraft.verify_writing}
            onChange={on => updateTarget('rights', on ? [...targetDraft.rights, key] : targetDraft.rights.filter(value => value !== key))} />)}
        <Check label="Збирати відомості про права на публікацію" checked={targetDraft.verify_writing}
          onChange={on => updateTarget('verify_writing', on)} />
        <Check label="Підтвердити права вибраного акаунта" checked={targetDraft.account_rights}
          disabled={!targetDraft.verify_writing}
          onChange={on => updateTarget('account_rights', on)} />
        <Check label="Пошук ліцензованих каталогів" checked={targetDraft.catalog_search}
          onChange={on => updateTarget('catalog_search', on)} />
      </div>
      <div className="group-search-row">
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
      </div>
    </details>
    <div className="group-search-columns">
      <Card title="Пошукові запити">
        <Field label="Один запит на рядок"><textarea rows={12} value={queries} maxLength={16100}
          placeholder={'Робота за кордоном\nВакансії у Швейцарії'} onChange={event => setQueries(event.target.value)} /></Field>
        <p>Запитів: {new Set(queryList.map(value => value.replace(/\s+/g, ' ').toLocaleLowerCase('uk'))).size}</p>
      </Card>
      <Card title="Фільтри й перевірка прав">
        <div className="group-search-row">{['group', 'supergroup', 'channel'].map(kind =>
          <Check key={kind} label={displayStatus(kind)} checked={filters.kinds.includes(kind)}
            onChange={yes => updateFilter('kinds', yes ? [...filters.kinds, kind] : filters.kinds.filter(value => value !== kind))} />)}</div>
        <div className="group-search-filters">{fields.map(([key, label]) => <Field key={key} label={label}>
          {key === 'language' ? <select value={filters.language ?? ''} onChange={event => updateFilter(key, event.target.value)}>
            <option value="">Усі</option><option value="uk">Українська</option><option value="ru">Російська</option>
          </select> : <input type={numericFilters.includes(key) ? 'number' : 'text'}
            value={filters[key] ?? ''} onChange={event => updateFilter(key, event.target.value)} />}
        </Field>)}</div>
        <div className="group-search-row">
          <Check label="Тільки відкриті чати" checked={filters.open_only} onChange={value => {
            setFilters(current => ({ ...current, open_only: value }))
            setView(value ? 'open' : 'all'); resetSelection()
          }} />
          {!activePreset && <Check label="Перевіряти права" checked={filters.check_rights} onChange={value => updateFilter('check_rights', value)} />}
          <Check label="Тільки доступні" checked={filters.available_only} onChange={value => updateFilter('available_only', value)} />
        </div>
      </Card>
    </div>
    </details>
    <details><summary>02. Внутрішній пошук Telegram</summary>
      <p>Пошук груп безпосередньо через внутрішні механізми Telegram.</p>
    <Card title="Акаунти парсера">
      <div className="group-search-row">
        <ActionButton type="button" disabled={!webSettings.data} onClick={() => setShowAccounts('native_accounts')}>Вибрати акаунти</ActionButton>
        <span>Вибрано {nativeAccounts.length} · Підключено {accounts.data?.filter(item => item.status === 'connected').length ?? 0}</span>
        {accountStats.data && <span>Виконують завдання {accountStats.data.filter(row => row.state === 'running').length}</span>}
        <span>{serverReady ? 'Координатор працює' : coordinator.data?.running && coordinator.data?.automation?.enabled
          ? 'Координатор на паузі' : 'Для виконання потрібен увімкнений координатор'}</span>
        {coordinator.data && !coordinator.data.automation.emergency_stopped
          && (!coordinator.data.running || !coordinator.data.automation.enabled)
          && <ActionButton type="button" disabled={busy} onClick={enableCoordinator}>Увімкнути координатор</ActionButton>}
        {coordinator.data?.paused_until && <span>Обмеження до {dateLabel(coordinator.data.paused_until)}</span>}
      </div>
      {accountStats.error && <p role="alert">{accountStats.error}</p>}
      {!!accountStats.data?.length && <div className="group-search-table"><table>
        <thead><tr><th>Акаунт</th><th>Стан</th><th>Призначено</th><th>Виконано</th>
          <th>Навантаження координатора</th><th>Групи за збереженими вимірами</th><th>Помилки</th>
          <th>Обмеження</th><th>Автоматичне відновлення</th></tr></thead>
        <tbody>{accountStats.data.slice(accountPage, accountPage + pageSize).map(row => <tr key={row.id}>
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
      <Pager offset={accountPage} total={accountStats.data?.length ?? 0} setOffset={setAccountStatsOffset} />
    </Card>
    {showAccounts && showAccounts !== 'bot_accounts' && <AccountPicker accounts={accounts.data ?? []}
      selected={showAccounts === 'native_accounts' ? nativeAccounts : selectedAccounts}
      onConfirm={chooseAccounts} onClose={() => setShowAccounts(null)} />}
    <Card title="Керування пошуком">
      <div className="group-search-row">
        <ActionButton type="button" className="group-search-primary" disabled={busy || active || (!activePreset && (!canStart || !queryList.length || !filters.kinds.length))}
          onClick={() => perform(async () => {
            if (activePreset) await send(`presets/${activePreset}/run?coordinated=true`)
            else await send('runs', options())
            return 'Запит на пошук збережено.'
          })}>{activePreset ? 'Запустити пошук Telegram' : 'Почати пошук'}</ActionButton>
        {[['pause', 'Пауза', running], ['resume', 'Відновити', progress?.batches.some(batch => batch.status === 'paused') || searchStatus === 'paused'],
          ['stop', 'Зупинити', active], ['repeat', 'Повторити пошук', !active && (progress || run)]].map(([action, label, enabled]) =>
          <ActionButton key={action} type="button" disabled={busy || !enabled || run?.candidate_verification} onClick={() => perform(async () => {
            if (!activePreset) await send(`runs/${run.id}/${action}`)
            else if (action === 'repeat') await send(`presets/${activePreset}/run?coordinated=true`)
            else await Promise.all(progress.batches.filter(batch =>
              (action === 'pause' && batch.status === 'running') || (action === 'resume' && batch.status === 'paused') ||
              (action === 'stop' && ['running', 'paused'].includes(batch.status)))
              .map(batch => send(`runs/${batch.id}/${action}`)))
            return 'Стан пошуку оновлено.'
          })}>{label}</ActionButton>)}
        <ActionButton type="button" disabled={busy || active || !selected || !canStart} onClick={() => batch('recheck')}>Перевірити вибрані групи</ActionButton>
        <ActionButton type="button" disabled={busy || active} onClick={() => batch('clear')}>Очистити базу</ActionButton>
        <ActionButton type="button" disabled={busy || !coordinator.data?.automation?.enabled} onClick={() => {
          if (window.confirm('Аварійно зупинити автоматизацію всього GramGPT?')) return perform(async () => {
            await request('coordinator/emergency-stop', { method: 'POST' }); return 'Спільну автоматизацію зупинено.'
          })
        }}>Аварійна зупинка</ActionButton>
      </div>
      {[accounts, coordinator, latest, summary, groups, events, presets, history, detail].map((result, index) =>
        result.error && <p key={index} role="alert">{result.error}</p>)}
      {progress && activePreset && <>
        <p>{displayStatus(progress.status)} · {progress.completed}/{progress.total} · {progress.elapsed_seconds} с</p>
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
    </Card>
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
    </details>
    <details><summary>03. Пошук через Telegram-ботів</summary>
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
      <Check label="Долучити @en_SearchBot до загальної команди запуску" checked={botEnabled} onChange={setBotEnabled} />
      <div className="group-search-row">
        <ActionButton type="button" disabled={busy || (botAccounts.length < 2 && bot.data?.state === 'running')}
          onClick={() => controlBot('start')}>{bot.data?.state === 'paused' ? 'Продовжити' : 'Почати'}</ActionButton>
        <ActionButton type="button" disabled={busy || (botAccounts.length < 2 && bot.data?.state !== 'running')} onClick={() => controlBot('pause')}>Пауза</ActionButton>
        <ActionButton type="button" disabled={busy || (botAccounts.length < 2 && !['running', 'paused'].includes(bot.data?.state) && !bot.data?.repeat)}
          onClick={() => controlBot('stop')}>Зупинити</ActionButton>
        <ActionButton type="button" onClick={() => Promise.all([
          bot.refresh(), botPoolState.refresh(), botHistory.refresh(), botSettings.refresh(),
        ])}>Оновити стан</ActionButton>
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
      {bot.data?.error && <p role="status">{{
        unconfirmed_action: 'Немає даних для безпечного відновлення попередньої дії.',
        group_filter_missing: 'Бот не повернув однозначну кнопку фільтра груп.',
        group_filter_unconfirmed: 'Бот не підтвердив застосування фільтра груп.',
        ambiguous_reply: 'Не вдалося однозначно пов’язати відповідь із поточним пошуком. Перевірте діалог із ботом. Якщо потрібну відповідь неможливо визначити, пропустіть поточне слово.',
        previous_unconfirmed_action: 'Це слово вже має непідтверджену дію в попередньому запуску. Перевірте діалог або пропустіть слово.',
        legacy_unfiltered_page: 'Попередню сторінку збережено без підтвердження фільтра груп.',
        message_changed: 'Збережена сторінка змінилася.',
        pagination_changed: 'На сторінці більше немає однозначної кнопки переходу.',
        pagination_missing: 'Бот показує наступну сторінку, але кнопку переходу не розпізнано.',
        service_limit: 'Бот повідомив про обмеження доступу.',
        bot_grant_expired: 'Строк підтвердженої квоти минув. Курсор збережено.',
        bot_action_permission_required: bot.data.next_action === 'next'
          ? 'Бот має підтвердити доступність безплатного режиму для переходу.'
          : 'Бот має підтвердити доступність безплатного режиму для дії.',
        bot_user_confirmation_required: 'Підтвердження користувача вимкнено. Курсор збережено.',
        bot_quota_refresh_required: 'Після попередньої дії потрібна нова відповідь My. Курсор збережено.',
        bot_quota_keyboard_missing: 'Не знайдено однозначної кнопки My. Курсор збережено.',
        bot_quota_exhausted: 'За останньою відповіддю My залишку недостатньо для безпечної дії.',
        bot_initialization_permission_required: 'Для автоматичного Start вкажіть підтвердження дозволу сервісу або запустіть бота вручну.',
        bot_manual_action: 'Діалог існує, але пошук недоступний. Перевірте його вручну.',
        bot_start_pending: 'Команду Start надіслано. Відновіть пошук після відповіді бота.',
        bot_start_unconfirmed: 'Відповідь на Start ще не підтверджено. Перевірте діалог вручну.',
        telegram_flood_wait: 'Telegram вимагає зачекати.',
        reply_timeout: 'Час очікування відповіді минув.',
      }[bot.data.error] ?? `Помилка Telegram · ${bot.data.error}`}</p>}
      {bot.data?.can_skip &&
        <ActionButton type="button" disabled={busy} onClick={() => perform(async () => {
          await send(route('web/bot/skip', { account_id: botDetail })); return 'Поточне слово пропущено. Запуск залишається на паузі.'
        })}>Пропустити поточне слово</ActionButton>}
      {bot.error && <p role="status">Статус бота недоступний. {bot.error}</p>}
      <Check label="Дозволено автоматичне читання історії @en_SearchBot" checked={botHistoryAllowed} onChange={setBotHistoryAllowed} />
      <ActionButton type="button" disabled={busy || !botHistoryAllowed || botHistory.data?.state === 'running'}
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
    </details>
    <ParserWebSearch request={request} accounts={accounts.data ?? []} presetRevision={revision} />
    <ParserSources request={request} accounts={accounts.data ?? []} canVerify={!busy && !active && canStart}
      onVerify={username => perform(async () => {
        await send('runs', { account_id: account, queries: ['@' + username],
          filters: { open_only: false, available_only: false, check_rights: true } })
        return 'Перевірку групи додано до черги.'
      })} />
    <div className="group-search-row">
      <ActionButton type="button" disabled={!webSettings.data} onClick={() => setShowAccounts('verification_accounts')}>Вибрати акаунти перевірки</ActionButton>
      <span>Вибрано {selectedAccounts.length}</span>
    </div>
    <CandidateVerification request={request} presetRevision={revision} period={statisticsPeriod} />
    <details open><summary>07. Готова база груп та експорт</summary>
      <p>Підтверджені цільові групи, які відповідають вибраному пресету.</p>
    {activePreset ? <details open>
      <summary>Цільовий каталог · {webSettings.data.options.preset_name}</summary>
      <div className="group-search-row">
        <Field label="Категорія записів"><select value={targetView} onChange={event => {
          setTargetView(event.target.value); setTargetOffset(0)
        }}><option value="target">Усі цільові групи</option>
          {Object.entries(targetViews).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></Field>
        <Field label="Фільтр записів"><input value={targetQuery} maxLength={160} onChange={event => {
          setTargetQuery(event.target.value); setTargetOffset(0)
        }} /></Field>
        <Field label="Сортування каталогу"><select value={targetSort} onChange={event => {
          setTargetSort(event.target.value); setTargetOffset(0)
        }}><option value="recent">Дата перевірки</option><option value="title">Назва</option>
          <option value="members">Учасники</option></select></Field>
        <Field label="Обсяг TXT"><select value={usernameScope} onChange={event => setUsernameScope(event.target.value)}>
          <option value="all">Усі цільові за збереженими пресетами</option><option value="preset">Активний пресет</option>
          <option value="filter">Поточний текстовий фільтр</option><option value="selected">Вибрані групи</option>
          <option value="period">Нові за період</option><option value="last_24h">Нові за останні 24 години</option>
          <option value="unconfirmed">Непідтверджені кандидати</option>
        </select></Field>
        {usernameScope === 'period' && [['since', 'З дати'], ['until', 'До дати']].map(([key, label]) =>
          <Field label={label} key={key}><input type="datetime-local" value={period[key]}
            onChange={event => setPeriod({ ...period, [key]: event.target.value })} /></Field>)}
        <ActionButton type="button" disabled={busy} onClick={() => downloadUsernames('all')}>Вивантажити всі username (.txt)</ActionButton>
        <ActionButton type="button" disabled={busy || (usernameScope === 'selected' && !targetSelection.length)}
          onClick={() => downloadUsernames(usernameScope)}>Вивантажити за вибраним обсягом</ActionButton>
      </div>
      {targetCatalog.error && <p role="alert">{targetCatalog.error}</p>}
      {targetCatalog.data && <>
        <dl className="group-search-metrics">{Object.entries(targetViews).map(([key, label]) =>
          <div key={key}><dt>{label}</dt><dd>{targetCatalog.data.counts[key]}</dd></div>)}</dl>
        {targetGroupViews.includes(targetView) && <p>Уперше знайдено сьогодні (UTC) · {targetCatalog.data.new_today_utc}.
          За 24 години · {targetCatalog.data.new_24h} із цілі 500.</p>}
        {targetGroupViews.includes(targetView) && Object.keys(targetCatalog.data.by_source ?? {}).length > 0 && <p>
          {Object.entries(targetCatalog.data.by_source).map(([source, count]) => `${source} · ${count}`).join(' · ')}
        </p>}
        <div className="group-search-table"><table>
          <thead><tr><th>Назва</th><th>Username</th><th>Тематика</th><th>Мова</th><th>Країна</th><th>Учасники</th>
            <th>Джерела</th><th>Публічність</th><th>Членство акаунта</th><th>Читання історії</th>
            <th>Надсилання тексту</th><th>Дозвіл на вакансії</th><th>Перевірено</th><th>Результат</th><th>Дії</th></tr></thead>
          <tbody>{targetCatalog.data.items.map(item => <tr key={item.key}>
            <td>{item.username ? <a href={`https://t.me/${encodeURIComponent(item.username)}`} target="_blank" rel="noreferrer">
              {item.title || '@' + item.username}</a> : 'Знеособлений запис'}</td>
            <td>{item.username ? '@' + item.username : '—'}</td><td>{known(item.topic)}</td><td>{known(item.language)}</td>
            <td>{known(item.country)}</td><td>{item.members ?? '—'}</td><td>{known(item.sources?.join(', '))}</td>
            <td>{item.public_access == null ? 'Не перевірено' : item.public_access ? 'Публічна' : 'Недоступна'}</td>
            <td>{item.is_member == null ? 'Не перевірено' : item.is_member ? 'Є учасником' : 'Без членства'}</td>
            <td>{item.history_readable == null ? 'Не перевірено' : right(item.history_readable)}</td>
            <td>{item.join_to_send ? 'Потрібен вступ' : right(item.text)}</td>
            <td>{item.publication ? 'Підтверджено' : 'Не погоджено'}</td>
            <td>{item.checked_at ? dateLabel(item.checked_at) : 'Невідомо'}</td>
            <td>{targetReasons[item.reason] ?? 'Історичний результат'}
              {item.verification_url && <> · <a href={item.verification_url} target="_blank" rel="noreferrer">Telediscover</a></>}
            </td>
            <td>{targetGroupViews.includes(targetView) && <input type="checkbox" aria-label={`Вибрати @${item.username}`}
              checked={targetSelection.includes(item.key)} onChange={event => setTargetSelection(event.target.checked
                ? [...targetSelection, item.key] : targetSelection.filter(key => key !== item.key))} />}
            {item.username && ['candidate', 'review'].includes(targetView) && <ActionButton type="button" disabled={busy || active}
              onClick={() => perform(async () => {
                await send(`presets/${activePreset}/verify`, { username: item.username, account_id: account || null })
                return 'Запис додано до перевірки Telegram.'
              })}>Перевірити</ActionButton>}</td>
          </tr>)}</tbody>
        </table></div>
        {!targetCatalog.data.total && <p>У цій категорії немає записів за поточним фільтром.</p>}
        <Pager offset={targetOffset} total={targetCatalog.data.total} setOffset={setTargetOffset} />
      </>}
    </details> : <details>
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
        <ActionButton type="button" disabled={!groups.data?.total} onClick={() => { setAll(true); setIds([]) }}>Вибрати всі за фільтром</ActionButton>
        <ActionButton type="button" disabled={!selected} onClick={() => { setAll(false); setIds([]) }}>Скасувати вибір</ActionButton>
        <ActionButton type="button" disabled={busy || !selected} onClick={() => batch('catalog')}>Додати до каталогу</ActionButton>
        <ActionButton type="button" disabled={busy || active || !selected} onClick={() => batch('delete')}>Видалити вибрані</ActionButton>
        <span>Вибрано: {selected}</span>
      </div>
      <div className="group-search-table"><table>
        <thead><tr>{['Вибір', '№', 'Назва', 'Username', 'Посилання', 'Telegram ID', 'Учасники', 'Тип', 'Мова', 'Географія',
          'Текст', 'Фото', 'Відео', 'Прев’ю посилань', 'Slow Mode', 'Стан', 'Знайдено', 'Перевірено', 'Дії']
          .map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{groups.data?.items.map((row, index) => <tr key={row.id}>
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
        {!groups.data?.items.length && <tr><td colSpan={19}>Записів за цим фільтром немає.</td></tr>}</tbody>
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
    </details>
    {showAccounts === 'bot_accounts' && <AccountPicker
      title="Вибрати акаунти бота" accounts={(accounts.data ?? []).filter(item => item.status === 'connected')}
      selected={botAccounts} onConfirm={chooseAccounts} onClose={() => setShowAccounts(null)} />}
  </div>
}
