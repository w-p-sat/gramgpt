// Єдине джерело антиспам-статусів і папок акаунтів для всіх модулів GramGPT.
// Дані беруться з backend (/api/account-status, /api/account-folders); модулі не обчислюють статус самі.
import { useEffect, useState, useSyncExternalStore } from 'react'
import { actionFetch } from './buttonActions'

const API_URL = import.meta.env.VITE_API_URL ?? 'http://127.0.0.1:8000'

export const accountStatusLabels = {
  clear: 'Без обмежень — підтверджено',
  spam_block_until: 'SpamBlock до дати',
  spam_block: 'SpamBlock без дати завершення',
  flood_wait: 'FloodWait',
  group_restricted: 'Обмеження публікацій у групах',
  banned: 'Акаунт заблоковано',
  unauthorized: 'Втрата авторизації',
  not_connected: 'Не підключений',
  unchecked: 'Не перевірено',
  check_failed: 'Не вдалося перевірити',
}
export const statusIcons = { green: '✓', red: '⛔', orange: '◷', grey: '?' }
export const antispamSources = {
  spambot: 'відповідь @SpamBot', manual: 'внесено оператором', telegram_error: 'відмова Telegram під час операції',
}
export const antispamReasons = {
  user_reports: 'скарги користувачів', antispam_system: 'рішення антиспам-системи', peer_flood: 'PEER_FLOOD',
  user_banned_in_channel: 'заборона публікацій у групах (USER_BANNED_IN_CHANNEL)', account_frozen: 'акаунт заморожено',
  account_deactivated: 'акаунт деактивовано Telegram', terms_violation: 'порушення умов Telegram',
  operator_note: 'примітка оператора',
  flood_wait: 'FloodWait', account_unauthorized: 'втрачено авторизацію', not_connected: 'акаунт не підключено',
  disabled: 'акаунт вимкнено', unrecognized_reply: 'відповідь @SpamBot не розпізнано', no_reply: '@SpamBot не відповів',
  network_error: 'помилка мережі або Telegram', spambot_unavailable: '@SpamBot недоступний',
  account_restricted: 'діє обмеження акаунта',
}

// Час фактичної перевірки показується з точністю до секунди.
export const dateTime = value => value ? new Date(value).toLocaleString('uk-UA', {
  day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit',
}) : ''
export const operationLabels = {
  publication: 'публікація', join: 'вступ до групи', manual_check: 'перевірка оператором', auto_check: 'автоматична перевірка',
  manual_entry: 'ручне внесення',
}
export const antispamStateLabels = {
  clear: 'Без обмежень', spam_block: 'SpamBlock', banned: 'Заблоковано', check_failed: 'Помилка перевірки',
  unchecked: 'Не перевірено',
}

/** Текст статусу: колір лише доповнює його. */
export function statusText(status) {
  if (!status) return accountStatusLabels.unchecked
  const code = status.status
  if (code === 'spam_block_until') return `SpamBlock до ${dateTime(status.antispam?.until)}`
  if (code === 'flood_wait') return `FloodWait до ${dateTime(status.flood_until)}`
  if (code === 'group_restricted') return `Обмеження публікацій у групах: ${status.group_restrictions?.length ?? 0}`
  return accountStatusLabels[code] ?? accountStatusLabels.unchecked
}

/** Коли й звідки отримано антиспам-статус: це момент перевірки Telegram, а не оновлення сторінки. */
export function checkedText(status) {
  const antispam = status?.antispam ?? {}
  if (!antispam.checked_at) return 'Telegram ще не перевірявся'
  const when = dateTime(antispam.checked_at)
  if (antispam.source === 'telegram_error') {
    return `Відмова Telegram ${when}${antispam.operation ? ` (${operationLabels[antispam.operation] ?? antispam.operation})` : ''}`
  }
  if (antispam.source === 'manual') return `Внесено оператором ${when}`
  if (antispam.state === 'check_failed') return `Спроба перевірки ${when} не вдалася`
  return `Перевірено @SpamBot ${when}`
}

export function statusDetails(status) {
  if (!status) return 'Статус ще не завантажено'
  const antispam = status.antispam ?? {}
  const parts = [`Підключення: ${{ connected: 'підключений', unauthorized: 'втрата авторизації', not_connected: 'не підключений' }[status.connection] ?? '—'}`]
  parts.push(`Антиспам: ${antispamStateLabels[antispam.state]?.toLowerCase() ?? '—'}`)
  if (antispam.source) parts.push(`Джерело: ${antispamSources[antispam.source] ?? antispam.source}`)
  parts.push(checkedText(status))
  if (antispam.until) parts.push(`Завершення: ${dateTime(antispam.until)}`)
  else if (antispam.state === 'spam_block') parts.push('Дату завершення Telegram не вказав (це не означає довічного блокування)')
  if (antispam.reason) parts.push(`Причина: ${antispamReasons[antispam.reason] ?? antispam.reason}`)
  if (antispam.attempt_error && antispam.state !== 'check_failed') {
    parts.push(`Остання спроба ${dateTime(antispam.attempt_at)} не вдалася: ${antispamReasons[antispam.attempt_error] ?? antispam.attempt_error}`)
  }
  if (status.flood_until) parts.push(`FloodWait до ${dateTime(status.flood_until)}`)
  if (status.group_restrictions?.length) parts.push(`Груп з обмеженням публікацій: ${status.group_restrictions.length}`)
  if (status.publication_blocked) parts.push('Публікації та вступи акаунта зупинено')
  return parts.join(' · ')
}

// ---------------------------------------------------------------- спільне сховище

// live — відкрито потік змін (SSE); receivedAt — коли сторінка востаннє отримала дані від сервера.
let snapshot = {
  statuses: new Map(), folders: [], total: 0, unfiled: 0, job: null, auto: null, loaded: false, error: '',
  live: false, receivedAt: null,
}
const listeners = new Set()
let pending = null
let source = null
let retryTimer = null

function publish(next) {
  snapshot = { ...snapshot, ...next }
  listeners.forEach(listener => listener())
}

function folderState(folders) {
  return folders ? { folders: folders.folders, total: folders.total, unfiled: folders.unfiled } : {}
}

function applySnapshot(data) {
  publish({
    statuses: new Map(data.accounts.map(row => [row.id, row])), job: data.job, auto: data.auto ?? null,
    ...folderState(data.folders), loaded: true, error: '', receivedAt: Date.now(),
  })
}

function applyUpdate(data) {
  const statuses = new Map(snapshot.statuses)
  for (const row of data.accounts ?? []) statuses.set(row.id, row)
  for (const id of data.removed ?? []) statuses.delete(id)
  publish({
    statuses, receivedAt: Date.now(),
    ...('job' in data ? { job: data.job } : {}), ...('auto' in data ? { auto: data.auto } : {}),
    ...folderState(data.folders),
  })
}

export async function refreshAccountDirectory() {
  if (pending) return pending
  pending = (async () => {
    try {
      const response = await fetch(`${API_URL}/api/account-status`)
      if (!response.ok) throw new Error()
      applySnapshot(await response.json())
    } catch {
      publish({ error: 'Не вдалося завантажити статуси акаунтів' })
    } finally {
      pending = null
    }
  })()
  return pending
}

/** Потік змін статусів: після розриву браузер перепідключається, сервер надсилає повний актуальний стан. */
function openStream() {
  if (source || typeof EventSource === 'undefined') return
  clearTimeout(retryTimer)
  source = new EventSource(`${API_URL}/api/account-status/stream`)
  source.addEventListener('open', () => publish({ live: true, error: '' }))
  source.addEventListener('snapshot', event => { applySnapshot(JSON.parse(event.data)); publish({ live: true }) })
  source.addEventListener('update', event => applyUpdate(JSON.parse(event.data)))
  source.addEventListener('error', () => {
    publish({ live: false })
    if (source?.readyState === EventSource.CLOSED) {
      // Сервер недоступний: повторна спроба через 2 с (браузер сам перепідключається лише з відкритого стану).
      source = null
      retryTimer = setTimeout(() => { if (listeners.size) openStream() }, 2000)
    }
  })
}

function closeStream() {
  clearTimeout(retryTimer)
  source?.close()
  source = null
}

function subscribe(listener) {
  listeners.add(listener)
  openStream()
  return () => {
    listeners.delete(listener)
    if (!listeners.size) closeStream()
  }
}

/** Статуси й папки акаунтів з єдиного джерела. Оновлюються через потік змін; без нього — запитом раз на 20 с. */
export function useAccountDirectory() {
  const value = useSyncExternalStore(subscribe, () => snapshot)
  const live = value.live
  useEffect(() => {
    if (!snapshot.loaded) queueMicrotask(refreshAccountDirectory)
    if (live) return undefined
    const timer = setInterval(refreshAccountDirectory, 20000)
    return () => clearInterval(timer)
  }, [live])
  return value
}

export async function accountRequest(path, method = 'GET', body) {
  const response = await actionFetch(`${API_URL}/api/${path}`, {
    method, headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
  const data = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = data?.detail
    throw new Error(typeof detail === 'string' ? detail : detail?.missing_account_ids
      ? `Акаунти не знайдено: ${detail.missing_account_ids.join(', ')}` : `Помилка запиту (HTTP ${response.status})`)
  }
  if (method !== 'GET') await refreshAccountDirectory()
  return data
}

/** Значення, що зберігається в браузері між перезавантаженнями (вибрана папка, фільтри). */
export function useStoredState(key, initial) {
  const [value, setValue] = useState(() => {
    try {
      const stored = localStorage.getItem(`gramgpt.${key}`)
      return stored === null ? initial : JSON.parse(stored)
    } catch { return initial }
  })
  useEffect(() => {
    try { localStorage.setItem(`gramgpt.${key}`, JSON.stringify(value)) } catch { /* лише зручність */ }
  }, [key, value])
  return [value, setValue]
}

/** Фільтр папки: 'all' — усі акаунти, 'none' — без папки, число — папка оператора. */
export function inFolder(status, folder) {
  if (folder === 'all' || folder === undefined || folder === null) return true
  const current = status?.folder_id ?? null
  return folder === 'none' ? current === null : current === Number(folder)
}
