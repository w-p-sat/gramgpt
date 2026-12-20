// Праймінг: локальний розбір списку отримувачів (дзеркало backend/priming_schedule.py), інтервали,
// підписи станів і форматування часу. Під час введення жодних мережевих запитів — лише цей модуль.

export const MAX_RECIPIENTS = 100
export const WEEKDAYS = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Нд']
export const RECIPIENT_ERRORS = {
  invalid: 'Некоректний username: 5–32 символи, латиниця, цифри й «_», починається з літери',
  invite: 'Запрошувальні посилання не підтримуються',
  unsupported: 'Непідтримувана адреса: вкажіть @username або посилання t.me/username',
}

const USERNAME = /^[a-z][a-z0-9_]{3,30}[a-z0-9]$/
const LINK = /^(?:https?:\/\/)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)\/(.*)$/i

export function normalizeUsername(line) {
  let text = (line ?? '').split(/\s+/).filter(Boolean).join(' ')
  if (!text) return [null, null]
  const match = LINK.exec(text)
  if (match) {
    const path = match[1].split('?')[0].split('#')[0].replace(/^\/+|\/+$/g, '')
    if (path.startsWith('+') || path.toLowerCase().startsWith('joinchat')) return [null, 'invite']
    const parts = path.split('/').filter(Boolean)
    if (!parts.length) return [null, 'unsupported']
    text = parts[0]
  } else if (text.includes('/') || /^(http|www\.)/i.test(text)) return [null, 'unsupported']
  text = text.replace(/^@/, '').toLowerCase()
  if (!USERNAME.test(text) || text.includes('__')) return [null, 'invalid']
  return [text, null]
}

/** Розбір списку: некоректні рядки зберігаються для виправлення, дублікати — без урахування регістру. */
export function parseRecipients(text) {
  const seen = new Set()
  const items = []
  ;(text ?? '').replace(/\ufeff/g, '').split(/\r\n|\r|\n/).forEach((line, index) => {
    const [username, error] = normalizeUsername(line)
    if (username === null && error === null) return
    const duplicate = username !== null && seen.has(username)
    if (username) seen.add(username)
    items.push({ number: index + 1, line: line.trim(), username, error, duplicate })
  })
  return {
    items, total: items.length, unique: seen.size, usernames: [...seen],
    duplicates: items.filter(item => item.duplicate).length,
    invalid: items.filter(item => item.error).length,
    overLimit: seen.size > MAX_RECIPIENTS,
  }
}

/** Прибрати повтори: лишається перше входження; некоректні рядки не зникають, щоб їх можна було виправити. */
export function removeDuplicates(text) {
  const seen = new Set()
  return (text ?? '').split(/\r\n|\r|\n/).filter(line => {
    const [username] = normalizeUsername(line)
    if (!username) return true
    if (seen.has(username)) return false
    seen.add(username)
    return true
  }).join('\n')
}

// ---------------- інтервали

export const emptyGap = { hours: 0, minutes: 0, seconds: 0 }
export const gapLimits = { hours: 23, minutes: 59, seconds: 59 }

export function gapSeconds(gap) {
  return (Number(gap?.hours) || 0) * 3600 + (Number(gap?.minutes) || 0) * 60 + (Number(gap?.seconds) || 0)
}

export function gapValid(gap) {
  return Object.entries(gapLimits).every(([key, limit]) => Number.isInteger(gap?.[key]) && gap[key] >= 0 && gap[key] <= limit)
}

export function humanDuration(total) {
  const value = Math.max(0, Math.round(total || 0))
  const days = Math.floor(value / 86400)
  const hours = Math.floor(value % 86400 / 3600)
  const minutes = Math.floor(value % 3600 / 60)
  const seconds = value % 60
  const parts = [days && `${days} д`, hours && `${hours} год`, minutes && `${minutes} хв`,
    (seconds || !(days || hours || minutes)) && `${seconds} с`]
  return parts.filter(Boolean).join(' ')
}

const pad = value => String(value).padStart(2, '0')
export const clockText = seconds => {
  const value = Math.max(0, Math.floor(seconds))
  const days = Math.floor(value / 86400)
  const rest = value % 86400
  const text = `${pad(Math.floor(rest / 3600))}:${pad(Math.floor(rest % 3600 / 60))}:${pad(rest % 60)}`
  return days ? `${days} д ${text}` : text
}

// ---------------- час у вибраному поясі

export function zonedTime(iso, zone, withDate = false) {
  if (!iso) return '—'
  try {
    return new Intl.DateTimeFormat('uk-UA', {
      timeZone: zone || undefined, hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit',
      ...(withDate ? { day: '2-digit', month: '2-digit' } : {}),
    }).format(new Date(iso))
  } catch { return iso }
}

/** Час з датою, якщо подія не сьогодні (у вибраному поясі). */
export function smartTime(iso, zone, now = Date.now()) {
  if (!iso) return '—'
  const day = value => zonedTime(new Date(value).toISOString(), zone, true).split(',')[0]
  return day(iso) === day(now) ? zonedTime(iso, zone) : zonedTime(iso, zone, true)
}

export function localZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'Europe/Kyiv' } catch { return 'Europe/Kyiv' }
}

export const zoneChoices = ['Europe/Kyiv', 'UTC', 'Europe/Warsaw', 'Europe/Berlin', 'Europe/London', 'Europe/Lisbon',
  'Europe/Istanbul', 'Asia/Dubai', 'Asia/Tbilisi', 'America/New_York', 'America/Chicago', 'America/Los_Angeles']

// ---------------- конфігурація

export function defaultConfig(name = 'Праймінг №1') {
  return {
    name, sender_ids: [], recipients_text: '',
    start_gap: { hours: 0, minutes: 1, seconds: 0 }, action_gap: { hours: 0, minutes: 5, seconds: 0 },
    timezone: 'Europe/Kyiv', all_day: true, work_start: '09:00', work_end: '18:00', days: [0, 1, 2, 3, 4, 5, 6],
    concurrency: 1,
  }
}

const configKeys = Object.keys(defaultConfig())
/** Лише поля, які приймає backend. Зайві ключі старих чернеток відкидаються, зокрема `mode`: інтерфейс більше не
 * пропонує симуляцію, тож стара чернетка чи копія симуляції відкривається як звичайне завдання. */
export function cleanConfig(config) {
  const base = defaultConfig(config?.name)
  return Object.fromEntries(configKeys.map(key => [key, config?.[key] ?? base[key]]))
}

/** Версія контракту з сервером праймінгу (див. CONTRACT у backend/priming_batch.py). */
export const PRIMING_CONTRACT = 3
/** Налаштування для розкладу й запуску: режим завжди явний. Сервер не підставляє режим мовчки, а застарілий сервер
 * відхилить запит, замість того щоб виконати його іншим режимом. */
export const launchConfig = config => ({ ...cleanConfig(config), mode: 'real' })
export const STALE_SERVER = 'Сервер GramGPT працює на застарілій версії й не відповідає інтерфейсу. Запуск заблоковано. '
  + 'Перезапустіть GramGPT (scripts/stop.ps1, потім scripts/start.ps1).'
export const staleServer = info => Boolean(info) && info.contract !== PRIMING_CONTRACT

/** Статус завдання з урахуванням режиму: симуляція ніколи не показується як реальний успіх. */
export function taskStatusPair(task) {
  if (task?.mode === 'simulation' && ['completed', 'partially_completed'].includes(task.status)) return ['Симуляцію завершено', 'info']
  return taskStatus[task?.status]
}
export const resultStatusPair = row => row?.mode === 'simulation' && row.status === 'done' ? ['Імітовано', 'info'] : resultStatus[row?.status]

// ---------------- підписи

export const taskStatus = {
  draft: ['Чернетка', 'muted'], validated: ['Перевірено', 'muted'], scheduled: ['Заплановано', 'info'],
  queued: ['У черзі', 'info'], running: ['Виконується', 'accent'], waiting: ['Очікування', 'info'],
  paused: ['На паузі', 'warn'], stopping: ['Зупиняється', 'warn'], completed: ['Завершено', 'ok'],
  partially_completed: ['Завершено частково', 'warn'], cancelled: ['Зупинено', 'muted'], failed: ['Помилка', 'danger'],
  recovery_required: ['Потрібна звірка', 'danger'],
}
export const accountStatus = {
  pending_start: ['Очікує старту', 'muted'], ready: ['Готовий', 'info'], running: ['Виконується', 'accent'],
  waiting: ['Очікування', 'info'], paused: ['На паузі', 'warn'], unavailable: ['Недоступний', 'danger'],
  restricted: ['Обмеження Telegram', 'danger'], completed: ['Завершено', 'ok'], error: ['Помилка', 'danger'],
  stopped: ['Зупинено', 'muted'],
}
export const resultStatus = {
  done: ['Виконано', 'ok'], failed: ['Помилка', 'danger'], skipped: ['Пропущено', 'muted'], pending: ['Очікує', 'info'],
  running: ['Виконується', 'accent'], restore_required: ['Потрібне відновлення таймера', 'danger'],
  needs_reconcile: ['Потрібна звірка', 'danger'],
}
export const confirmationText = {
  yes: ['Підтверджено', 'ok'], no: ['Не підтверджено', 'warn'], not_checked: ['Не перевірено', 'muted'],
  simulated: ['Симуляція', 'info'], pending: ['Очікує', 'muted'],
}
export const restoredText = { yes: ['Так', 'ok'], no: ['Ні', 'danger'], simulated: ['Симуляція', 'info'], not_checked: ['Не перевірено', 'muted'] }
export const stepText = { yes: 'Так', no: 'Ні', simulated: 'Симуляція', not_checked: 'Не перевірено' }
export const eventText = {
  started: 'Завдання запущено', action_started: 'Дію розпочато', action_done: 'Дію виконано', action_failed: 'Помилка дії',
  action_skipped: 'Дію пропущено', action_postponed: 'Дію відкладено', account_paused: 'Акаунт призупинено',
  account_resumed: 'Акаунт продовжено', account_stopped: 'Акаунт зупинено', account_blocked: 'Акаунт недоступний',
  flood_wait: 'Обмеження Telegram', paused: 'Завдання призупинено', resumed: 'Завдання продовжено',
  stop_requested: 'Запит на зупинку', cancelled: 'Завдання зупинено', finished: 'Завдання завершено',
  interrupted: 'Перервано перезапуском', reconciled: 'Звірка таймера', recipient_skipped: 'Отримувача пропущено',
}
export const levelText = { success: 'Успіх', warning: 'Попередження', error: 'Помилка', info: 'Інформація', muted: 'Службове' }
export const modeText = { simulation: 'Симуляція', real: 'Перевірка власних акаунтів' }
export { technicalLabels as availabilityText } from './accountStates'
export const restrictionText = { antispam: 'Антиспам-обмеження', flood_wait: 'FloodWait' }

export const initials = name => (name || '?').split(/\s+/).filter(Boolean).slice(0, 2).map(part => part[0]).join('').toUpperCase()
