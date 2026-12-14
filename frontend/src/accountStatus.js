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
  spambot: 'відповідь @SpamBot', manual: 'внесено оператором', telegram_error: 'відмова Telegram під час публікації',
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

const dateTime = value => value ? new Date(value).toLocaleString('uk-UA', { dateStyle: 'short', timeStyle: 'short' }) : ''

/** Текст статусу: колір лише доповнює його. */
export function statusText(status) {
  if (!status) return accountStatusLabels.unchecked
  const code = status.status
  if (code === 'spam_block_until') return `SpamBlock до ${dateTime(status.antispam?.until)}`
  if (code === 'flood_wait') return `FloodWait до ${dateTime(status.flood_until)}`
  if (code === 'group_restricted') return `Обмеження публікацій у групах: ${status.group_restrictions?.length ?? 0}`
  return accountStatusLabels[code] ?? accountStatusLabels.unchecked
}

export function statusDetails(status) {
  if (!status) return 'Статус ще не завантажено'
  const antispam = status.antispam ?? {}
  const parts = [`Підключення: ${{ connected: 'підключений', unauthorized: 'втрата авторизації', not_connected: 'не підключений' }[status.connection] ?? '—'}`]
  parts.push(`Антиспам: ${{ clear: 'без обмежень', spam_block: 'SpamBlock', banned: 'заблоковано', check_failed: 'не вдалося перевірити', unchecked: 'не перевірено' }[antispam.state] ?? '—'}`)
  if (antispam.source) parts.push(`Джерело: ${antispamSources[antispam.source] ?? antispam.source}`)
  if (antispam.checked_at) parts.push(`Перевірено: ${dateTime(antispam.checked_at)}`)
  if (antispam.until) parts.push(`Завершення: ${dateTime(antispam.until)}`)
  else if (antispam.state === 'spam_block') parts.push('Дату завершення Telegram не вказав')
  if (antispam.reason) parts.push(`Причина: ${antispamReasons[antispam.reason] ?? antispam.reason}`)
  if (antispam.attempt_error && antispam.state !== 'check_failed') {
    parts.push(`Остання спроба ${dateTime(antispam.attempt_at)} не вдалася: ${antispamReasons[antispam.attempt_error] ?? antispam.attempt_error}`)
  }
  if (status.group_restrictions?.length) parts.push(`Груп з обмеженням публікацій: ${status.group_restrictions.length}`)
  if (status.publication_blocked) parts.push('Публікації акаунта зупинено')
  return parts.join(' · ')
}

// ---------------------------------------------------------------- спільне сховище

let snapshot = { statuses: new Map(), folders: [], total: 0, unfiled: 0, job: null, loaded: false, error: '' }
const listeners = new Set()
let pending = null

function publish(next) {
  snapshot = { ...snapshot, ...next }
  listeners.forEach(listener => listener())
}

export async function refreshAccountDirectory() {
  if (pending) return pending
  pending = (async () => {
    try {
      const [statuses, folders] = await Promise.all([
        fetch(`${API_URL}/api/account-status`).then(response => response.ok ? response.json() : Promise.reject(new Error())),
        fetch(`${API_URL}/api/account-folders`).then(response => response.ok ? response.json() : Promise.reject(new Error())),
      ])
      publish({
        statuses: new Map(statuses.accounts.map(row => [row.id, row])), job: statuses.job,
        folders: folders.folders, total: folders.total, unfiled: folders.unfiled, loaded: true, error: '',
      })
    } catch {
      publish({ error: 'Не вдалося завантажити статуси акаунтів' })
    } finally {
      pending = null
    }
  })()
  return pending
}

function subscribe(listener) {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/** Статуси й папки акаунтів; оновлюються під час перевірки частіше. */
export function useAccountDirectory() {
  const value = useSyncExternalStore(subscribe, () => snapshot)
  const running = value.job?.status === 'running'
  useEffect(() => {
    queueMicrotask(refreshAccountDirectory)
    const timer = setInterval(refreshAccountDirectory, running ? 1500 : 20000)
    return () => clearInterval(timer)
  }, [running])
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
