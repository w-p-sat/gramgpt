// Нормалізація вставлених джерел — та сама, що в backend/message_authors.py (normalize_source),
// для живих лічильників без звернень до сервера. Остаточно джерела перевіряє сервер.

const username = /^[A-Za-z][A-Za-z0-9_]{3,31}$/
const link = /^(?:https?:\/\/)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)\/(.*)$/i

export const sourceErrors = {
  invalid: 'Некоректне ім’я', invite: 'Запрошувальні посилання не підтримуються', unsupported: 'Непідтримувана адреса',
}

export function normalizeSource(line) {
  let text = (line ?? '').trim().replace(/^<|>$/g, '').trim()
  if (!text) return { source: null, error: null }
  const match = link.exec(text)
  if (match) {
    const path = match[1].split('?')[0].split('#')[0].replace(/^\/+|\/+$/g, '')
    if (path.startsWith('+') || path.startsWith('joinchat')) return { source: null, error: 'invite' }
    let parts = path.split('/').filter(Boolean)
    if (parts[0] === 's') parts = parts.slice(1)
    if (!parts.length) return { source: null, error: 'unsupported' }
    text = parts[0]
  } else if (text.includes('/') || text.includes('://') || /^(www\.|http)/i.test(text)) {
    return { source: null, error: 'unsupported' }
  }
  text = text.replace(/^@/, '')
  if (!username.test(text) || text.endsWith('_')) return { source: null, error: 'invalid' }
  return { source: text.toLowerCase(), error: null }
}

export function parseSources(text) {
  const seen = new Set()
  const items = []
  for (const line of (text ?? '').split(/\r?\n/)) {
    const { source, error } = normalizeSource(line)
    if (!source && !error) continue
    const duplicate = Boolean(source && seen.has(source))
    if (source) seen.add(source)
    items.push({ line: line.trim(), source, error, duplicate })
  }
  return { items, total: items.length, unique: seen.size, duplicates: items.filter(item => item.duplicate).length,
    invalid: items.filter(item => item.error).length, sources: [...seen] }
}

/** Прибрати дублікати й порожні рядки, зберігши вигляд першого входження. */
export function dedupeText(text) {
  const seen = new Set()
  const lines = []
  for (const line of (text ?? '').split(/\r?\n/)) {
    const trimmed = line.trim()
    if (!trimmed) continue
    const { source } = normalizeSource(trimmed)
    if (source) {
      if (seen.has(source)) continue
      seen.add(source)
    }
    lines.push(trimmed)
  }
  return lines.join('\n')
}

export const periods = [
  ['all', 'Вся доступна історія'], ['24h', 'Останні 24 години'], ['3d', 'Останні 3 дні'], ['7d', 'Останні 7 днів'],
  ['14d', 'Останні 14 днів'], ['30d', 'Останні 30 днів'], ['90d', 'Останні 90 днів'], ['custom', 'Власний період'],
]

export const defaultFilters = {
  exclude_bots: true, exclude_admins: false, exclude_anonymous: true, exclude_channels: true, only_authors: true,
  dedupe: true, only_username: false, min_messages: 1,
}

export const sourceStatusTone = { available: 'ok', not_member: 'warn', rate_limited: 'warn' }

export function duration(seconds) {
  const total = Math.max(0, Math.round(seconds || 0))
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor(total % 3600 / 60)
  const rest = total % 60
  return hours ? `${hours} год ${minutes} хв` : minutes ? `${minutes} хв ${rest} с` : `${rest} с`
}
