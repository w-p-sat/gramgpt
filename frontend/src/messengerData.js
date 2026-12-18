import { actionFetch } from './buttonActions'

/** Версія контракту з сервером (CONTRACT у backend/messenger_api.py). */
export const MESSENGER_CONTRACT = 1
export const STALE_SERVER = 'Сервер GramGPT працює на іншій версії, ніж інтерфейс «Повідомлень». Дії вимкнено, щоб не '
  + 'виконати їх за іншими правилами. Перезапустіть GramGPT (scripts/stop.ps1, потім scripts/start.ps1).'

export class MessengerError extends Error {
  constructor(text, { status, code, detail } = {}) {
    super(text)
    this.status = status
    this.code = code
    this.detail = detail
  }
}

function errorText(detail, status) {
  if (typeof detail === 'string') return detail
  if (detail?.text) return detail.text
  if (Array.isArray(detail)) return detail.map(item => item.msg?.replace(/^Value error, /, '')).join('; ')
  return `Помилка запиту (HTTP ${status})`
}

/** Запит до /api/messenger. Зміни надсилають версію контракту; помилка містить код і пояснення сервера. */
export function messengerRequest(apiUrl) {
  return async (path, method = 'GET', body, { raw = false, headers = {} } = {}) => {
    const isBlob = body instanceof Blob
    const response = await actionFetch(`${apiUrl}/api/messenger/${path}`, {
      method,
      headers: {
        ...(method !== 'GET' ? { 'X-Messenger-Contract': String(MESSENGER_CONTRACT) } : {}),
        ...(body !== undefined && !isBlob ? { 'Content-Type': 'application/json' } : {}),
        ...headers,
      },
      body: body === undefined ? undefined : isBlob ? body : JSON.stringify(body),
    })
    if (raw && response.ok) return response
    if (response.status === 204) return null
    const data = await response.json().catch(() => null)
    if (!response.ok) {
      const detail = data?.detail
      throw new MessengerError(errorText(detail, response.status), { status: response.status, code: detail?.code, detail })
    }
    return data
  }
}

export const tabs = [
  ['all', 'Усі'], ['unread', 'Непрочитані'], ['unanswered', 'Без відповіді'], ['important', 'Важливі'],
  ['archive', 'Архів'], ['drafts', 'Чернетки'],
]

export const accountStatusText = {
  connected: ['Підключено', 'ok'], disconnected: ['Відключено', 'muted'], disabled: ['Вимкнено', 'muted'],
  restricted: ['Обмеження Telegram', 'warn'], unauthorized: ['Потрібен вхід', 'danger'], error: ['Помилка синхронізації', 'danger'],
}

// Постійне з'єднання для отримання нових повідомлень (приймач на сервері).
export const liveStateText = {
  online: ['На зв\'язку', 'ok'], connecting: ['Підключення…', 'muted'], retrying: ['Відновлення з\'єднання', 'warn'],
  restricted: ['Пауза: обмеження Telegram', 'warn'], unauthorized: ['Потрібен вхід', 'danger'],
}

export const mediaLabels = {
  photo: 'Фото', video: 'Відео', voice: 'Голосове', round: 'Відеоповідомлення', document: 'Документ', audio: 'Аудіо',
  sticker: 'Стікер', link: 'Посилання', service: 'Службова подія', other: 'Вкладення',
}

export const editModes = [
  ['fix', 'Виправити помилки'], ['professional', 'Зробити професійним'], ['friendly', 'Зробити дружнім'],
  ['shorter', 'Зробити коротшим'], ['tone', 'Змінити тон'], ['custom', 'Власна інструкція'],
]

export const languageOrder = ['uk', 'ru', 'en', 'pl', 'de', 'fr', 'es', 'it', 'pt', 'tr', 'cs', 'ro']

export const tagColors = ['#a3ff12', '#f8c35b', '#5ee3a1', '#6ab3f3', '#c08cff', '#ff9f68', '#ff6b7a', '#94a3a0']

export const EMOJI = ['😀', '😁', '😂', '🙂', '😉', '😊', '😍', '🤔', '😎', '🙏', '👍', '👌', '👏', '🤝', '💪', '✌️', '🔥', '✅',
  '❤️', '💛', '💚', '💙', '🎉', '⭐', '📌', '📎', '📄', '📞', '📍', '⏰', '💼', '🏠', '🚚', '💰', '❗', '❓', '😢', '😅', '😇', '🙌']

const KYIV = undefined

export function parseDate(value) {
  return value ? new Date(value) : null
}

export function timeText(value) {
  const date = parseDate(value)
  return date ? date.toLocaleTimeString('uk-UA', { hour: '2-digit', minute: '2-digit', timeZone: KYIV }) : ''
}

export function dayKey(value) {
  const date = parseDate(value)
  return date ? date.toLocaleDateString('uk-UA') : ''
}

export function dayLabel(value) {
  const date = parseDate(value)
  if (!date) return ''
  const today = new Date()
  const yesterday = new Date(today.getTime() - 86400000)
  if (date.toDateString() === today.toDateString()) return 'Сьогодні'
  if (date.toDateString() === yesterday.toDateString()) return 'Вчора'
  return date.toLocaleDateString('uk-UA', { day: 'numeric', month: 'long', year: date.getFullYear() === today.getFullYear() ? undefined : 'numeric' })
}

/** Час у списку діалогів: сьогодні — година, цього тижня — день, інакше — дата. */
export function listTime(value) {
  const date = parseDate(value)
  if (!date) return ''
  const now = new Date()
  if (date.toDateString() === now.toDateString()) return timeText(value)
  if (now - date < 6 * 86400000) return date.toLocaleDateString('uk-UA', { weekday: 'short' })
  return date.toLocaleDateString('uk-UA', { day: '2-digit', month: '2-digit', year: '2-digit' })
}

export function fullDate(value) {
  const date = parseDate(value)
  return date ? date.toLocaleString('uk-UA', { day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit' }) : '—'
}

export function sizeText(bytes) {
  if (!bytes && bytes !== 0) return ''
  if (bytes < 1024) return `${bytes} Б`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} КБ`
  return `${(bytes / 1024 / 1024).toFixed(1)} МБ`
}

export function durationText(seconds) {
  if (!seconds && seconds !== 0) return ''
  const value = Math.round(seconds)
  return `${Math.floor(value / 60)}:${String(value % 60).padStart(2, '0')}`
}

export function peerStatusText(value) {
  if (!value) return 'був(ла) давно'
  if (value === 'online') return 'у мережі'
  if (value === 'recently') return 'був(ла) нещодавно'
  if (value === 'last_week') return 'був(ла) цього тижня'
  if (value === 'last_month') return 'був(ла) цього місяця'
  if (value.startsWith('offline:')) return `був(ла) ${fullDate(value.slice(8) + 'Z')}`
  return ''
}

export const initials = name => (name || '?').split(/\s+/).filter(Boolean).slice(0, 2).map(part => [...part][0]).join('').toUpperCase()

/** Стабільний колір аватарки з ініціалами за ідентифікатором. */
export function avatarTone(id) {
  const tones = ['#2b3b17', '#3a2f12', '#14322a', '#182a3d', '#2c1f3d', '#3d2218', '#173235']
  return tones[Math.abs(Number(id) || 0) % tones.length]
}

/** Підстановка змінних шаблону {{name}} без надсилання. Невідомі змінні лишаються як є. */
export function fillTemplate(text, context) {
  return (text || '').replace(/\{\{\s*(\w+)\s*\}\}/g, (match, key) => {
    const value = context?.[key]
    return value === undefined || value === null || value === '' ? match : String(value)
  })
}

export function templateContext(dialog) {
  const now = new Date()
  return {
    name: dialog?.title, first_name: dialog?.first_name || dialog?.title?.split(' ')[0], last_name: dialog?.last_name,
    username: dialog?.username ? `@${dialog.username}` : '', account: dialog?.account,
    date: now.toLocaleDateString('uk-UA'), time: now.toLocaleTimeString('uk-UA', { hour: '2-digit', minute: '2-digit' }),
  }
}

export const requestKey = () => (globalThis.crypto?.randomUUID?.() ?? `${Date.now()}${Math.random()}`).replace(/[^a-z0-9]/gi, '').slice(0, 32)

/** Тип вкладення за файлом для меню «Фото / Відео / Документ / Аудіофайл». */
export function guessKind(file, wanted) {
  if (wanted) return wanted
  if (file.type.startsWith('image/')) return 'photo'
  if (file.type.startsWith('video/')) return 'video'
  if (file.type.startsWith('audio/')) return 'audio'
  return 'document'
}

export const attachKinds = [
  ['photo', 'Фото', 'image/*'], ['video', 'Відео', 'video/*'], ['document', 'Документ', '*/*'], ['audio', 'Аудіофайл', 'audio/*'],
]

/** Українська множина: plural(5, ['акаунт', 'акаунти', 'акаунтів']) → «5 акаунтів». */
export function plural(count, [one, few, many]) {
  const tens = count % 100
  const units = count % 10
  const word = tens >= 11 && tens <= 14 ? many : units === 1 ? one : units >= 2 && units <= 4 ? few : many
  return `${count} ${word}`
}
